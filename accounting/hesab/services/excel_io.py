"""اتصال به اکسل: خواندن گردش بانک، صدور خودکار فاکتور از اکسل، ورود کدینگ‌ها/کالا/نرخ ارز،
و خروجی اکسل از گزارش‌ها."""
from __future__ import annotations

import hashlib
import io
import uuid
from collections import OrderedDict
from decimal import Decimal

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from ..db import all_, audit, one, tx
from ..jalali import parse_date
from ..money import BASE_CURRENCY, AppError, from_amt, from_rate, normalize_digits, to_amt, to_rate
from . import accounts as acc_svc, currency as cur_svc, inventory, invoices
from .vouchers import create_voucher

# canonical field -> accepted header spellings (normalized)
ALIASES = {
    "date": ["تاریخ", "date", "تاریختراکنش", "تاریخسند"],
    "description": ["شرح", "description", "توضیحات", "شرحتراکنش", "شرحعملیات"],
    "deposit": ["واریز", "بستانکار", "deposit", "credit", "مبلغواریز", "واریزی"],
    "withdrawal": ["برداشت", "بدهکار", "withdrawal", "debit", "مبلغبرداشت", "برداشتی"],
    "amount": ["مبلغ", "amount"],
    "reference": ["شمارهپیگیری", "پیگیری", "مرجع", "reference", "ref", "شمارهسند", "سریال", "شمارهمرجع"],
    "rate": ["نرخ", "نرخارز", "rate"],
    "invoice_no": ["شمارهفاکتور", "فاکتور", "invoice", "invoiceno"],
    "customer_code": ["کدمشتری", "کدطرفحساب", "کدتفصیلی", "customer", "customercode", "کدفروشنده"],
    "item_code": ["کدکالا", "item", "itemcode"],
    "qty": ["تعداد", "مقدار", "qty", "quantity"],
    "unit_price": ["فی", "قیمتواحد", "price", "unitprice", "فیواحد"],
    "discount": ["تخفیف", "discount"],
    "warehouse_code": ["کدانبار", "انبار", "warehouse"],
    "currency": ["ارز", "currency", "کدارز"],
    "vat_pct": ["درصدمالیات", "ارزشافزوده", "vat", "مالیات"],
    "name": ["نام", "name", "عنوان", "شرحکالا", "نامکالا", "نامحساب"],
    "category_code": ["کدگروه", "گروه", "category"],
    "unit": ["واحد", "unit"],
    "sale_price": ["قیمتفروش", "saleprice", "نرخفروش"],
    "markup_pct": ["درصدسود", "markup", "سود"],
    "code": ["کد", "code", "کدحساب"],
    "parent_code": ["کدوالد", "parent", "کدحسابوالد"],
    "type": ["نوع", "type"],
    "nature": ["ماهیت", "nature"],
    "needs_tafsili": ["تفصیلیدارد", "needstafsili"],
    "kind": ["نوعتفصیلی", "kind"],
    "phone": ["تلفن", "phone"],
    "national_id": ["کدملی", "شناسهملی", "nationalid"],
}

TEMPLATES = {
    "bank": ["تاریخ", "شرح", "شماره پیگیری", "واریز", "برداشت"],
    "sales": ["شماره فاکتور", "تاریخ", "کد مشتری", "کد کالا", "تعداد", "فی", "تخفیف", "کد انبار", "ارز", "نرخ"],
    "purchases": ["شماره فاکتور", "تاریخ", "کد فروشنده", "کد کالا", "تعداد", "فی", "تخفیف", "کد انبار",
                  "ارز", "نرخ"],
    "items": ["کد", "نام", "کد گروه", "واحد", "قیمت فروش", "درصد سود"],
    "tafsili": ["کد", "نام", "نوع تفصیلی", "تلفن", "کد ملی"],
    "accounts": ["کد", "نام", "کد والد", "نوع", "ماهیت", "تفصیلی دارد"],
    "rates": ["ارز", "تاریخ", "نرخ"],
}
TEMPLATE_SAMPLES = {
    "bank": [["1405/09/01", "واریز مشتری - پیگیری 123", "123456", 25000000, ""],
             ["1405/09/02", "کارمزد بانکی", "123457", "", 50000]],
    "sales": [["", "1405/09/10", "100001", "0001", 2, "", "", "01", "IRR", ""],
              ["", "1405/09/10", "100001", "0002", 1, 1500000, 0, "01", "IRR", ""]],
    "purchases": [["P-1", "1405/09/05", "100002", "0001", 10, 900000, 0, "01", "IRR", ""]],
    "items": [["0001", "کالای نمونه", "", "عدد", 1200000, 20]],
    "tafsili": [["100001", "مشتری نمونه", "person", "", ""]],
    "accounts": [["7109", "هزینه پذیرایی", "71", "", "debit", 0]],
    "rates": [["USD", "1405/09/26", 1000000]],
}


