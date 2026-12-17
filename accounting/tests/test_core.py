from decimal import Decimal

import pytest

from conftest import acc, xlsx
from hesab.db import all_, one, scalar, set_setting
from hesab.jalali import parse_date, to_jalali
from hesab.money import AppError, D, allocate, allocate_rials, fx_to_irr, to_amt, to_rate
from hesab.services import (accounts, assets, excel_io, invoices, inventory, reports, stock_docs,
                            vouchers)


def voucher_balanced(conn, vid):
    r = one(conn, "SELECT SUM(debit) d, SUM(credit) c FROM voucher_lines WHERE voucher_id=?", (vid,))
    return r["d"] == r["c"] and r["d"] > 0


def line(conn, vid, code):
    return all_(conn, "SELECT l.* FROM voucher_lines l JOIN accounts a ON a.id=l.account_id "
                      "WHERE voucher_id=? AND a.code=?", (vid, code))


# ------------------------------------------------------------------- money
def test_money_parsing_and_rounding():
    assert D("۱۲,۳۴۵.۵") == Decimal("12345.5")
    assert D("(1,000)") == Decimal("-1000")
    assert to_amt("10.5", 0) == 1100  # whole rials, half up
    assert fx_to_irr(to_amt("12.34"), to_rate("1000000")) == to_amt("12340000", 0)
    with pytest.raises(AppError):
        D("abc")


def test_allocate_is_exact():
    parts = allocate(100, [1, 1, 1])
    assert sum(parts) == 100 and sorted(parts) == [33, 33, 34]
    parts = allocate_rials(1000_00, [3, 3, 3])
    assert sum(parts) == 1000_00 and all(p % 100 == 0 for p in parts)


def test_jalali_roundtrip():
    iso = parse_date("1405/09/26")
    assert iso == "2026-12-17"
    assert to_jalali(iso) == "1405/09/26"
    assert parse_date("2026-12-17") == iso
    assert parse_date(46373) == iso  # spreadsheet serial date
    from hesab.jalali import to_jalali_datetime
    assert to_jalali_datetime("2026-12-17 08:33:30") == "1405/09/26 12:03"
    with pytest.raises(AppError):
        parse_date("1405/13/01")


# ---------------------------------------------------------------- accounts
def test_account_coding_rules(conn):
    kol = acc(conn, "71")
    new = accounts.save_account(conn, code="7109", name="پذیرایی", parent_id=kol, nature="debit")
    row = one(conn, "SELECT * FROM accounts WHERE id=?", (new,))
    assert row["level"] == 3 and row["type"] == "expense"
    with pytest.raises(AppError):  # must start with parent code
        accounts.save_account(conn, code="8109", name="x", parent_id=kol)
    with pytest.raises(AppError):  # duplicate
        accounts.save_account(conn, code="7109", name="x", parent_id=kol)
    with pytest.raises(AppError):  # no children under moein
        accounts.save_account(conn, code="710901", name="x", parent_id=new)
    assert accounts.suggest_child_code(conn, kol) == "7110"


# ---------------------------------------------------------------- vouchers
def test_unbalanced_voucher_rejected(conn):
    with pytest.raises(AppError, match="تراز نیست"):
        vouchers.create_voucher(conn, "1405/09/01", "x", [
            {"account_id": acc(conn, "7102"), "debit": "1000"},
            {"account_id": acc(conn, "4201"), "credit": "900"}])


def test_tafsili_required_and_posting_level(conn, world):
    with pytest.raises(AppError, match="تفصیلی"):
        vouchers.create_voucher(conn, "1405/09/01", "x", [
            {"account_id": acc(conn, "1102"), "debit": "1000"},
            {"account_id": acc(conn, "4201"), "credit": "1000"}])
    with pytest.raises(AppError, match="معین"):
        vouchers.create_voucher(conn, "1405/09/01", "x", [
            {"account_id": acc(conn, "11"), "debit": "1000"},
            {"account_id": acc(conn, "4201"), "credit": "1000"}])


