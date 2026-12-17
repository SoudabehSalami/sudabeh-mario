"""اتصال زنده به Google Sheets.

دو روش اتصال:
* «link»   : شیتی که با گزینه «Anyone with the link – Viewer» به اشتراک گذاشته شده؛ بدون هیچ تنظیمی،
             از نشانی خروجی CSV گوگل خوانده می‌شود.
* «service»: شیت خصوصی؛ شیت با ایمیل یک «حساب سرویس» گوگل (Service Account) به اشتراک گذاشته می‌شود
             و برنامه با کلید JSON آن از Google Sheets API می‌خواند.

هر اتصال یک نوع دارد (گردش بانک، فاکتور فروش/خرید، کالا و قیمت، تفصیلی، کدینگ، نرخ ارز) و
می‌تواند دستی یا خودکار هر N دقیقه همگام شود. همگام‌سازی تکراری هیچ‌چیز را دوبار ثبت نمی‌کند:
ردیف‌های بانک با اثر انگشت، فاکتورها با شماره فاکتور، و اطلاعات پایه با کد به‌روز می‌شوند.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import time
from pathlib import Path

import requests

from ..db import all_, audit, connect, get_setting, one, set_setting, tx
from ..money import AppError
from . import excel_io

KIND_NAMES = {"bank": "گردش بانک", "sales": "فاکتور فروش", "purchases": "فاکتور خرید",
              "items": "کالا و قیمت فروش", "tafsili": "حساب‌های تفصیلی", "accounts": "کدینگ حساب‌ها",
              "rates": "نرخ ارز"}
AUTH_NAMES = {"link": "لینک اشتراکی (Anyone with link)", "service": "شیت خصوصی (حساب سرویس گوگل)"}
FIELD_LABELS = {"date": "تاریخ", "description": "شرح", "deposit": "واریز", "withdrawal": "برداشت", "amount": "مبلغ",
                "reference": "شماره پیگیری", "rate": "نرخ", "invoice_no": "شماره فاکتور",
                "customer_code": "کد مشتری/فروشنده", "item_code": "کد کالا", "qty": "تعداد", "unit_price": "فی",
                "discount": "تخفیف", "warehouse_code": "کد انبار", "currency": "ارز", "vat_pct": "درصد مالیات",
                "name": "نام", "category_code": "کد گروه", "unit": "واحد", "sale_price": "قیمت فروش",
                "markup_pct": "درصد سود", "code": "کد", "parent_code": "کد والد", "type": "نوع", "nature": "ماهیت",
                "needs_tafsili": "تفصیلی دارد", "kind": "نوع تفصیلی", "phone": "تلفن", "national_id": "کد ملی"}
SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
TIMEOUT = 30


# ------------------------------------------------------------------ helpers
def parse_url(url: str) -> tuple[str, str | None]:
    """Spreadsheet id and gid (tab id) from a Google Sheets URL (or a bare id)."""
    url = (url or "").strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})", url)
    sid = m.group(1) if m else (url if re.fullmatch(r"[a-zA-Z0-9_-]{20,}", url) else None)
    if not sid:
        raise AppError("نشانی گوگل شیت نامعتبر است؛ نشانی کامل شیت را از نوار مرورگر کپی کنید.")
    g = re.search(r"[#?&]gid=(\d+)", url)
    return sid, (g.group(1) if g else None)


def _service_file(conn) -> Path | None:
    p = get_setting(conn, "gsheet_service_file")
    return Path(p) if p and Path(p).exists() else None


def service_account_email(conn) -> str:
    f = _service_file(conn)
    if not f:
        return ""
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("client_email", "")
    except (OSError, ValueError):
        return ""


def save_service_account(conn, data: bytes, data_dir: str) -> str:
    try:
        info = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AppError("فایل کلید باید فایل JSON حساب سرویس گوگل باشد.")
    if info.get("type") != "service_account" or not info.get("private_key") or not info.get("client_email"):
        raise AppError("این فایل، کلید JSON «حساب سرویس» (Service Account) گوگل نیست.")
    path = Path(data_dir) / "google-service-account.json"
    path.write_text(json.dumps(info), encoding="utf-8")
    os.chmod(path, 0o600)
    with tx(conn):
        set_setting(conn, "gsheet_service_file", str(path))
        audit(conn, "set", "gsheet_service_account", None, {"email": info["client_email"]})
    return info["client_email"]


def _service_session(conn):
    f = _service_file(conn)
    if not f:
        raise AppError("کلید حساب سرویس گوگل بارگذاری نشده است (صفحه اتصال گوگل شیت).")
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
    except ImportError:
        raise AppError("کتابخانه google-auth نصب نیست: pip install google-auth")
    creds = service_account.Credentials.from_service_account_file(str(f), scopes=SCOPES)
    return AuthorizedSession(creds)


def _http_error(resp, sa_email=""):
    if resp.status_code in (401, 403):
        hint = (f"شیت را با ایمیل «{sa_email}» (Viewer) به اشتراک بگذارید." if sa_email else
                "اشتراک شیت را روی «Anyone with the link – Viewer» بگذارید یا از روش حساب سرویس استفاده کنید.")
        return AppError("دسترسی به شیت رد شد. " + hint)
    if resp.status_code == 404:
        return AppError("شیت یا برگه (tab) پیدا نشد؛ نشانی و نام برگه را بررسی کنید.")
    return AppError(f"خطای گوگل ({resp.status_code}) هنگام خواندن شیت.")


# -------------------------------------------------------------- fetching
def fetch_values(conn, link) -> list[list]:
    """Read all cells of the linked tab as a 2-D list."""
    sid, gid = parse_url(link["url"])
    tab = (link["tab_name"] or "").strip()
    try:
        if link["auth"] == "link":
            params = {"format": "csv"}
            if tab:
                url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq"
                params = {"tqx": "out:csv", "sheet": tab, "headers": "0"}
            else:
                url = f"https://docs.google.com/spreadsheets/d/{sid}/export"
                params["gid"] = gid or "0"
            resp = requests.get(url, params=params, timeout=TIMEOUT)
            if resp.status_code != 200:
                raise _http_error(resp)
            ctype = resp.headers.get("Content-Type", "")
            if "text/csv" not in ctype and "text/plain" not in ctype:
                raise AppError("شیت عمومی نیست (گوگل صفحه ورود برگرداند). اشتراک شیت را روی "
                               "«Anyone with the link – Viewer» بگذارید یا از روش «حساب سرویس» استفاده کنید.")
            text = resp.content.decode("utf-8-sig")
            return [row for row in csv.reader(io.StringIO(text))]
        session = _service_session(conn)
        email = service_account_email(conn)
        base = f"https://sheets.googleapis.com/v4/spreadsheets/{sid}"
        if not tab:
            meta = session.get(base, params={"fields": "sheets.properties(sheetId,title)"}, timeout=TIMEOUT)
            if meta.status_code != 200:
                raise _http_error(meta, email)
            sheets = [s["properties"] for s in meta.json().get("sheets", [])]
            if not sheets:
                raise AppError("این فایل برگه‌ای ندارد.")
            match = [s for s in sheets if gid is not None and str(s["sheetId"]) == str(gid)]
            tab = (match or sheets)[0]["title"]
        resp = session.get(f"{base}/values/{requests.utils.quote(tab, safe='')}",
                           params={"valueRenderOption": "UNFORMATTED_VALUE",
                                   "dateTimeRenderOption": "SERIAL_NUMBER"}, timeout=TIMEOUT)
        if resp.status_code != 200:
            raise _http_error(resp, email)
        return resp.json().get("values", [])
    except requests.RequestException:
        raise AppError("ارتباط با گوگل برقرار نشد؛ اتصال اینترنت سرور را بررسی کنید.")


def preview(conn, link, limit=10):
    values = fetch_values(conn, link)
    rows, fields = excel_io.read_rows(values)
    return values[:limit + 1], sorted(fields), len(rows)


# --------------------------------------------------------------- links CRUD
def save_link(conn, *, name, kind, url, auth="link", tab_name="", options=None, interval_min=0,
              is_active=True, link_id=None) -> int:
    if kind not in KIND_NAMES:
        raise AppError("نوع اتصال نامعتبر است.")
    if auth not in AUTH_NAMES:
        raise AppError("روش اتصال نامعتبر است.")
    parse_url(url)
    if not (name or "").strip():
        raise AppError("نام اتصال الزامی است.")
    interval = int(interval_min or 0)
    if interval < 0 or (0 < interval < 5):
        raise AppError("فاصله همگام‌سازی خودکار باید ۰ (دستی) یا حداقل ۵ دقیقه باشد.")
    options = options or {}
    if kind == "bank":
        acc = one(conn, "SELECT * FROM accounts WHERE id=?", (options.get("bank_account_id") or 0,))
        if acc is None or acc["level"] != 3:
            raise AppError("برای اتصال گردش بانک، حساب معین بانک را انتخاب کنید.")
        if acc["needs_tafsili"] and not options.get("bank_tafsili_id"):
            raise AppError("تفصیلی بانک را انتخاب کنید.")
    vals = (name.strip(), kind, url.strip(), auth, (tab_name or "").strip(), json.dumps(options), interval,
            1 if is_active else 0)
    with tx(conn):
        if link_id:
            conn.execute("UPDATE sheet_links SET name=?,kind=?,url=?,auth=?,tab_name=?,options=?,interval_min=?,"
                         "is_active=? WHERE id=?", vals + (link_id,))
            audit(conn, "update", "sheet_link", link_id)
            return link_id
        lid = conn.execute("INSERT INTO sheet_links(name,kind,url,auth,tab_name,options,interval_min,is_active) "
                           "VALUES (?,?,?,?,?,?,?,?)", vals).lastrowid
        audit(conn, "create", "sheet_link", lid)
        return lid


def delete_link(conn, link_id):
    with tx(conn):
        conn.execute("DELETE FROM sheet_links WHERE id=?", (link_id,))
        audit(conn, "delete", "sheet_link", link_id)


def get_link(conn, link_id):
    link = one(conn, "SELECT * FROM sheet_links WHERE id=?", (link_id,))
    if link is None:
        raise AppError("اتصال پیدا نشد.")
    return link


def links(conn):
    return all_(conn, "SELECT * FROM sheet_links ORDER BY id")


# ------------------------------------------------------------------ syncing
def _import(conn, link, values) -> str:
    opts = json.loads(link["options"] or "{}")
    kind = link["kind"]
    if kind == "bank":
        r = excel_io.import_bank_statement(conn, values, bank_account_id=opts.get("bank_account_id"),
                                           bank_tafsili_id=opts.get("bank_tafsili_id"),
                                           currency=opts.get("currency") or "IRR", fx_rate=opts.get("fx_rate"))
        return f"{r['added']} ردیف جدید بانک، {r['skipped']} ردیف قبلاً خوانده شده"
    if kind in ("sales", "purchases"):
        stats = {}
        ids = excel_io.import_invoices(conn, values, kind="sale" if kind == "sales" else "purchase",
                                       post=bool(opts.get("post", True)), skip_existing=True, source="sheet",
                                       stats=stats)
        msg = f"{len(ids)} فاکتور جدید، {stats.get('skipped', 0)} فاکتور قبلاً ثبت شده"
        if stats.get("warnings"):
            msg += "\nهشدار:\n" + "\n".join(stats["warnings"][:20])
        return msg
    fn = {"items": excel_io.import_items, "tafsili": excel_io.import_tafsili,
          "accounts": excel_io.import_accounts, "rates": excel_io.import_rates}[kind]
    return f"{fn(conn, values)} ردیف ثبت/به‌روز شد"


def sync_link(conn, link_id) -> tuple[bool, str]:
    """Fetch the sheet and import it atomically. Records the outcome on the link."""
    link = get_link(conn, link_id)
    try:
        values = fetch_values(conn, link)
        with tx(conn):
            msg = _import(conn, link, values)
        ok = True
    except AppError as e:
        ok, msg = False, str(e)
    with tx(conn):
        conn.execute("UPDATE sheet_links SET last_sync=datetime('now'), last_status=?, last_message=? WHERE id=?",
                     ("ok" if ok else "error", msg, link_id))
        audit(conn, "sync", "sheet_link", link_id, {"ok": ok, "message": msg[:500]})
    return ok, msg


def due_links(conn):
    return all_(conn, "SELECT id FROM sheet_links WHERE is_active=1 AND interval_min>0 AND (last_sync IS NULL OR "
                      "datetime(last_sync, '+' || interval_min || ' minutes') <= datetime('now')) ORDER BY id")


# --------------------------------------------------------- background loop
_started = False
_lock = threading.Lock()


def start_scheduler(db_path: str, tick_seconds: int = 60):
    """Start one daemon thread per process that syncs due links every minute."""
    global _started
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            try:
                conn = connect(db_path)
                try:
                    for row in due_links(conn):
                        sync_link(conn, row["id"])
                finally:
                    conn.close()
            except Exception:  # never let the scheduler die
                pass
            time.sleep(tick_seconds)

    threading.Thread(target=loop, name="gsheet-sync", daemon=True).start()