def _norm_header(h) -> str:
    s = normalize_digits(str(h or "")).strip().lower()
    for a, b in (("ي", "ی"), ("ك", "ک"), ("\u200c", ""), (" ", ""), ("_", ""), ("-", ""), ("(", ""),
                 (")", ""), (".", "")):
        s = s.replace(a, b)
    return s


def _field_for(header) -> str | None:
    n = _norm_header(header)
    for field, names in ALIASES.items():
        if n in names:
            return field
    return None


def read_rows(source, wanted: set[str] | None = None):
    """Read rows from an .xlsx file (first sheet) or from a 2-D list (e.g. a Google Sheet);
    find the header row (first row with >=2 known fields).
    Returns ([(row_number, {field: value}), ...], detected_fields)."""
    if isinstance(source, list):
        rows = [tuple(r) for r in source]
    else:
        data = source.read() if hasattr(source, "read") else source
        try:
            wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        except Exception:
            raise AppError("فایل اکسل قابل خواندن نیست؛ فایل .xlsx معتبر انتخاب کنید.")
        rows = list(wb.worksheets[0].iter_rows(values_only=True))
    header_idx, mapping = None, {}
    for i, row in enumerate(rows[:20]):
        m = {}
        for j, cell in enumerate(row):
            f = _field_for(cell)
            if f and f not in m.values():
                m[j] = f
        if len(m) >= 2:
            header_idx, mapping = i, m
            break
    if header_idx is None:
        raise AppError("ردیف عنوان ستون‌ها در فایل پیدا نشد؛ از قالب نمونه استفاده کنید.")
    # if the bank template has "code" captured as item_code etc. keep first-match semantics
    out = []
    for i, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        rec = {}
        for j, f in mapping.items():
            v = row[j] if j < len(row) else None
            if isinstance(v, str):
                v = v.strip()
            rec[f] = v
        if all(v in (None, "") for v in rec.values()):
            continue
        out.append((i, rec))
    return out, set(mapping.values())


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return normalize_digits(str(v)).strip()