def test_fx_voucher_ledger_and_revaluation(conn, world):
    usd_bank = acc(conn, "1103")
    vid = vouchers.create_voucher(conn, "1405/02/01", "واریز ارزی", [
        {"account_id": usd_bank, "tafsili_id": world["bank"], "currency": "USD", "debit": "100",
         "fx_rate": "1000000"},
        {"account_id": acc(conn, "4101"), "tafsili_id": world["customer"], "credit": "100000000"}], post=True)
    assert voucher_balanced(conn, vid)
    vouchers.create_voucher(conn, "1405/03/01", "برداشت ارزی", [
        {"account_id": acc(conn, "7106"), "debit": "22000000"},
        {"account_id": usd_bank, "tafsili_id": world["bank"], "currency": "USD", "credit": "20",
         "fx_rate": "1100000"}], post=True)
    led = reports.ledger(conn, account_id=usd_bank, currency="USD")
    assert led["closing"]["fx"] == to_amt("80")
    assert led["closing"]["irr"] == to_amt("78000000", 0)
    # revalue at a new rate
    from hesab.services import currency
    currency.set_rate(conn, "USD", "1405/04/01", "1200000")
    fx = reports.fx_balances(conn, as_of=parse_date("1405/04/01"))
    row = [r for r in fx if r["account_id"] == usd_bank][0]
    assert row["revalued"] == to_amt("96000000", 0)
    assert row["diff"] == to_amt("18000000", 0)


def test_post_reverse_and_lock(conn, world):
    lines = [{"account_id": acc(conn, "7102"), "debit": "5000000"},
             {"account_id": acc(conn, "1101"), "tafsili_id": world["bank"], "credit": "5000000"}]
    vid = vouchers.create_voucher(conn, "1405/05/10", "اجاره", lines)
    vouchers.post_voucher(conn, vid)
    with pytest.raises(AppError):
        vouchers.update_voucher(conn, vid, "1405/05/10", "x", lines)
    rid = vouchers.reverse_voucher(conn, vid)
    tb = reports.trial_balance(conn, level=3)
    assert all(r["closing_dr"] == 0 and r["closing_cr"] == 0 for r in tb["rows"])
    assert rid
    set_setting(conn, "lock_date", parse_date("1405/06/31"))
    with pytest.raises(AppError, match="قفل"):
        vouchers.create_voucher(conn, "1405/06/01", "x", lines)


# --------------------------------------------------------------- inventory
def purchase(conn, w, date, item, qty, price, extra=0, wh=None, number=None):
    h = {"kind": "purchase", "date": date, "party_id": w["supplier"], "warehouse_id": wh or w["wh1"],
         "vat_pct": "0", "number": number, "extra_cost": extra,
         "extra_cost_account_id": acc(conn, "3301") if extra else None,
         "extra_cost_tafsili_id": w["supplier"] if extra else None}
    iid = invoices.save_invoice(conn, h, [{"item_id": item, "qty": qty, "unit_price": price}])
    invoices.post_invoice(conn, iid)
    return iid


def sale(conn, w, date, item, qty, price, vat="10", currency="IRR", rate=None, wh=None, post=True):
    h = {"kind": "sale", "date": date, "party_id": w["customer"], "warehouse_id": wh or w["wh1"],
         "vat_pct": vat, "currency": currency, "fx_rate": rate}
    iid = invoices.save_invoice(conn, h, [{"item_id": item, "qty": qty, "unit_price": price}])
    if post:
        invoices.post_invoice(conn, iid)
    return iid


