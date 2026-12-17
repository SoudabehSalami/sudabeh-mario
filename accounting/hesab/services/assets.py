"""کدینگ اموال و دارایی‌های ثابت + محاسبه و ثبت استهلاک ماهانه."""
from __future__ import annotations

from collections import defaultdict

from ..db import all_, audit, one, scalar, tx
from ..jalali import jalali_month_range, parse_date
from ..money import AppError, div_round, from_amt, round_rial, to_amt
from .accounts import _clean_code
from .vouchers import check_lock, create_voucher, delete_voucher

METHOD_NAMES = {"straight": "خط مستقیم", "declining": "نزولی"}


def save_category(conn, *, code, name, method, useful_life_months=0, rate_pct=0,
                  asset_account_id, accum_account_id, expense_account_id, category_id=None) -> int:
    code = _clean_code(code)
    if not (name or "").strip():
        raise AppError("نام طبقه اموال الزامی است.")
    life, rate = _validate_method(method, useful_life_months, rate_pct)
    for acc_id in (asset_account_id, accum_account_id, expense_account_id):
        acc = one(conn, "SELECT level FROM accounts WHERE id=?", (acc_id or 0,))
        if acc is None or acc["level"] != 3:
            raise AppError("حساب‌های طبقه اموال باید حساب معین باشند.")
    if one(conn, "SELECT id FROM asset_categories WHERE code=? AND id IS NOT ?", (code, category_id)):
        raise AppError(f"کد طبقه {code} تکراری است.")
    vals = (code, name.strip(), method, life, rate, asset_account_id, accum_account_id, expense_account_id)
    with tx(conn):
        if category_id:
            conn.execute("UPDATE asset_categories SET code=?,name=?,method=?,useful_life_months=?,rate_pct=?,"
                         "asset_account_id=?,accum_account_id=?,expense_account_id=? WHERE id=?",
                         vals + (category_id,))
            return category_id
        return conn.execute("INSERT INTO asset_categories(code,name,method,useful_life_months,rate_pct,"
                            "asset_account_id,accum_account_id,expense_account_id) VALUES (?,?,?,?,?,?,?,?)",
                            vals).lastrowid


def _validate_method(method, life, rate):
    if method not in METHOD_NAMES:
        raise AppError("روش استهلاک نامعتبر است.")
    life = int(life or 0)
    rate_i = to_amt(rate or 0)
    if method == "straight" and life <= 0:
        raise AppError("برای روش خط مستقیم، عمر مفید (ماه) را وارد کنید.")
    if method == "declining" and not 0 < rate_i < 10000:
        raise AppError("برای روش نزولی، نرخ سالانه (بین ۰ و ۱۰۰ درصد) را وارد کنید.")
    return life, rate_i


def next_asset_code(conn, category_id) -> str:
    cat = one(conn, "SELECT code FROM asset_categories WHERE id=?", (category_id,))
    if cat is None:
        raise AppError("طبقه اموال پیدا نشد.")
    prefix = cat["code"] + "-"
    nums = [int(r["code"][len(prefix):]) for r in
            all_(conn, "SELECT code FROM assets WHERE code LIKE ?", (prefix + "%",))
            if r["code"][len(prefix):].isdigit()]
    return prefix + str((max(nums) + 1) if nums else 1).zfill(5)


