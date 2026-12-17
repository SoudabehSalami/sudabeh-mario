"""کدینگ حسابداری: گروه / کل / معین + حساب‌های تفصیلی."""
from __future__ import annotations

import re

from ..db import all_, audit, one, scalar, tx
from ..money import AppError, normalize_digits

LEVEL_NAMES = {1: "گروه", 2: "کل", 3: "معین"}
TYPE_NAMES = {"asset": "دارایی", "liability": "بدهی", "equity": "حقوق مالکانه",
              "revenue": "درآمد", "expense": "هزینه"}
NATURE_NAMES = {"debit": "بدهکار", "credit": "بستانکار", "none": "مهم نیست"}
TAFSILI_KINDS = {"person": "شخص حقیقی", "company": "شخص حقوقی", "bank": "بانک", "cash": "صندوق",
                 "project": "پروژه", "cost_center": "مرکز هزینه", "employee": "کارمند", "other": "سایر"}


def _clean_code(code) -> str:
    code = normalize_digits(str(code or "")).strip()
    if not re.fullmatch(r"[0-9A-Za-z\-]{1,20}", code):
        raise AppError(f"کد «{code}» نامعتبر است؛ فقط عدد/حروف لاتین و خط تیره مجاز است.")
    return code


def save_account(conn, *, code, name, parent_id=None, type=None, nature="none",
                 needs_tafsili=False, is_active=True, account_id=None) -> int:
    code = _clean_code(code)
    name = (name or "").strip()
    if not name:
        raise AppError("نام حساب الزامی است.")
    parent = None
    if parent_id:
        parent = one(conn, "SELECT * FROM accounts WHERE id=?", (parent_id,))
        if parent is None:
            raise AppError("حساب والد پیدا نشد.")
        if parent["level"] >= 3:
            raise AppError("زیر حساب معین نمی‌توان حساب تعریف کرد (از حساب تفصیلی استفاده کنید).")
        if not code.startswith(parent["code"]) or len(code) <= len(parent["code"]):
            raise AppError(f"کد حساب باید با کد والد ({parent['code']}) شروع شود و از آن بلندتر باشد.")
        level = parent["level"] + 1
        type = parent["type"]
    else:
        level = 1
        if type not in TYPE_NAMES:
            raise AppError("نوع حساب گروه را انتخاب کنید.")
    if nature not in NATURE_NAMES:
        raise AppError("ماهیت حساب نامعتبر است.")
    dup = one(conn, "SELECT id FROM accounts WHERE code=? AND id IS NOT ?", (code, account_id))
    if dup:
        raise AppError(f"کد حساب {code} تکراری است.")
    with tx(conn):
        if account_id:
            old = one(conn, "SELECT * FROM accounts WHERE id=?", (account_id,))
            if old is None:
                raise AppError("حساب پیدا نشد.")
            if old["level"] != level or (old["parent_id"] or None) != (parent_id or None):
                if scalar(conn, "SELECT COUNT(*) FROM accounts WHERE parent_id=?", (account_id,)):
                    raise AppError("حسابی که زیرحساب دارد را نمی‌توان جابه‌جا کرد.")
                if scalar(conn, "SELECT COUNT(*) FROM voucher_lines WHERE account_id=?", (account_id,)):
                    raise AppError("حسابی که گردش دارد را نمی‌توان جابه‌جا کرد.")
            if old["code"] != code and scalar(conn, "SELECT COUNT(*) FROM accounts WHERE parent_id=?",
                                                  (account_id,)):
                raise AppError("کد حسابی که زیرحساب دارد قابل تغییر نیست.")
            conn.execute("UPDATE accounts SET code=?, name=?, level=?, parent_id=?, type=?, nature=?, "
                         "needs_tafsili=?, is_active=? WHERE id=?",
                         (code, name, level, parent_id or None, type, nature,
                          1 if needs_tafsili else 0, 1 if is_active else 0, account_id))
            if level == 1:
                # propagate type to descendants
                conn.execute("WITH RECURSIVE d(id) AS (SELECT id FROM accounts WHERE parent_id=? "
                             "UNION ALL SELECT a.id FROM accounts a JOIN d ON a.parent_id=d.id) "
                             "UPDATE accounts SET type=? WHERE id IN (SELECT id FROM d)",
                             (account_id, type))
            audit(conn, "update", "account", account_id, {"code": code, "name": name})
            return account_id
        cur = conn.execute(
            "INSERT INTO accounts(code,name,level,parent_id,type,nature,needs_tafsili,is_active) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (code, name, level, parent_id or None, type, nature, 1 if needs_tafsili else 0,
             1 if is_active else 0))
        audit(conn, "create", "account", cur.lastrowid, {"code": code, "name": name})
        return cur.lastrowid