def test_moving_average_cogs_and_vouchers(conn, world):
    purchase(conn, world, "1405/01/10", world["item1"], 10, 100000)
    purchase(conn, world, "1405/01/11", world["item1"], 10, 200000)
    sid = sale(conn, world, "1405/01/12", world["item1"], 5, 300000)
    inv = invoices.get_invoice(conn, sid)
    lines = invoices.invoice_lines(conn, sid)
    assert lines[0]["cost_total"] == to_amt(750000, 0)  # avg 150,000 x 5
    assert inv["vat_amount"] == to_amt(150000, 0) and inv["total"] == to_amt(1650000, 0)
    vid = inv["voucher_id"]
    assert voucher_balanced(conn, vid)
    assert line(conn, vid, "1201")[0]["debit"] == to_amt(1650000, 0)
    assert line(conn, vid, "5101")[0]["credit"] == to_amt(1500000, 0)
    assert line(conn, vid, "3201")[0]["credit"] == to_amt(150000, 0)
    assert line(conn, vid, "6101")[0]["debit"] == to_amt(750000, 0)
    qty, value, avg = inventory.item_status(conn, world["item1"])
    assert qty == 15000 and value == to_amt(2250000, 0) and avg == Decimal(150000)
    # inventory account equals stock value
    inv_bal = reports.ledger(conn, account_id=acc(conn, "1301"))["closing"]["irr"]
    assert inv_bal == value


def test_backdated_purchase_recalculates_sale_cost(conn, world):
    purchase(conn, world, "1405/02/01", world["item1"], 10, 100000)
    sid = sale(conn, world, "1405/02/10", world["item1"], 10, 150000)
    assert invoices.invoice_lines(conn, sid)[0]["cost_total"] == to_amt(1000000, 0)
    # backdated purchase at a higher price before the sale -> average 200,000
    purchase(conn, world, "1405/02/05", world["item1"], 10, 300000)
    assert invoices.invoice_lines(conn, sid)[0]["cost_total"] == to_amt(2000000, 0)
    vid = invoices.get_invoice(conn, sid)["voucher_id"]
    assert line(conn, vid, "6101")[0]["debit"] == to_amt(2000000, 0)
    assert voucher_balanced(conn, vid)
    _, value, _ = inventory.item_status(conn, world["item1"])
    assert reports.ledger(conn, account_id=acc(conn, "1301"))["closing"]["irr"] == value == to_amt(2000000, 0)


def test_negative_stock_prevented(conn, world):
    pid = purchase(conn, world, "1405/03/01", world["item1"], 5, 100000)
    with pytest.raises(AppError, match="کافی نیست"):
        sale(conn, world, "1405/03/02", world["item1"], 6, 100000)
    # failed post leaves invoice as draft with no moves and no voucher
    assert scalar(conn, "SELECT COUNT(*) FROM stock_moves WHERE doc_type='invoice' AND kind='sale'") == 0
    assert scalar(conn, "SELECT COUNT(*) FROM vouchers WHERE source='sale'") == 0
    sale(conn, world, "1405/03/02", world["item1"], 5, 100000)
    with pytest.raises(AppError, match="کافی نیست"):  # cancelling the purchase would go negative
        invoices.cancel_invoice(conn, pid)
    # sale in a different warehouse than stock
    purchase(conn, world, "1405/03/03", world["item2"], 5, 100000)
    with pytest.raises(AppError, match="کافی نیست"):
        sale(conn, world, "1405/03/04", world["item2"], 1, 100000, wh=world["wh2"])


def test_cancel_sale_restores_stock_and_removes_voucher(conn, world):
    purchase(conn, world, "1405/03/01", world["item1"], 5, 100000)
    sid = sale(conn, world, "1405/03/02", world["item1"], 2, 150000)
    vid = invoices.get_invoice(conn, sid)["voucher_id"]
    invoices.cancel_invoice(conn, sid)
    assert one(conn, "SELECT id FROM vouchers WHERE id=?", (vid,)) is None
    assert inventory.item_status(conn, world["item1"])[0] == 5000