# --------------------------------------------------------------- bank import
def import_bank_statement(conn, file, *, bank_account_id, bank_tafsili_id=None, currency=BASE_CURRENCY,
                          fx_rate=None):
    acc = one(conn, "SELECT * FROM accounts WHERE id=?", (bank_account_id or 0,))
    if acc is None or acc["level"] != 3:
        raise AppError("حساب معین بانک را انتخاب کنید.")
    if acc["needs_tafsili"] and not bank_tafsili_id:
        raise AppError("تفصیلی بانک را انتخاب کنید.")
    cur = cur_svc.currency(conn, currency)
    rows, fields = read_rows(file)
    if "date" not in fields or not ({"deposit", "withdrawal"} & fields or "amount" in fields):
        raise AppError("ستون‌های «تاریخ» و «واریز/برداشت» (یا «مبلغ») در فایل لازم است.")
    rules = all_(conn, "SELECT * FROM bank_rules ORDER BY LENGTH(keyword) DESC")
    batch = uuid.uuid4().hex[:10]
    added, skipped, errors = 0, 0, []
    with tx(conn):
        for rownum, r in rows:
            try:
                iso = parse_date(r.get("date"))
                dep = to_amt(r.get("deposit"), cur["decimals"])
                wd = to_amt(r.get("withdrawal"), cur["decimals"])
                if "amount" in r and not dep and not wd:
                    amt = to_amt(r.get("amount"), cur["decimals"])
                    dep, wd = (amt, 0) if amt > 0 else (0, -amt)
                dep, wd = abs(dep), abs(wd)
                if (dep > 0) == (wd > 0):
                    raise AppError("هر ردیف باید فقط واریز یا فقط برداشت داشته باشد.")
                rate = 0
                if not cur["is_base"]:
                    raw = r.get("rate") or fx_rate
                    rate = to_rate(raw) if str(raw or "").strip() else cur_svc.rate_on(conn, cur["code"], iso)
            except AppError as e:
                errors.append(f"ردیف {rownum}: {e}")
                continue
            desc, ref = _s(r.get("description")), _s(r.get("reference"))
            fp = hashlib.sha256("|".join(map(str, (bank_account_id, bank_tafsili_id or "", cur["code"], iso,
                                                   dep, wd, ref, desc))).encode()).hexdigest()
            if one(conn, "SELECT id FROM bank_lines WHERE fingerprint=?", (fp,)):
                skipped += 1
                continue
            c_acc = c_taf = None
            for rule in rules:
                if rule["keyword"] and rule["keyword"] in desc:
                    c_acc, c_taf = rule["account_id"], rule["tafsili_id"]
                    break
            conn.execute("INSERT INTO bank_lines(bank_account_id,bank_tafsili_id,date,description,reference,"
                         "deposit,withdrawal,currency,fx_rate,fingerprint,counter_account_id,counter_tafsili_id,"
                         "import_batch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (bank_account_id, bank_tafsili_id or None, iso, desc, ref, dep, wd, cur["code"], rate,
                          fp, c_acc, c_taf, batch))
            added += 1
        if errors:
            raise AppError("خطا در فایل گردش بانک؛ هیچ ردیفی ثبت نشد:\n" + "\n".join(errors[:30]))
        audit(conn, "import", "bank_lines", None, {"added": added, "skipped": skipped, "batch": batch})
    return {"added": added, "skipped": skipped, "batch": batch}


def bank_lines(conn, status="pending"):
    sql = ("SELECT b.*, a.code AS bank_code, a.name AS bank_name, t.name AS bank_taf, ca.code AS c_code, "
           "ca.name AS c_name, ct.name AS c_taf, v.number AS voucher_number FROM bank_lines b "
           "JOIN accounts a ON a.id=b.bank_account_id LEFT JOIN tafsili t ON t.id=b.bank_tafsili_id "
           "LEFT JOIN accounts ca ON ca.id=b.counter_account_id LEFT JOIN tafsili ct ON ct.id=b.counter_tafsili_id "
           "LEFT JOIN vouchers v ON v.id=b.voucher_id")
    params = ()
    if status:
        sql += " WHERE b.status=?"
        params = (status,)
    return all_(conn, sql + " ORDER BY b.date, b.id", params)


def set_bank_line_counter(conn, line_id, account_id, tafsili_id=None):
    with tx(conn):
        conn.execute("UPDATE bank_lines SET counter_account_id=?, counter_tafsili_id=? WHERE id=? AND "
                     "status='pending'", (account_id or None, tafsili_id or None, line_id))


def ignore_bank_line(conn, line_id):
    with tx(conn):
        conn.execute("UPDATE bank_lines SET status='ignored' WHERE id=? AND status='pending'", (line_id,))


def post_bank_lines(conn, line_ids) -> int:
    n = 0
    with tx(conn):
        for lid in line_ids:
            b = one(conn, "SELECT * FROM bank_lines WHERE id=?", (lid,))
            if b is None or b["status"] != "pending":
                continue
            if not b["counter_account_id"]:
                raise AppError(f"برای ردیف بانک مورخ {b['date']} ({b['description']}) حساب مقابل تعیین نشده است.")
            fx = b["currency"] != BASE_CURRENCY
            amount = from_amt(b["deposit"] or b["withdrawal"])
            common = {"currency": b["currency"], "fx_rate": from_rate(b["fx_rate"]) if fx else None,
                      "description": b["description"] + (f" - پیگیری {b['reference']}" if b["reference"] else "")}
            bank = {**common, "account_id": b["bank_account_id"], "tafsili_id": b["bank_tafsili_id"]}
            counter = {**common, "account_id": b["counter_account_id"], "tafsili_id": b["counter_tafsili_id"]}
            if b["deposit"]:
                lines = [{**bank, "debit": amount}, {**counter, "credit": amount}]
            else:
                lines = [{**counter, "debit": amount}, {**bank, "credit": amount}]
            vid = create_voucher(conn, b["date"], "گردش بانک: " + (b["description"] or b["reference"]), lines,
                                 source="bank", source_id=b["id"], post=True)
            conn.execute("UPDATE bank_lines SET status='posted', voucher_id=? WHERE id=?", (vid, lid))
            n += 1
    return n