def save_asset(conn, *, name, category_id, acquisition_date, cost, salvage=0, code=None, tag_no="",
               method=None, useful_life_months=None, rate_pct=None, opening_accum=0, location="",
               custodian_id=None, serial_no="", description="", asset_id=None) -> int:
    cat = one(conn, "SELECT * FROM asset_categories WHERE id=?", (category_id or 0,))
    if cat is None:
        raise AppError("طبقه اموال را انتخاب کنید.")
    if not (name or "").strip():
        raise AppError("نام دارایی الزامی است.")
    iso = parse_date(acquisition_date, "تاریخ تحصیل")
    cost_i, salvage_i, open_i = to_amt(cost, 0), to_amt(salvage, 0), to_amt(opening_accum, 0)
    if cost_i <= 0:
        raise AppError("بهای تمام شده دارایی باید بزرگ‌تر از صفر باشد.")
    if not 0 <= salvage_i < cost_i:
        raise AppError("ارزش اسقاط باید کمتر از بهای تمام شده باشد.")
    if not 0 <= open_i <= cost_i - salvage_i:
        raise AppError("استهلاک انباشته اول دوره نامعتبر است.")
    method = method or cat["method"]
    life = useful_life_months if useful_life_months not in (None, "") else cat["useful_life_months"]
    rate = rate_pct if rate_pct not in (None, "") else from_amt(cat["rate_pct"])
    life, rate_i = _validate_method(method, life, rate)
    code = _clean_code(code) if code else next_asset_code(conn, category_id)
    if one(conn, "SELECT id FROM assets WHERE code=? AND id IS NOT ?", (code, asset_id)):
        raise AppError(f"کد اموال {code} تکراری است.")
    if tag_no and one(conn, "SELECT id FROM assets WHERE tag_no=? AND id IS NOT ?", (tag_no, asset_id)):
        raise AppError(f"شماره پلاک {tag_no} تکراری است.")
    vals = (code, tag_no or "", name.strip(), category_id, iso, cost_i, salvage_i, method, life, rate_i,
            open_i, location or "", custodian_id or None, serial_no or "", description or "")
    with tx(conn):
        if asset_id:
            if scalar(conn, "SELECT COUNT(*) FROM depreciation_entries WHERE asset_id=?", (asset_id,)):
                old = one(conn, "SELECT * FROM assets WHERE id=?", (asset_id,))
                for k, v in [("cost", cost_i), ("salvage", salvage_i), ("method", method),
                             ("useful_life_months", life), ("rate_pct", rate_i), ("opening_accum", open_i),
                             ("acquisition_date", iso), ("category_id", int(category_id))]:
                    if old[k] != v:
                        raise AppError("برای این دارایی استهلاک ثبت شده؛ اطلاعات مالی آن قابل تغییر نیست.")
            conn.execute("UPDATE assets SET code=?,tag_no=?,name=?,category_id=?,acquisition_date=?,cost=?,"
                         "salvage=?,method=?,useful_life_months=?,rate_pct=?,opening_accum=?,location=?,"
                         "custodian_id=?,serial_no=?,description=? WHERE id=?", vals + (asset_id,))
            audit(conn, "update", "asset", asset_id)
            return asset_id
        aid = conn.execute("INSERT INTO assets(code,tag_no,name,category_id,acquisition_date,cost,salvage,"
                           "method,useful_life_months,rate_pct,opening_accum,location,custodian_id,serial_no,"
                           "description) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", vals).lastrowid
        audit(conn, "create", "asset", aid, {"code": code})
        return aid


def dispose_asset(conn, asset_id, date):
    iso = parse_date(date)
    with tx(conn):
        conn.execute("UPDATE assets SET status='disposed', disposed_date=? WHERE id=?", (iso, asset_id))
        audit(conn, "dispose", "asset", asset_id)


def accumulated(conn, asset_id, until=None) -> int:
    a = one(conn, "SELECT opening_accum FROM assets WHERE id=?", (asset_id,))
    sql = ("SELECT COALESCE(SUM(e.amount),0) FROM depreciation_entries e JOIN depreciation_runs r "
           "ON r.id=e.run_id WHERE e.asset_id=?")
    params = [asset_id]
    if until:
        sql += " AND r.period_end<=?"
        params.append(until)
    return a["opening_accum"] + scalar(conn, sql, params)


def monthly_depreciation(asset, accum: int) -> int:
    depreciable = asset["cost"] - asset["salvage"]
    remaining = depreciable - accum
    if remaining <= 0:
        return 0
    if asset["method"] == "straight":
        amount = round_rial(div_round(depreciable, asset["useful_life_months"]))
    else:  # declining balance on book value, annual rate / 12
        book = asset["cost"] - accum
        amount = round_rial(div_round(book * asset["rate_pct"], 10000 * 12))
    return max(0, min(amount, remaining))