def test_landed_cost_allocation(conn, world):
    h = {"kind": "purchase", "date": "1405/04/01", "party_id": world["supplier"], "warehouse_id": world["wh1"],
         "vat_pct": "10", "extra_cost": "300000", "extra_cost_account_id": acc(conn, "3301"),
         "extra_cost_tafsili_id": world["supplier"]}
    iid = invoices.save_invoice(conn, h, [{"item_id": world["item1"], "qty": 1, "unit_price": 1000000},
                                          {"item_id": world["item2"], "qty": 2, "unit_price": 1000000}])
    vid = invoices.post_invoice(conn, iid)
    lines = invoices.invoice_lines(conn, iid)
    assert [ln["cost_total"] for ln in lines] == [to_amt(1100000, 0), to_amt(2200000, 0)]
    assert voucher_balanced(conn, vid)
    assert line(conn, vid, "1301")[0]["debit"] == to_amt(3300000, 0)
    assert line(conn, vid, "1401")[0]["debit"] == to_amt(300000, 0)
    assert line(conn, vid, "3101")[0]["credit"] == to_amt(3300000, 0)
    assert line(conn, vid, "3301")[0]["credit"] == to_amt(300000, 0)


def test_fx_sale_invoice(conn, world):
    purchase(conn, world, "1405/04/01", world["item1"], 10, 500000)
    sid = sale(conn, world, "1405/04/02", world["item1"], 3, "12.50", vat="10", currency="EUR", rate="1100000")
    inv = invoices.get_invoice(conn, sid)
    assert inv["total"] == to_amt("41.25")
    assert inv["total_irr"] == to_amt(45375000, 0)
    vid = inv["voucher_id"]
    assert voucher_balanced(conn, vid)
    ar = line(conn, vid, "1201")[0]
    assert ar["currency"] == "EUR" and ar["fx_amount"] == to_amt("41.25") and ar["debit"] == to_amt(45375000, 0)
    led = reports.ledger(conn, account_id=acc(conn, "1201"), currency="EUR", tafsili_id=world["customer"])
    assert led["closing"]["fx"] == to_amt("41.25")


def test_stock_docs_opening_transfer_adjust(conn, world):
    stock_docs.create_doc(conn, kind="opening", date="1405/01/01", warehouse_id=world["wh1"],
                          lines=[{"item_id": world["item1"], "qty": 10, "unit_cost": 100000}])
    stock_docs.create_doc(conn, kind="transfer", date="1405/01/02", warehouse_id=world["wh1"],
                          to_warehouse_id=world["wh2"], lines=[{"item_id": world["item1"], "qty": 4}])
    bal = {r["warehouse_id"]: r["qty"] for r in inventory.stock_balance(conn) if r["id"] == world["item1"]}
    assert bal == {world["wh1"]: 6000, world["wh2"]: 4000}
    did = stock_docs.create_doc(conn, kind="adjust_out", date="1405/01/03", warehouse_id=world["wh2"],
                                lines=[{"item_id": world["item1"], "qty": 1}])
    d = stock_docs.get_doc(conn, did)
    assert line(conn, d["voucher_id"], "7108")[0]["debit"] == to_amt(100000, 0)
    sale(conn, world, "1405/01/04", world["item1"], 3, 200000, wh=world["wh2"])
    qty, value, _ = inventory.item_status(conn, world["item1"])
    assert qty == 6000 and value == to_amt(600000, 0)
    assert reports.ledger(conn, account_id=acc(conn, "1301"))["closing"]["irr"] == value


def test_trial_balance_and_statements_balance(conn, world):
    vouchers.create_voucher(conn, "1405/01/01", "سرمایه", [
        {"account_id": acc(conn, "1102"), "tafsili_id": world["bank"], "debit": "100000000"},
        {"account_id": acc(conn, "4101"), "tafsili_id": world["customer"], "credit": "100000000"}], post=True)
    purchase(conn, world, "1405/01/02", world["item1"], 10, 1000000)
    sale(conn, world, "1405/01/03", world["item1"], 4, 1500000)
    for level in (1, 2, 3):
        t = reports.trial_balance(conn, level=level)["totals"]
        assert t["dr"] == t["cr"] and t["closing_dr"] == t["closing_cr"]
    pl = reports.income_statement(conn)
    assert pl["net"] == to_amt(2000000, 0)  # 6,000,000 - 4,000,000
    bs = reports.balance_sheet(conn, as_of=parse_date("1405/12/29"))
    assert bs["balanced"]