def unpost_bank_line(conn, line_id):
    from .vouchers import delete_voucher
    with tx(conn):
        b = one(conn, "SELECT * FROM bank_lines WHERE id=?", (line_id,))
        if b is None or b["status"] != "posted":
            raise AppError("ردیف ثبت‌شده پیدا نشد.")
        conn.execute("UPDATE bank_lines SET status='pending', voucher_id=NULL WHERE id=?", (line_id,))
        delete_voucher(conn, b["voucher_id"], system=True)


def save_rule(conn, keyword, account_id, tafsili_id=None):
    keyword = (keyword or "").strip()
    if not keyword or not account_id:
        raise AppError("کلمه کلیدی و حساب الزامی است.")
    with tx(conn):
        conn.execute("INSERT INTO bank_rules(keyword,account_id,tafsili_id) VALUES (?,?,?)",
                     (keyword, account_id, tafsili_id or None))
        # apply to pending lines that have no counter account yet
        conn.execute("UPDATE bank_lines SET counter_account_id=?, counter_tafsili_id=? WHERE status='pending' "
                     "AND counter_account_id IS NULL AND instr(description, ?)>0",
                     (account_id, tafsili_id or None, keyword))


# ----------------------------------------------------------- invoice import
def _group_key(kind, g) -> str:
    payload = repr((kind, g["header"]["number"], g["header"]["date"], g["header"]["party_id"],
                    g["header"]["warehouse_id"], g["header"]["currency"], g["header"]["fx_rate"],
                    g["header"]["vat_pct"], [(ln["item_id"], _s(ln["qty"]), _s(ln["unit_price"]), _s(ln["discount"]))
                                            for ln in g["lines"]]))
    return hashlib.sha256(payload.encode()).hexdigest()