def preview_depreciation(conn, jyear: int, jmonth: int):
    start, end = jalali_month_range(jyear, jmonth)
    rows = []
    for a in all_(conn, "SELECT a.*, c.name AS cat_name, c.accum_account_id, c.expense_account_id "
                        "FROM assets a JOIN asset_categories c ON c.id=a.category_id "
                        "WHERE a.acquisition_date<=? AND (a.status='active' OR a.disposed_date>?) "
                        "ORDER BY a.code", (end, end)):
        if one(conn, "SELECT 1 FROM depreciation_entries e JOIN depreciation_runs r ON r.id=e.run_id "
                     "WHERE e.asset_id=? AND r.jyear=? AND r.jmonth=?", (a["id"], jyear, jmonth)):
            continue
        acc = accumulated(conn, a["id"])
        amt = monthly_depreciation(a, acc)
        if amt > 0:
            rows.append({"asset": a, "accum_before": acc, "amount": amt})
    return start, end, rows


def run_depreciation(conn, jyear: int, jmonth: int) -> int:
    if one(conn, "SELECT id FROM depreciation_runs WHERE jyear=? AND jmonth=?", (jyear, jmonth)):
        raise AppError(f"استهلاک {jmonth}/{jyear} قبلاً ثبت شده است.")
    start, end, rows = preview_depreciation(conn, jyear, jmonth)
    if not rows:
        raise AppError("در این ماه دارایی مشمول استهلاک وجود ندارد.")
    check_lock(conn, end)
    with tx(conn):
        run_id = conn.execute("INSERT INTO depreciation_runs(jyear,jmonth,period_start,period_end) "
                              "VALUES (?,?,?,?)", (jyear, jmonth, start, end)).lastrowid
        by_acc = defaultdict(int)
        for r in rows:
            conn.execute("INSERT INTO depreciation_entries(run_id,asset_id,amount) VALUES (?,?,?)",
                         (run_id, r["asset"]["id"], r["amount"]))
            by_acc[(r["asset"]["expense_account_id"], "dr")] += r["amount"]
            by_acc[(r["asset"]["accum_account_id"], "cr")] += r["amount"]
        lines = []
        for (acc_id, side), amt in sorted(by_acc.items(), key=lambda kv: kv[0][1] == "cr"):
            lines.append({"account_id": acc_id, "debit" if side == "dr" else "credit": from_amt(amt),
                          "description": f"استهلاک ماه {jmonth}/{jyear}"})
        vid = create_voucher(conn, end, f"استهلاک دارایی‌های ثابت - ماه {jmonth} سال {jyear}", lines,
                             source="depreciation", source_id=run_id, post=True)
        conn.execute("UPDATE depreciation_runs SET voucher_id=? WHERE id=?", (vid, run_id))
        audit(conn, "run", "depreciation", run_id)
        return run_id


def delete_run(conn, run_id):
    with tx(conn):
        run = one(conn, "SELECT * FROM depreciation_runs WHERE id=?", (run_id,))
        if run is None:
            raise AppError("ثبت استهلاک پیدا نشد.")
        later = one(conn, "SELECT id FROM depreciation_runs WHERE period_end>?", (run["period_end"],))
        if later:
            raise AppError("ابتدا استهلاک ماه‌های بعدی را حذف کنید.")
        if run["voucher_id"]:
            delete_voucher(conn, run["voucher_id"], system=True)
        conn.execute("DELETE FROM depreciation_runs WHERE id=?", (run_id,))
        audit(conn, "delete", "depreciation", run_id)


def register(conn, as_of=None):
    rows = []
    for a in all_(conn, "SELECT a.*, c.name AS cat_name, c.code AS cat_code, t.name AS custodian "
                        "FROM assets a JOIN asset_categories c ON c.id=a.category_id "
                        "LEFT JOIN tafsili t ON t.id=a.custodian_id ORDER BY a.code"):
        acc = accumulated(conn, a["id"], as_of)
        rows.append({**dict(a), "accum": acc, "book": a["cost"] - acc})
    return rows
