"""اسناد حسابداری (سند دوطرفه با پشتیبانی ریالی و ارزی)."""
from __future__ import annotations

from ..db import all_, audit, get_setting, one, scalar, tx
from ..jalali import parse_date, to_jalali
from ..money import BASE_CURRENCY, AppError, fmt_amt, fx_to_irr, to_amt, to_rate
from .currency import currency as get_currency, rate_on

SOURCE_NAMES = {"manual": "دستی", "sale": "فاکتور فروش", "purchase": "فاکتور خرید",
                "bank": "گردش بانک", "depreciation": "استهلاک", "stock": "سند انبار",
                "reversal": "سند برگشتی", "opening": "افتتاحیه"}
SYSTEM_SOURCES = {"sale", "purchase", "bank", "depreciation", "stock"}


def check_lock(conn, iso_date: str):
    lock = get_setting(conn, "lock_date")
    if lock and iso_date <= lock:
        raise AppError(f"تاریخ {to_jalali(iso_date)} در دوره قفل‌شده است (تا {to_jalali(lock)}).")


def normalize_lines(conn, iso_date: str, lines: list[dict]) -> list[dict]:
    """Validate raw lines and convert to stored form.

    Each raw line: account_id, tafsili_id?, description?, currency? (default IRR),
    debit / credit = amount *in the line currency*, fx_rate? (for foreign lines;
    looked up from the rate table when omitted).
    """
    out = []
    for idx, ln in enumerate(lines, start=1):
        if not ln.get("account_id"):
            if not any(str(ln.get(k) or "").strip() for k in ("debit", "credit")):
                continue  # blank row from the form
            raise AppError(f"ردیف {idx}: حساب انتخاب نشده است.")
        acc = one(conn, "SELECT * FROM accounts WHERE id=?", (ln["account_id"],))
        if acc is None:
            raise AppError(f"ردیف {idx}: حساب پیدا نشد.")
        if acc["level"] != 3:
            raise AppError(f"ردیف {idx}: ثبت فقط روی حساب معین مجاز است ({acc['code']} {acc['name']}).")
        if not acc["is_active"]:
            raise AppError(f"ردیف {idx}: حساب {acc['code']} غیرفعال است.")
        taf_id = ln.get("tafsili_id") or None
        if taf_id:
            taf = one(conn, "SELECT * FROM tafsili WHERE id=?", (taf_id,))
            if taf is None:
                raise AppError(f"ردیف {idx}: حساب تفصیلی پیدا نشد.")
        elif acc["needs_tafsili"]:
            raise AppError(f"ردیف {idx}: حساب {acc['code']} {acc['name']} نیاز به تفصیلی دارد.")
        cur_code = (ln.get("currency") or BASE_CURRENCY).upper()
        cur = get_currency(conn, cur_code)
        decimals = cur["decimals"]
        dr = to_amt(ln.get("debit"), decimals)
        cr = to_amt(ln.get("credit"), decimals)
        if dr < 0 or cr < 0:
            raise AppError(f"ردیف {idx}: مبلغ منفی مجاز نیست.")
        if (dr > 0) == (cr > 0):
            raise AppError(f"ردیف {idx}: هر ردیف باید فقط بدهکار یا فقط بستانکار باشد.")
        if cur["is_base"]:
            debit, credit, fx_amount, fx_rate = dr, cr, 0, 0
        else:
            raw_rate = ln.get("fx_rate")
            fx_rate = to_rate(raw_rate) if str(raw_rate or "").strip() else rate_on(conn, cur_code, iso_date)
            if fx_rate <= 0:
                raise AppError(f"ردیف {idx}: نرخ ارز نامعتبر است.")
            fx_amount = dr or cr
            irr = fx_to_irr(fx_amount, fx_rate)
            if irr <= 0:
                raise AppError(f"ردیف {idx}: معادل ریالی صفر شد؛ مبلغ یا نرخ را بررسی کنید.")
            debit, credit = (irr, 0) if dr else (0, irr)
        out.append({"account_id": acc["id"], "tafsili_id": taf_id,
                    "description": (ln.get("description") or "").strip(),
                    "debit": debit, "credit": credit, "currency": cur_code,
                    "fx_amount": fx_amount, "fx_rate": fx_rate})
    if len(out) < 2:
        raise AppError("سند باید حداقل دو ردیف داشته باشد.")
    tdr = sum(x["debit"] for x in out)
    tcr = sum(x["credit"] for x in out)
    if tdr != tcr:
        raise AppError(f"سند تراز نیست: جمع بدهکار {fmt_amt(tdr)} و جمع بستانکار {fmt_amt(tcr)} "
                       f"(اختلاف {fmt_amt(abs(tdr - tcr))} ریال).")
    return out