def delete_account(conn, account_id: int):
    with tx(conn):
        if scalar(conn, "SELECT COUNT(*) FROM accounts WHERE parent_id=?", (account_id,)):
            raise AppError("این حساب زیرحساب دارد و قابل حذف نیست.")
        if scalar(conn, "SELECT COUNT(*) FROM voucher_lines WHERE account_id=?", (account_id,)):
            raise AppError("این حساب در اسناد استفاده شده و قابل حذف نیست؛ می‌توانید آن را غیرفعال کنید.")
        for table, col in [("asset_categories", "asset_account_id"), ("asset_categories", "accum_account_id"),
                           ("asset_categories", "expense_account_id"), ("bank_rules", "account_id")]:
            if scalar(conn, f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (account_id,)):
                raise AppError("این حساب در تعاریف دیگر (طبقه اموال / قواعد بانک) استفاده شده است.")
        conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        audit(conn, "delete", "account", account_id)


def account_tree(conn):
    return all_(conn, "SELECT a.*, p.code AS parent_code FROM accounts a "
                      "LEFT JOIN accounts p ON p.id=a.parent_id ORDER BY a.code")


def posting_accounts(conn, active_only=True):
    sql = "SELECT * FROM accounts WHERE level=3"
    if active_only:
        sql += " AND is_active=1"
    return all_(conn, sql + " ORDER BY code")


def account_by_code(conn, code):
    return one(conn, "SELECT * FROM accounts WHERE code=?", (normalize_digits(str(code)).strip(),))


def suggest_child_code(conn, parent_id) -> str:
    if not parent_id:
        codes = [r["code"] for r in all_(conn, "SELECT code FROM accounts WHERE level=1")]
        nums = [int(c) for c in codes if c.isdigit()]
        return str((max(nums) + 1) if nums else 1)
    parent = one(conn, "SELECT * FROM accounts WHERE id=?", (parent_id,))
    width = 1 if parent["level"] == 1 else 2
    kids = [r["code"][len(parent["code"]):] for r in
            all_(conn, "SELECT code FROM accounts WHERE parent_id=?", (parent_id,))]
    nums = [int(k) for k in kids if k.isdigit()]
    nxt = (max(nums) + 1) if nums else 1
    return parent["code"] + str(nxt).zfill(width)


# ------------------------------------------------------------------ tafsili
def save_tafsili(conn, *, code, name, kind="person", phone="", national_id="", address="",
                 is_active=True, tafsili_id=None) -> int:
    code = _clean_code(code)
    name = (name or "").strip()
    if not name:
        raise AppError("نام تفصیلی الزامی است.")
    if kind not in TAFSILI_KINDS:
        raise AppError("نوع تفصیلی نامعتبر است.")
    if one(conn, "SELECT id FROM tafsili WHERE code=? AND id IS NOT ?", (code, tafsili_id)):
        raise AppError(f"کد تفصیلی {code} تکراری است.")
    with tx(conn):
        if tafsili_id:
            conn.execute("UPDATE tafsili SET code=?,name=?,kind=?,phone=?,national_id=?,address=?,"
                         "is_active=? WHERE id=?",
                         (code, name, kind, phone or "", national_id or "", address or "",
                          1 if is_active else 0, tafsili_id))
            audit(conn, "update", "tafsili", tafsili_id, {"code": code})
            return tafsili_id
        cur = conn.execute("INSERT INTO tafsili(code,name,kind,phone,national_id,address,is_active) "
                           "VALUES (?,?,?,?,?,?,?)",
                           (code, name, kind, phone or "", national_id or "", address or "",
                            1 if is_active else 0))
        audit(conn, "create", "tafsili", cur.lastrowid, {"code": code})
        return cur.lastrowid


def delete_tafsili(conn, tafsili_id):
    with tx(conn):
        for table, col in [("voucher_lines", "tafsili_id"), ("invoices", "party_id"),
                           ("assets", "custodian_id"), ("bank_lines", "bank_tafsili_id"),
                           ("bank_lines", "counter_tafsili_id"), ("bank_rules", "tafsili_id")]:
            if scalar(conn, f"SELECT COUNT(*) FROM {table} WHERE {col}=?", (tafsili_id,)):
                raise AppError("این تفصیلی استفاده شده و قابل حذف نیست؛ می‌توانید آن را غیرفعال کنید.")
        conn.execute("DELETE FROM tafsili WHERE id=?", (tafsili_id,))
        audit(conn, "delete", "tafsili", tafsili_id)


def suggest_tafsili_code(conn) -> str:
    nums = [int(r["code"]) for r in all_(conn, "SELECT code FROM tafsili") if r["code"].isdigit()]
    return str((max(nums) + 1) if nums else 100001)


def tafsili_by_code(conn, code):
    return one(conn, "SELECT * FROM tafsili WHERE code=?", (normalize_digits(str(code)).strip(),))