def import_invoices(conn, file, *, kind="sale", post=True, skip_existing=False, source="excel", stats=None):
    """ردیف‌های هم‌شماره یک فاکتور می‌شوند؛ ردیف بدون شماره، با کلید (تاریخ، مشتری) گروه‌بندی می‌شود.
    اگر «فی» خالی باشد، قیمت از قیمت‌گذاری کالا (قیمت فروش یا بهای تمام شده + درصد سود) محاسبه می‌شود."""
    rows, fields = read_rows(file)
    need = {"date", "customer_code", "item_code", "qty"}
    if not need <= fields:
        missing = {"date": "تاریخ", "customer_code": "کد مشتری/طرف حساب", "item_code": "کد کالا",
                   "qty": "تعداد"}
        raise AppError("ستون‌های لازم در فایل نیست: " + "، ".join(missing[f] for f in need - fields))
    default_wh = one(conn, "SELECT id FROM warehouses WHERE is_active=1 ORDER BY code LIMIT 1")
    groups: "OrderedDict[tuple, dict]" = OrderedDict()
    errors = []
    for rownum, r in rows:
        try:
            iso = parse_date(r.get("date"))
            party = acc_svc.tafsili_by_code(conn, _s(r.get("customer_code")))
            if party is None:
                raise AppError(f"طرف حساب با کد «{_s(r.get('customer_code'))}» تعریف نشده است.")
            item = inventory.item_by_code(conn, _s(r.get("item_code")))
            if item is None:
                raise AppError(f"کالا با کد «{_s(r.get('item_code'))}» تعریف نشده است.")
            wcode = _s(r.get("warehouse_code"))
            wh = one(conn, "SELECT id FROM warehouses WHERE code=?", (wcode,)) if wcode else default_wh
            if wh is None:
                raise AppError(f"انبار «{wcode}» تعریف نشده است.")
            curr = (_s(r.get("currency")) or BASE_CURRENCY).upper()
            cur_svc.currency(conn, curr)
            no = _s(r.get("invoice_no"))
            key = ("no", no) if no else ("auto", iso, party["id"], wh["id"], curr)
            g = groups.get(key)
            if g is None:
                g = groups[key] = {"header": {"kind": kind, "number": no, "date": iso, "party_id": party["id"],
                                              "warehouse_id": wh["id"], "currency": curr,
                                              "fx_rate": _s(r.get("rate")),
                                              "vat_pct": _s(r.get("vat_pct")),
                                              "description": "ورود از اکسل"},
                                   "lines": [], "rows": []}
            elif (g["header"]["date"], g["header"]["party_id"]) != (iso, party["id"]):
                raise AppError(f"تاریخ/طرف حساب با ردیف‌های قبلی فاکتور {no} یکسان نیست.")
            price = _s(r.get("unit_price"))
            g["lines"].append({"item_id": item["id"], "qty": r.get("qty"), "unit_price": price,
                               "discount": r.get("discount")})
            g["rows"].append(rownum)
        except AppError as e:
            errors.append(f"ردیف {rownum}: {e}")
    if errors:
        raise AppError("خطا در فایل؛ هیچ فاکتوری ثبت نشد:\n" + "\n".join(errors[:30]))
    if not groups:
        if skip_existing:
            return []
        raise AppError("ردیفی برای ورود پیدا نشد.")
    if stats is None:
        stats = {}
    stats.setdefault("skipped", 0)
    stats.setdefault("warnings", [])
    created = []
    with tx(conn):
        for g in groups.values():
            h = g["header"]
            g["import_key"] = _group_key(kind, g)
            if skip_existing:
                if not h["number"]:
                    raise AppError(f"ردیف‌های {', '.join(map(str, g['rows']))}: برای اتصال زنده، "
                                   "ستون «شماره فاکتور» الزامی است (تا فاکتور تکراری ثبت نشود).")
                old = one(conn, "SELECT id, import_key, source FROM invoices WHERE kind=? AND number=?",
                          (kind, h["number"]))
                if old is not None:
                    stats["skipped"] += 1
                    if old["source"] != source:
                        stats["warnings"].append(f"شماره فاکتور {h['number']} قبلاً به‌صورت دستی/اکسل ثبت شده؛ "
                                                 "ردیف‌های شیت با این شماره ثبت نشد.")
                    elif old["import_key"] != g["import_key"]:
                        stats["warnings"].append(f"فاکتور {h['number']} بعد از ثبت، در شیت تغییر کرده؛ "
                                                 "تغییرات اعمال نشد (فاکتور را در برنامه ویرایش/ابطال کنید).")
                    continue
            try:
                if h["currency"] != BASE_CURRENCY:
                    rate = to_rate(h["fx_rate"]) if h["fx_rate"] else cur_svc.rate_on(conn, h["currency"], h["date"])
                    h["fx_rate"] = from_rate(rate)
                else:
                    rate = None
                for ln in g["lines"]:
                    if ln["unit_price"] in ("", None):
                        if kind != "sale":
                            raise AppError("فی خرید وارد نشده است.")
                        p = invoices.suggested_price(conn, ln["item_id"], h["currency"], rate)
                        if p is None:
                            it = inventory.get_item(conn, ln["item_id"])
                            raise AppError(f"برای کالای {it['code']} قیمت فروش یا بهای تمام شده وجود ندارد؛ "
                                           "ستون «فی» را پر کنید.")
                        ln["unit_price"] = p
                if source != "excel":
                    h["description"] = "ورود از گوگل شیت"
                inv_id = invoices.save_invoice(conn, h, g["lines"], source=source)
                conn.execute("UPDATE invoices SET import_key=? WHERE id=?", (g["import_key"], inv_id))
                if post:
                    invoices.post_invoice(conn, inv_id)
                created.append(inv_id)
            except AppError as e:
                raise AppError(f"ردیف‌های {', '.join(map(str, g['rows']))}: {e} — هیچ فاکتوری ثبت نشد.")
    return created