def test_pricing_markup_and_rounding(conn, world):
    purchase(conn, world, "1405/01/10", world["item1"], 3, 100333)
    set_setting(conn, "price_rounding", "1000")
    item = inventory.get_item(conn, world["item1"])
    assert invoices.suggested_from_cost(conn, item) == Decimal(125000)  # 100,333 * 1.25 = 125,416 -> 125,000
    invoices.apply_suggested_prices(conn, [world["item1"]])
    assert inventory.get_item(conn, world["item1"])["sale_price"] == to_amt(125000, 0)


# ------------------------------------------------------------------- excel
def test_bank_import_rules_duplicates_and_posting(conn, world):
    data = xlsx(["تاریخ", "شرح", "شماره پیگیری", "واریز", "برداشت"], [
        ["1405/09/01", "واریز مشتری الف", "111", 25000000, None],
        ["1405/09/02", "کارمزد خدمات", "112", None, 50000]])
    excel_io.save_rule(conn, "کارمزد", acc(conn, "7104"))
    res = excel_io.import_bank_statement(conn, data, bank_account_id=acc(conn, "1102"),
                                         bank_tafsili_id=world["bank"])
    assert res["added"] == 2
    again = excel_io.import_bank_statement(conn, data, bank_account_id=acc(conn, "1102"),
                                           bank_tafsili_id=world["bank"])
    assert again == {**again, "added": 0, "skipped": 2}
    lines = excel_io.bank_lines(conn)
    fee = [b for b in lines if b["reference"] == "112"][0]
    dep = [b for b in lines if b["reference"] == "111"][0]
    assert fee["counter_account_id"] == acc(conn, "7104")
    with pytest.raises(AppError):
        excel_io.post_bank_lines(conn, [dep["id"]])
    excel_io.set_bank_line_counter(conn, dep["id"], acc(conn, "1201"), world["customer"])
    assert excel_io.post_bank_lines(conn, [dep["id"], fee["id"]]) == 2
    led = reports.ledger(conn, account_id=acc(conn, "1102"), tafsili_id=world["bank"])
    assert led["closing"]["irr"] == to_amt(25000000 - 50000, 0)


def test_bank_import_rejects_bad_rows_atomically(conn, world):
    data = xlsx(["تاریخ", "شرح", "واریز", "برداشت"], [
        ["1405/09/01", "ok", 1000, None], ["1405/19/01", "bad date", 1000, None]])
    with pytest.raises(AppError, match="ردیف 3"):
        excel_io.import_bank_statement(conn, data, bank_account_id=acc(conn, "1102"),
                                       bank_tafsili_id=world["bank"])
    assert scalar(conn, "SELECT COUNT(*) FROM bank_lines") == 0


def test_invoice_import_with_auto_pricing(conn, world):
    purchase(conn, world, "1405/08/01", world["item1"], 10, 100000)
    data = xlsx(["شماره فاکتور", "تاریخ", "کد مشتری", "کد کالا", "تعداد", "فی"], [
        ["S-1", "1405/09/10", "100001", "100001", 2, None],
        ["S-1", "1405/09/10", "100001", "100001", 1, 200000],
        ["S-2", "1405/09/11", "100001", "100001", 1, 180000]])
    ids = excel_io.import_invoices(conn, data, kind="sale", post=True)
    assert len(ids) == 2
    lines = invoices.invoice_lines(conn, ids[0])
    assert lines[0]["unit_price"] == to_amt(125000, 0)  # cost 100,000 + 25% category markup
    assert all(invoices.get_invoice(conn, i)["status"] == "posted" for i in ids)
    bad = xlsx(["تاریخ", "کد مشتری", "کد کالا", "تعداد"], [["1405/09/12", "999", "100001", 1]])
    with pytest.raises(AppError, match="تعریف نشده"):
        excel_io.import_invoices(conn, bad)