def _next_number(conn) -> int:
    return (scalar(conn, "SELECT MAX(number) FROM vouchers") or 0) + 1


def _write_lines(conn, voucher_id, lines):
    conn.execute("DELETE FROM voucher_lines WHERE voucher_id=?", (voucher_id,))
    for i, ln in enumerate(lines, start=1):
        conn.execute("INSERT INTO voucher_lines(voucher_id,line_no,account_id,tafsili_id,description,"
                     "debit,credit,currency,fx_amount,fx_rate) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (voucher_id, i, ln["account_id"], ln["tafsili_id"], ln["description"],
                      ln["debit"], ln["credit"], ln["currency"], ln["fx_amount"], ln["fx_rate"]))


def create_voucher(conn, date, description, lines, *, source="manual", source_id=None,
                   post=False) -> int:
    iso = parse_date(date)
    check_lock(conn, iso)
    with tx(conn):
        norm = normalize_lines(conn, iso, lines)
        cur = conn.execute(
            "INSERT INTO vouchers(number,date,description,status,source,source_id,created_by,posted_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (_next_number(conn), iso, (description or "").strip(), "posted" if post else "draft",
             source, source_id, conn.user_id, None))
        vid = cur.lastrowid
        if post:
            conn.execute("UPDATE vouchers SET posted_at=datetime('now') WHERE id=?", (vid,))
        _write_lines(conn, vid, norm)
        audit(conn, "create", "voucher", vid, {"source": source, "post": post})
        return vid


def replace_system_voucher(conn, voucher_id, date, description, lines):
    """Rewrite a system-generated voucher in place (keeps its number)."""
    iso = parse_date(date)
    v = get_voucher(conn, voucher_id)
    check_lock(conn, v["date"])
    check_lock(conn, iso)
    with tx(conn):
        norm = normalize_lines(conn, iso, lines)
        conn.execute("UPDATE vouchers SET date=?, description=? WHERE id=?",
                     (iso, (description or "").strip(), voucher_id))
        _write_lines(conn, voucher_id, norm)


def update_voucher(conn, voucher_id, date, description, lines):
    v = get_voucher(conn, voucher_id)
    if v["status"] != "draft":
        raise AppError("سند قطعی قابل ویرایش نیست؛ برای اصلاح، سند برگشتی صادر کنید.")
    if v["source"] in SYSTEM_SOURCES:
        raise AppError("این سند به‌صورت خودکار از عملیات دیگر ایجاد شده و دستی ویرایش نمی‌شود.")
    iso = parse_date(date)
    check_lock(conn, v["date"])
    check_lock(conn, iso)
    with tx(conn):
        norm = normalize_lines(conn, iso, lines)
        conn.execute("UPDATE vouchers SET date=?, description=? WHERE id=?",
                     (iso, (description or "").strip(), voucher_id))
        _write_lines(conn, voucher_id, norm)
        audit(conn, "update", "voucher", voucher_id)


def post_voucher(conn, voucher_id):
    v = get_voucher(conn, voucher_id)
    if v["status"] == "posted":
        raise AppError("سند قبلاً قطعی شده است.")
    check_lock(conn, v["date"])
    with tx(conn):
        lines = voucher_lines(conn, voucher_id)
        tdr = sum(x["debit"] for x in lines)
        tcr = sum(x["credit"] for x in lines)
        if len(lines) < 2 or tdr != tcr:
            raise AppError("سند تراز نیست و قطعی نمی‌شود.")
        conn.execute("UPDATE vouchers SET status='posted', posted_at=datetime('now') WHERE id=?",
                     (voucher_id,))
        audit(conn, "post", "voucher", voucher_id)