# ------------------------------------------------------- master-data import
def import_items(conn, file):
    rows, fields = read_rows(file)
    if not {"code", "name"} <= fields and not {"item_code", "name"} <= fields:
        raise AppError("ستون‌های «کد» و «نام» لازم است.")
    n = 0
    with tx(conn):
        for rownum, r in rows:
            code = _s(r.get("code") or r.get("item_code"))
            try:
                cat_id = None
                if _s(r.get("category_code")):
                    cat = one(conn, "SELECT id FROM item_categories WHERE code=?", (_s(r.get("category_code")),))
                    if cat is None:
                        raise AppError(f"گروه کالا «{_s(r.get('category_code'))}» تعریف نشده است.")
                    cat_id = cat["id"]
                existing = inventory.item_by_code(conn, code)
                inventory.save_item(conn, code=code, name=_s(r.get("name")), category_id=cat_id,
                                    unit=_s(r.get("unit")) or "عدد", sale_price=r.get("sale_price") or 0,
                                    markup_pct=_s(r.get("markup_pct")) or None,
                                    item_id=existing["id"] if existing else None)
                n += 1
            except AppError as e:
                raise AppError(f"ردیف {rownum}: {e} — هیچ ردیفی ثبت نشد.")
    return n


def import_tafsili(conn, file):
    rows, fields = read_rows(file)
    n = 0
    with tx(conn):
        for rownum, r in rows:
            try:
                code = _s(r.get("code") or r.get("customer_code"))
                existing = acc_svc.tafsili_by_code(conn, code)
                kind = _s(r.get("kind")) or "person"
                kinds_fa = {v: k for k, v in acc_svc.TAFSILI_KINDS.items()}
                kind = kinds_fa.get(kind, kind)
                acc_svc.save_tafsili(conn, code=code, name=_s(r.get("name")), kind=kind,
                                     phone=_s(r.get("phone")), national_id=_s(r.get("national_id")),
                                     tafsili_id=existing["id"] if existing else None)
                n += 1
            except AppError as e:
                raise AppError(f"ردیف {rownum}: {e} — هیچ ردیفی ثبت نشد.")
    return n


def import_accounts(conn, file):
    rows, fields = read_rows(file)
    types_fa = {v: k for k, v in acc_svc.TYPE_NAMES.items()}
    natures_fa = {v: k for k, v in acc_svc.NATURE_NAMES.items()}
    n = 0
    with tx(conn):
        # parents first
        for rownum, r in sorted(rows, key=lambda x: len(_s(x[1].get("code")))):
            try:
                code = _s(r.get("code"))
                parent_code = _s(r.get("parent_code"))
                parent = acc_svc.account_by_code(conn, parent_code) if parent_code else None
                if parent_code and parent is None:
                    raise AppError(f"حساب والد «{parent_code}» پیدا نشد.")
                typ = _s(r.get("type"))
                typ = types_fa.get(typ, typ) or None
                nat = _s(r.get("nature"))
                nat = natures_fa.get(nat, nat) or "none"
                existing = acc_svc.account_by_code(conn, code)
                acc_svc.save_account(conn, code=code, name=_s(r.get("name")),
                                     parent_id=parent["id"] if parent else None, type=typ, nature=nat,
                                     needs_tafsili=_s(r.get("needs_tafsili")) in ("1", "بله", "yes", "true", "True"),
                                     account_id=existing["id"] if existing else None)
                n += 1
            except AppError as e:
                raise AppError(f"ردیف {rownum}: {e} — هیچ ردیفی ثبت نشد.")
    return n


def import_rates(conn, file):
    rows, fields = read_rows(file)
    n = 0
    with tx(conn):
        for rownum, r in rows:
            try:
                cur_svc.set_rate(conn, _s(r.get("currency")), r.get("date"), r.get("rate"))
                n += 1
            except AppError as e:
                raise AppError(f"ردیف {rownum}: {e} — هیچ ردیفی ثبت نشد.")
    return n


# ------------------------------------------------------------------- export
def workbook_bytes(title: str, headers: list[str], rows: list[list], col_widths=None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = title[:30]
    ws.sheet_view.rightToLeft = True
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1F4E79")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center")
    for r in rows:
        ws.append([float(v) if isinstance(v, Decimal) else v for v in r])
    for i, h in enumerate(headers, start=1):
        width = (col_widths or {}).get(i) or max(12, min(45, len(str(h)) + 6))
        ws.column_dimensions[ws.cell(1, i).column_letter].width = width
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def template_bytes(kind: str) -> bytes:
    if kind not in TEMPLATES:
        raise AppError("قالب نامعتبر است.")
    return workbook_bytes(kind, TEMPLATES[kind], TEMPLATE_SAMPLES.get(kind, []))