def test_master_data_imports(conn):
    excel_io.import_accounts(conn, xlsx(["کد", "نام", "کد والد", "ماهیت"], [["7109", "پذیرایی", "71", "بدهکار"]]))
    assert accounts.account_by_code(conn, "7109")["level"] == 3
    excel_io.import_tafsili(conn, xlsx(["کد", "نام", "نوع تفصیلی"], [["500", "علی", "شخص حقیقی"]]))
    assert accounts.tafsili_by_code(conn, "500")["kind"] == "person"
    excel_io.import_items(conn, xlsx(["کد", "نام", "قیمت فروش"], [["X1", "کالا", "1,000"]]))
    assert inventory.item_by_code(conn, "X1")["sale_price"] == to_amt(1000, 0)
    excel_io.import_rates(conn, xlsx(["ارز", "تاریخ", "نرخ"], [["TRY", "1405/09/01", 31000]]))
    assert scalar(conn, "SELECT COUNT(*) FROM exchange_rates WHERE currency='TRY'") == 1


# ------------------------------------------------------------------ assets
def test_asset_coding_and_depreciation(conn, world):
    cat = scalar(conn, "SELECT id FROM asset_categories WHERE code='ITE'")  # straight, 36 months
    aid = assets.save_asset(conn, name="لپ‌تاپ", category_id=cat, acquisition_date="1405/01/15",
                            cost="36000000", tag_no="P-001")
    assert one(conn, "SELECT code FROM assets WHERE id=?", (aid,))["code"] == "ITE-00001"
    aid2 = assets.save_asset(conn, name="مانیتور", category_id=cat, acquisition_date="1405/01/20",
                             cost="3600000")
    assert one(conn, "SELECT code FROM assets WHERE id=?", (aid2,))["code"] == "ITE-00002"
    with pytest.raises(AppError):
        assets.save_asset(conn, name="x", category_id=cat, acquisition_date="1405/01/20", cost="1", tag_no="P-001")
    run = assets.run_depreciation(conn, 1405, 1)
    vid = one(conn, "SELECT voucher_id FROM depreciation_runs WHERE id=?", (run,))["voucher_id"]
    assert voucher_balanced(conn, vid)
    assert line(conn, vid, "7103")[0]["debit"] == to_amt(1100000, 0)
    with pytest.raises(AppError):
        assets.run_depreciation(conn, 1405, 1)
    assert assets.accumulated(conn, aid) == to_amt(1000000, 0)
    with pytest.raises(AppError):  # financial data locked after depreciation
        assets.save_asset(conn, name="لپ‌تاپ", category_id=cat, acquisition_date="1405/01/15",
                          cost="40000000", asset_id=aid)


def test_straight_line_stops_at_depreciable_amount(conn):
    cat = scalar(conn, "SELECT id FROM asset_categories WHERE code='ITE'")
    aid = assets.save_asset(conn, name="x", category_id=cat, acquisition_date="1404/01/01", cost="1000",
                            useful_life_months=3)
    for m in range(1, 6):
        try:
            assets.run_depreciation(conn, 1404, m)
        except AppError:
            pass
    assert assets.accumulated(conn, aid) == to_amt(1000, 0)


def test_declining_balance(conn):
    cat = scalar(conn, "SELECT id FROM asset_categories WHERE code='VEH'")  # 25% annual
    aid = assets.save_asset(conn, name="خودرو", category_id=cat, acquisition_date="1405/01/01", cost="1200000000")
    assets.run_depreciation(conn, 1405, 1)
    assets.run_depreciation(conn, 1405, 2)
    first = to_amt(25000000, 0)  # 1.2bn * 25% / 12
    second = to_amt(24479167, 0)  # (1.2bn - 25m) * 25% / 12 = 24,479,166.67
    assert assets.accumulated(conn, aid) == first + second


def test_plain_number_format():
    from hesab.money import plain
    assert plain(Decimal("1E+1")) == "10"
    assert plain(Decimal("10000000.00")) == "10000000"
    assert plain(Decimal("1.50")) == "1.5"
    assert plain(Decimal("0")) == "0"
