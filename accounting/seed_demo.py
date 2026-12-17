"""ساخت پایگاه داده نمونه برای آشنایی با نرم‌افزار:  python seed_demo.py  (فایل data/demo.db)"""
import os
import sys
from pathlib import Path

from hesab.db import connect, init_db, scalar
from hesab.services import accounts, assets, currency, inventory, invoices, stock_docs, vouchers


def main(path):
    if Path(path).exists():
        sys.exit(f"{path} already exists")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    c = connect(path)
    init_db(c)
    acc = lambda code: scalar(c, "SELECT id FROM accounts WHERE code=?", (code,))  # noqa: E731
    cust = accounts.save_tafsili(c, code="100001", name="شرکت آلفا تجارت", kind="company")
    cust2 = accounts.save_tafsili(c, code="100002", name="Istanbul Trade Ltd", kind="company")
    supp = accounts.save_tafsili(c, code="200001", name="بازرگانی پارس", kind="company")
    bank = accounts.save_tafsili(c, code="300001", name="بانک ملت - جاری 1234", kind="bank")
    fxbank = accounts.save_tafsili(c, code="300002", name="بانک ارزی - حساب دلاری", kind="bank")
    owner = accounts.save_tafsili(c, code="400001", name="سهامدار اصلی", kind="person")
    for cur, rate in (("USD", "1000000"), ("EUR", "1150000"), ("TRY", "29000")):
        currency.set_rate(c, cur, "1405/01/01", rate)
    currency.set_rate(c, "USD", "1405/09/01", "1080000")
    cat = inventory.save_category(c, code="10", name="لوازم الکترونیکی", markup_pct=25)
    cat2 = inventory.save_category(c, code="20", name="لوازم اداری", markup_pct=15)
    i1 = inventory.save_item(c, code="100001", name="هارد اکسترنال 1TB", category_id=cat)
    i2 = inventory.save_item(c, code="100002", name="ماوس بی‌سیم", category_id=cat)
    i3 = inventory.save_item(c, code="200001", name="کاغذ A4 (بسته)", category_id=cat2, unit="بسته")
    wh = scalar(c, "SELECT id FROM warehouses WHERE code='01'")
    wh2 = inventory.save_warehouse(c, code="02", name="انبار فروشگاه")
    vouchers.create_voucher(c, "1405/01/01", "افتتاح حساب و آورده سرمایه", [
        {"account_id": acc("1102"), "tafsili_id": bank, "debit": "5000000000"},
        {"account_id": acc("1103"), "tafsili_id": fxbank, "currency": "USD", "debit": "20000"},
        {"account_id": acc("4101"), "tafsili_id": owner, "credit": "25000000000"}], post=True)
    stock_docs.create_doc(c, kind="opening", date="1405/01/01", warehouse_id=wh,
                          lines=[{"item_id": i3, "qty": 200, "unit_cost": 450000}])

    def inv(kind, date, party, lines, **kw):
        h = {"kind": kind, "date": date, "party_id": party, "warehouse_id": kw.pop("wh", wh), **kw}
        iid = invoices.save_invoice(c, h, lines)
        invoices.post_invoice(c, iid)
        return iid
    inv("purchase", "1405/02/10", supp, [{"item_id": i1, "qty": 50, "unit_price": 30000000},
                                         {"item_id": i2, "qty": 100, "unit_price": 4000000}],
        extra_cost="60000000", extra_cost_account_id=acc("3301"), extra_cost_tafsili_id=supp)
    inv("purchase", "1405/04/15", supp, [{"item_id": i1, "qty": 30, "unit_price": 34000000}])
    stock_docs.create_doc(c, kind="transfer", date="1405/04/20", warehouse_id=wh, to_warehouse_id=wh2,
                          lines=[{"item_id": i2, "qty": 20}])
    inv("sale", "1405/05/01", cust, [{"item_id": i1, "qty": 10, "unit_price": 42000000},
                                     {"item_id": i3, "qty": 40, "unit_price": 600000}])
    inv("sale", "1405/06/12", cust2, [{"item_id": i1, "qty": 5, "unit_price": "40"}], currency="USD", vat_pct="0")
    inv("sale", "1405/07/03", cust, [{"item_id": i2, "qty": 8, "unit_price": 5500000}], wh=wh2)
    inv("sale", "1405/08/20", cust2, [{"item_id": i2, "qty": 10, "unit_price": "1600"}], currency="TRY", vat_pct="0")
    vouchers.create_voucher(c, "1405/06/30", "دریافت از مشتری", [
        {"account_id": acc("1102"), "tafsili_id": bank, "debit": "300000000"},
        {"account_id": acc("1201"), "tafsili_id": cust, "credit": "300000000"}], post=True)
    vouchers.create_voucher(c, "1405/07/30", "اجاره مهر", [
        {"account_id": acc("7102"), "debit": "150000000"},
        {"account_id": acc("1102"), "tafsili_id": bank, "credit": "150000000"}], post=True)
    ite = scalar(c, "SELECT id FROM asset_categories WHERE code='ITE'")
    fur = scalar(c, "SELECT id FROM asset_categories WHERE code='FUR'")
    assets.save_asset(c, name="لپ‌تاپ مدیریت", category_id=ite, acquisition_date="1405/01/05", cost="720000000",
                      tag_no="P-0001", location="دفتر مرکزی", custodian_id=owner)
    assets.save_asset(c, name="میز کنفرانس", category_id=fur, acquisition_date="1405/01/10", cost="240000000",
                      tag_no="P-0002", location="اتاق جلسات")
    vouchers.create_voucher(c, "1405/01/10", "خرید اموال", [
        {"account_id": acc("2104"), "debit": "720000000"}, {"account_id": acc("2103"), "debit": "240000000"},
        {"account_id": acc("1102"), "tafsili_id": bank, "credit": "960000000"}], post=True)
    for m in range(1, 9):
        assets.run_depreciation(c, 1405, m)
    c.close()
    print("demo database created:", path)


if __name__ == "__main__":
    main(os.environ.get("HESAB_DB", "data/demo.db"))
