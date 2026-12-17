"""SQLite connection handling, transactions, schema creation and seed data."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from werkzeug.security import generate_password_hash

from .money import AppError, to_amt, to_rate

SCHEMA = Path(__file__).with_name("schema.sql")


class Conn(sqlite3.Connection):
    """Connection that supports nested transactions through savepoints."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tx_depth = 0
        self.user_id = None


def connect(path: str) -> Conn:
    conn = sqlite3.connect(path, factory=Conn, isolation_level=None,
                           detect_types=0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL") if path != ":memory:" else None
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def tx(conn: Conn):
    """Atomic block. Nested calls become savepoints; any exception rolls back."""
    if conn.tx_depth == 0:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute(f"SAVEPOINT sp{conn.tx_depth}")
    conn.tx_depth += 1
    try:
        yield conn
    except BaseException:
        conn.tx_depth -= 1
        if conn.tx_depth == 0:
            conn.execute("ROLLBACK")
        else:
            conn.execute(f"ROLLBACK TO sp{conn.tx_depth}")
            conn.execute(f"RELEASE sp{conn.tx_depth}")
        raise
    else:
        conn.tx_depth -= 1
        if conn.tx_depth == 0:
            conn.execute("COMMIT")
        else:
            conn.execute(f"RELEASE sp{conn.tx_depth}")


def one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def all_(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def scalar(conn, sql, params=()):
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def audit(conn, action: str, entity: str, entity_id=None, details=None):
    conn.execute(
        "INSERT INTO audit_log(user_id, action, entity, entity_id, details) VALUES (?,?,?,?,?)",
        (conn.user_id, action, entity, entity_id,
         json.dumps(details, ensure_ascii=False, default=str) if details is not None else None))


# ------------------------------------------------------------------ settings
DEFAULT_SETTINGS = {
    "company_name": "شرکت نمونه",
    "vat_pct": "10",
    "price_rounding": "1000",       # round suggested sale prices to this many rials
    "lock_date": "",                # no posting on/before this date
    "acc_ar": "1201",               # حساب‌های دریافتنی
    "acc_ap": "3101",               # حساب‌های پرداختنی
    "acc_sales": "5101",
    "acc_vat_out": "3201",
    "acc_vat_in": "1401",
    "acc_inventory": "1301",
    "acc_cogs": "6101",
    "acc_inv_adjust": "7108",       # کسری و اضافی انبار
    "acc_opening": "4201",
}


def get_setting(conn, key: str) -> str:
    row = one(conn, "SELECT value FROM settings WHERE key=?", (key,))
    if row is None:
        return DEFAULT_SETTINGS.get(key, "")
    return row["value"] or ""


def set_setting(conn, key: str, value: str):
    conn.execute("INSERT INTO settings(key, value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def setting_account_id(conn, key: str) -> int:
    code = get_setting(conn, key)
    row = one(conn, "SELECT id, level FROM accounts WHERE code=?", (code,))
    if row is None or row["level"] != 3:
        raise AppError(f"حساب پیش‌فرض «{key}» (کد {code}) در تنظیمات معتبر نیست؛ "
                       "از صفحه تنظیمات یک حساب معین تعیین کنید.")
    return row["id"]


# ---------------------------------------------------------------- seed data
SEED_ACCOUNTS = [
    # code, name, type, nature, needs_tafsili
    ("1", "دارایی‌های جاری", "asset", "debit", 0),
    ("11", "موجودی نقد و بانک", "asset", "debit", 0),
    ("1101", "صندوق", "asset", "debit", 1),
    ("1102", "بانک‌ها - ریالی", "asset", "debit", 1),
    ("1103", "بانک‌ها - ارزی", "asset", "debit", 1),
    ("12", "حساب‌ها و اسناد دریافتنی تجاری", "asset", "debit", 0),
    ("1201", "حساب‌های دریافتنی تجاری", "asset", "debit", 1),
    ("1202", "اسناد دریافتنی (چک)", "asset", "debit", 1),
    ("13", "موجودی مواد و کالا", "asset", "debit", 0),
    ("1301", "موجودی کالا", "asset", "debit", 0),
    ("14", "سایر دارایی‌های جاری", "asset", "debit", 0),
    ("1401", "مالیات بر ارزش افزوده خرید", "asset", "debit", 0),
    ("1402", "پیش‌پرداخت‌ها", "asset", "debit", 1),
    ("2", "دارایی‌های غیرجاری", "asset", "debit", 0),
    ("21", "دارایی‌های ثابت مشهود", "asset", "debit", 0),
    ("2101", "ساختمان", "asset", "debit", 0),
    ("2102", "وسایط نقلیه", "asset", "debit", 0),
    ("2103", "اثاثه و منصوبات", "asset", "debit", 0),
    ("2104", "تجهیزات رایانه‌ای", "asset", "debit", 0),
    ("22", "استهلاک انباشته", "asset", "credit", 0),
    ("2201", "استهلاک انباشته ساختمان", "asset", "credit", 0),
    ("2202", "استهلاک انباشته وسایط نقلیه", "asset", "credit", 0),
    ("2203", "استهلاک انباشته اثاثه", "asset", "credit", 0),
    ("2204", "استهلاک انباشته تجهیزات رایانه‌ای", "asset", "credit", 0),
    ("3", "بدهی‌های جاری", "liability", "credit", 0),
    ("31", "حساب‌ها و اسناد پرداختنی تجاری", "liability", "credit", 0),
    ("3101", "حساب‌های پرداختنی تجاری", "liability", "credit", 1),
    ("3102", "اسناد پرداختنی (چک)", "liability", "credit", 1),
    ("32", "مالیات پرداختنی", "liability", "credit", 0),
    ("3201", "مالیات بر ارزش افزوده فروش", "liability", "credit", 0),
    ("33", "سایر پرداختنی‌ها", "liability", "credit", 0),
    ("3301", "هزینه‌های پرداختنی", "liability", "credit", 1),
    ("3302", "حقوق پرداختنی", "liability", "credit", 1),
    ("4", "حقوق مالکانه", "equity", "credit", 0),
    ("41", "سرمایه", "equity", "credit", 0),
    ("4101", "سرمایه", "equity", "credit", 1),
    ("42", "سود (زیان) انباشته", "equity", "credit", 0),
    ("4201", "سود (زیان) انباشته / افتتاحیه", "equity", "credit", 0),
    ("5", "درآمدها", "revenue", "credit", 0),
    ("51", "فروش", "revenue", "credit", 0),
    ("5101", "فروش کالا", "revenue", "credit", 0),
    ("5102", "برگشت از فروش و تخفیفات", "revenue", "debit", 0),
    ("52", "سایر درآمدها", "revenue", "credit", 0),
    ("5201", "سود تسعیر ارز", "revenue", "credit", 0),
    ("5202", "سایر درآمدها", "revenue", "credit", 0),
    ("6", "بهای تمام شده", "expense", "debit", 0),
    ("61", "بهای تمام شده کالای فروش رفته", "expense", "debit", 0),
    ("6101", "بهای تمام شده کالای فروش رفته", "expense", "debit", 0),
    ("7", "هزینه‌ها", "expense", "debit", 0),
    ("71", "هزینه‌های اداری و عمومی", "expense", "debit", 0),
    ("7101", "حقوق و دستمزد", "expense", "debit", 0),
    ("7102", "اجاره", "expense", "debit", 0),
    ("7103", "هزینه استهلاک", "expense", "debit", 0),
    ("7104", "کارمزد بانکی", "expense", "debit", 0),
    ("7105", "حمل و نقل", "expense", "debit", 0),
    ("7106", "سایر هزینه‌ها", "expense", "debit", 0),
    ("7107", "زیان تسعیر ارز", "expense", "debit", 0),
    ("7108", "کسری و اضافی انبار", "expense", "debit", 0),
]

SEED_CURRENCIES = [
    ("IRR", "ریال", "﷼", 0, 1),
    ("USD", "دلار آمریکا", "$", 2, 0),
    ("EUR", "یورو", "€", 2, 0),
    ("TRY", "لیر ترکیه", "₺", 2, 0),
]


def _migrate(conn):
    """Bring databases created by older versions up to date."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(invoices)")}
    if "import_key" not in cols:
        conn.execute("ALTER TABLE invoices ADD COLUMN import_key TEXT")


def init_db(conn: Conn, seed: bool = True, admin_password: str | None = "admin"):
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    _migrate(conn)
    if not seed:
        return
    with tx(conn):
        for c in SEED_CURRENCIES:
            conn.execute("INSERT OR IGNORE INTO currencies(code,name,symbol,decimals,is_base) "
                         "VALUES (?,?,?,?,?)", c)
        if scalar(conn, "SELECT COUNT(*) FROM accounts") == 0:
            ids: dict[str, int] = {}
            for code, name, typ, nature, needs_t in SEED_ACCOUNTS:
                level = {1: 1, 2: 2, 4: 3}[len(code)]
                parent = None if level == 1 else ids[code[:1] if level == 2 else code[:2]]
                cur = conn.execute(
                    "INSERT INTO accounts(code,name,level,parent_id,type,nature,needs_tafsili) "
                    "VALUES (?,?,?,?,?,?,?)", (code, name, level, parent, typ, nature, needs_t))
                ids[code] = cur.lastrowid
        if scalar(conn, "SELECT COUNT(*) FROM warehouses") == 0:
            conn.execute("INSERT INTO warehouses(code,name) VALUES ('01','انبار مرکزی')")
        if scalar(conn, "SELECT COUNT(*) FROM asset_categories") == 0:
            def acc(code):
                return scalar(conn, "SELECT id FROM accounts WHERE code=?", (code,))
            for code, name, method, life, rate, a, ac in [
                ("BLD", "ساختمان", "straight", 300, 0, "2101", "2201"),
                ("VEH", "وسایط نقلیه", "declining", 0, 2500, "2102", "2202"),
                ("FUR", "اثاثه و منصوبات", "straight", 120, 0, "2103", "2203"),
                ("ITE", "تجهیزات رایانه‌ای", "straight", 36, 0, "2104", "2204"),
            ]:
                conn.execute(
                    "INSERT INTO asset_categories(code,name,method,useful_life_months,rate_pct,"
                    "asset_account_id,accum_account_id,expense_account_id) VALUES (?,?,?,?,?,?,?,?)",
                    (code, name, method, life, rate, acc(a), acc(ac), acc("7103")))
        for k, v in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)", (k, v))
        if admin_password and scalar(conn, "SELECT COUNT(*) FROM users") == 0:
            conn.execute("INSERT INTO users(username,password_hash,full_name) VALUES (?,?,?)",
                         ("admin", generate_password_hash(admin_password), "مدیر سیستم"))


__all__ = ["Conn", "connect", "tx", "one", "all_", "scalar", "audit", "init_db",
           "get_setting", "set_setting", "setting_account_id", "to_amt", "to_rate"]