def delete_voucher(conn, voucher_id, *, system=False):
    v = get_voucher(conn, voucher_id)
    if not system:
        if v["status"] != "draft":
            raise AppError("سند قطعی قابل حذف نیست؛ برای ابطال، سند برگشتی صادر کنید.")
        if v["source"] in SYSTEM_SOURCES:
            raise AppError("این سند خودکار است؛ از طریق عملیات مبدأ (فاکتور/سند انبار/...) ابطال کنید.")
    check_lock(conn, v["date"])
    with tx(conn):
        conn.execute("DELETE FROM voucher_lines WHERE voucher_id=?", (voucher_id,))
        conn.execute("DELETE FROM vouchers WHERE id=?", (voucher_id,))
        audit(conn, "delete", "voucher", voucher_id, {"number": v["number"]})


def reverse_voucher(conn, voucher_id, date=None) -> int:
    v = get_voucher(conn, voucher_id)
    if v["status"] != "posted":
        raise AppError("فقط سند قطعی برگشت داده می‌شود.")
    if v["source"] in SYSTEM_SOURCES:
        raise AppError("این سند خودکار است؛ از طریق عملیات مبدأ ابطال کنید.")
    if scalar(conn, "SELECT id FROM vouchers WHERE reversal_of_id=?", (voucher_id,)):
        raise AppError("برای این سند قبلاً سند برگشتی صادر شده است.")
    iso = parse_date(date) if date else v["date"]
    check_lock(conn, iso)
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO vouchers(number,date,description,status,source,reversal_of_id,created_by,posted_at) "
            "VALUES (?,?,?,?,?,?,?,datetime('now'))",
            (_next_number(conn), iso, f"برگشت سند شماره {v['number']} - {v['description']}",
             "posted", "reversal", voucher_id, conn.user_id))
        new_id = cur.lastrowid
        rows = [{"account_id": r["account_id"], "tafsili_id": r["tafsili_id"],
                 "description": r["description"], "debit": r["credit"], "credit": r["debit"],
                 "currency": r["currency"], "fx_amount": r["fx_amount"], "fx_rate": r["fx_rate"]}
                for r in voucher_lines(conn, voucher_id)]
        _write_lines(conn, new_id, rows)
        audit(conn, "reverse", "voucher", voucher_id, {"reversal_id": new_id})
        return new_id


def get_voucher(conn, voucher_id):
    v = one(conn, "SELECT * FROM vouchers WHERE id=?", (voucher_id,))
    if v is None:
        raise AppError("سند پیدا نشد.")
    return v


def voucher_lines(conn, voucher_id):
    return all_(conn, "SELECT l.*, a.code AS acc_code, a.name AS acc_name, t.code AS taf_code, "
                      "t.name AS taf_name FROM voucher_lines l JOIN accounts a ON a.id=l.account_id "
                      "LEFT JOIN tafsili t ON t.id=l.tafsili_id WHERE voucher_id=? ORDER BY line_no",
                (voucher_id,))


def list_vouchers(conn, date_from=None, date_to=None, status=None, source=None, q=None, limit=500):
    sql = ("SELECT v.*, (SELECT SUM(debit) FROM voucher_lines WHERE voucher_id=v.id) AS total, "
           "(SELECT id FROM vouchers r WHERE r.reversal_of_id=v.id) AS reversed_by "
           "FROM vouchers v WHERE 1=1")
    params: list = []
    if date_from:
        sql += " AND v.date>=?"
        params.append(date_from)
    if date_to:
        sql += " AND v.date<=?"
        params.append(date_to)
    if status:
        sql += " AND v.status=?"
        params.append(status)
    if source:
        sql += " AND v.source=?"
        params.append(source)
    if q:
        sql += " AND (v.description LIKE ? OR CAST(v.number AS TEXT)=?)"
        params += [f"%{q}%", q]
    sql += " ORDER BY v.date DESC, v.number DESC LIMIT ?"
    params.append(limit)
    return all_(conn, sql, params)

