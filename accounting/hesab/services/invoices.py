"""فاکتور فروش و خرید (ریالی یا ارزی) با اثر خودکار بر انبار و صدور سند حسابداری.

* فاکتور فروش: خروج کالا از انبار به بهای میانگین موزون، سند فروش + سند بهای تمام شده.
* فاکتور خرید: ورود کالا به بهای تمام شده (مبلغ خرید + هزینه‌های جانبی سرشکن‌شده).
"""
from __future__ import annotations

from ..db import all_, audit, get_setting, one, setting_account_id, tx
from ..jalali import parse_date
from ..money import (BASE_CURRENCY, AppError, D, allocate_rials, div_round, from_amt,
                     from_rate, fx_to_irr, qty_times_price, round_to, to_amt, to_qty, to_rate)
from . import inventory
from .currency import currency as get_currency, rate_on
from .vouchers import check_lock, create_voucher, delete_voucher, replace_system_voucher

KIND_NAMES = {"sale": "فروش", "purchase": "خرید"}
STATUS_NAMES = {"draft": "پیش‌نویس", "posted": "قطعی", "cancelled": "باطل"}


def get_invoice(conn, invoice_id):
    inv = one(conn, "SELECT i.*, t.code AS party_code, t.name AS party_name, w.name AS wh_name, "
                    "v.number AS voucher_number FROM invoices i JOIN tafsili t ON t.id=i.party_id "
                    "JOIN warehouses w ON w.id=i.warehouse_id LEFT JOIN vouchers v ON v.id=i.voucher_id "
                    "WHERE i.id=?", (invoice_id,))
    if inv is None:
        raise AppError("فاکتور پیدا نشد.")
    return inv


def invoice_lines(conn, invoice_id):
    return all_(conn, "SELECT l.*, it.code AS item_code, it.name AS item_name, it.unit FROM invoice_lines l "
                      "JOIN items it ON it.id=l.item_id WHERE invoice_id=? ORDER BY line_no", (invoice_id,))


def list_invoices(conn, kind, date_from=None, date_to=None, status=None, party_id=None, limit=1000):
    sql = ("SELECT i.*, t.name AS party_name, t.code AS party_code, v.number AS voucher_number, "
           "(SELECT SUM(cost_total) FROM invoice_lines WHERE invoice_id=i.id) AS cost_total "
           "FROM invoices i JOIN tafsili t ON t.id=i.party_id LEFT JOIN vouchers v ON v.id=i.voucher_id "
           "WHERE i.kind=?")
    params: list = [kind]
    for cond, val in [("i.date>=?", date_from), ("i.date<=?", date_to), ("i.status=?", status),
                      ("i.party_id=?", party_id)]:
        if val:
            sql += " AND " + cond
            params.append(val)
    return all_(conn, sql + " ORDER BY i.date DESC, i.id DESC LIMIT ?", params + [limit])


def next_number(conn, kind) -> str:
    nums = [int(r["number"]) for r in all_(conn, "SELECT number FROM invoices WHERE kind=?", (kind,))
            if str(r["number"]).isdigit()]
    return str((max(nums) + 1) if nums else 1)


def _compute(conn, header, lines):
    """Validate & compute an invoice. Returns (header_values, line_values)."""
    kind = header["kind"]
    if kind not in KIND_NAMES:
        raise AppError("نوع فاکتور نامعتبر است.")
    iso = parse_date(header.get("date"))
    party = one(conn, "SELECT * FROM tafsili WHERE id=?", (header.get("party_id") or 0,))
    if party is None:
        raise AppError("طرف حساب (مشتری/فروشنده) را انتخاب کنید.")
    wh = one(conn, "SELECT * FROM warehouses WHERE id=?", (header.get("warehouse_id") or 0,))
    if wh is None:
        raise AppError("انبار را انتخاب کنید.")
    cur = get_currency(conn, header.get("currency") or BASE_CURRENCY)
    decimals = cur["decimals"]
    if cur["is_base"]:
        rate = 0
    else:
        raw = header.get("fx_rate")
        rate = to_rate(raw) if str(raw or "").strip() else rate_on(conn, cur["code"], iso)
        if rate <= 0:
            raise AppError("نرخ ارز فاکتور نامعتبر است.")
    vat_pct = to_amt(header.get("vat_pct") if header.get("vat_pct") not in (None, "")
                     else get_setting(conn, "vat_pct"))
    if not 0 <= vat_pct <= 10000:
        raise AppError("درصد مالیات بر ارزش افزوده نامعتبر است.")
    extra = to_amt(header.get("extra_cost"), 0) if kind == "purchase" else 0
    if extra < 0:
        raise AppError("هزینه‌های جانبی نمی‌تواند منفی باشد.")
    extra_acc = header.get("extra_cost_account_id") or None
    extra_taf = header.get("extra_cost_tafsili_id") or None
    if extra and not extra_acc:
        raise AppError("برای هزینه‌های جانبی خرید، حساب طرف هزینه را انتخاب کنید.")

    out_lines = []
    for idx, ln in enumerate(lines, start=1):
        if not ln.get("item_id"):
            if str(ln.get("qty") or "").strip():
                raise AppError(f"ردیف {idx}: کالا انتخاب نشده است.")
            continue
        item = inventory.get_item(conn, ln["item_id"])
        q = to_qty(ln.get("qty"))
        if q <= 0:
            raise AppError(f"ردیف {idx}: مقدار باید بزرگ‌تر از صفر باشد.")
        price = to_amt(ln.get("unit_price"), decimals)
        if price < 0:
            raise AppError(f"ردیف {idx}: فی نمی‌تواند منفی باشد.")
        disc = to_amt(ln.get("discount"), decimals)
        gross = round_to(qty_times_price(q, price), decimals)
        if disc < 0 or disc > gross:
            raise AppError(f"ردیف {idx}: تخفیف نامعتبر است.")
        out_lines.append({"item_id": item["id"], "qty": q, "unit_price": price, "discount": disc,
                          "gross": gross, "net": gross - disc})
    if not out_lines:
        raise AppError("فاکتور باید حداقل یک ردیف کالا داشته باشد.")
    subtotal = sum(x["gross"] for x in out_lines)
    discount = sum(x["discount"] for x in out_lines)
    net_total = subtotal - discount
    vat = round_to(div_round(net_total * vat_pct, 10000), decimals)
    total = net_total + vat
    if total <= 0:
        raise AppError("مبلغ کل فاکتور باید بزرگ‌تر از صفر باشد.")
    if cur["is_base"]:
        total_irr, vat_irr = total, vat
    else:
        total_irr, vat_irr = fx_to_irr(total, rate), fx_to_irr(vat, rate)
    net_irr_parts = allocate_rials(total_irr - vat_irr, [x["net"] for x in out_lines])
    for x, n in zip(out_lines, net_irr_parts):
        x["net_irr"] = n
    if kind == "purchase":
        extra_parts = allocate_rials(extra, [x["net"] for x in out_lines])
        for x, e in zip(out_lines, extra_parts):
            x["cost_total"] = x["net_irr"] + e
    else:
        for x in out_lines:
            x["cost_total"] = 0
    number = str(header.get("number") or "").strip() or next_number(conn, kind)
    hv = {"kind": kind, "number": number, "date": iso, "party_id": party["id"], "warehouse_id": wh["id"],
          "currency": cur["code"], "fx_rate": rate, "vat_pct": vat_pct, "extra_cost": extra,
          "extra_cost_account_id": extra_acc if extra else None,
          "extra_cost_tafsili_id": extra_taf if extra else None,
          "description": (header.get("description") or "").strip(), "subtotal": subtotal,
          "discount": discount, "vat_amount": vat, "total": total, "total_irr": total_irr,
          "vat_irr": vat_irr}
    return hv, out_lines


_HCOLS = ["kind", "number", "date", "party_id", "warehouse_id", "currency", "fx_rate", "vat_pct",
          "extra_cost", "extra_cost_account_id", "extra_cost_tafsili_id", "description", "subtotal",
          "discount", "vat_amount", "total", "total_irr"]


def save_invoice(conn, header, lines, invoice_id=None, source="manual") -> int:
    with tx(conn):
        hv, lv = _compute(conn, header, lines)
        if one(conn, "SELECT id FROM invoices WHERE kind=? AND number=? AND id IS NOT ?",
               (hv["kind"], hv["number"], invoice_id)):
            raise AppError(f"شماره فاکتور {hv['number']} تکراری است.")
        if invoice_id:
            old = get_invoice(conn, invoice_id)
            if old["status"] != "draft":
                raise AppError("فقط فاکتور پیش‌نویس قابل ویرایش است.")
            if old["kind"] != hv["kind"]:
                raise AppError("نوع فاکتور قابل تغییر نیست.")
            conn.execute("UPDATE invoices SET " + ",".join(f"{c}=?" for c in _HCOLS) + " WHERE id=?",
                         [hv[c] for c in _HCOLS] + [invoice_id])
            conn.execute("DELETE FROM invoice_lines WHERE invoice_id=?", (invoice_id,))
        else:
            invoice_id = conn.execute(
                "INSERT INTO invoices(" + ",".join(_HCOLS) + ",source) VALUES (" +
                ",".join("?" * (len(_HCOLS) + 1)) + ")", [hv[c] for c in _HCOLS] + [source]).lastrowid
        for i, x in enumerate(lv, start=1):
            conn.execute("INSERT INTO invoice_lines(invoice_id,line_no,item_id,qty,unit_price,discount,net,"
                         "net_irr,cost_total) VALUES (?,?,?,?,?,?,?,?,?)",
                         (invoice_id, i, x["item_id"], x["qty"], x["unit_price"], x["discount"], x["net"],
                          x["net_irr"], x["cost_total"]))
        audit(conn, "save", "invoice", invoice_id, {"kind": hv["kind"], "number": hv["number"]})
        return invoice_id


def _voucher_lines(conn, inv, lines):
    vat_irr = fx_to_irr(inv["vat_amount"], inv["fx_rate"]) if inv["currency"] != BASE_CURRENCY \
        else inv["vat_amount"]
    goods_irr = inv["total_irr"] - vat_irr
    party_line_amount = from_amt(inv["total"])
    party = {"tafsili_id": inv["party_id"], "currency": inv["currency"],
             "fx_rate": from_rate(inv["fx_rate"]) if inv["currency"] != BASE_CURRENCY else None}
    out = []
    if inv["kind"] == "sale":
        out.append({**party, "account_id": setting_account_id(conn, "acc_ar"), "debit": party_line_amount,
                     "description": f"فاکتور فروش {inv['number']}"})
        out.append({"account_id": setting_account_id(conn, "acc_sales"), "credit": from_amt(goods_irr),
                    "description": f"فروش طی فاکتور {inv['number']}"})
        if vat_irr:
            out.append({"account_id": setting_account_id(conn, "acc_vat_out"), "credit": from_amt(vat_irr),
                        "description": f"مالیات بر ارزش افزوده فاکتور {inv['number']}"})
        cogs = sum(x["cost_total"] for x in lines)
        if cogs:
            out.append({"account_id": setting_account_id(conn, "acc_cogs"), "debit": from_amt(cogs),
                        "description": f"بهای تمام شده فاکتور فروش {inv['number']}"})
            out.append({"account_id": setting_account_id(conn, "acc_inventory"), "credit": from_amt(cogs),
                        "description": f"خروج کالا طی فاکتور فروش {inv['number']}"})
    else:
        landed = sum(x["cost_total"] for x in lines)
        out.append({"account_id": setting_account_id(conn, "acc_inventory"), "debit": from_amt(landed),
                    "description": f"ورود کالا طی فاکتور خرید {inv['number']}"})
        if vat_irr:
            out.append({"account_id": setting_account_id(conn, "acc_vat_in"), "debit": from_amt(vat_irr),
                        "description": f"مالیات بر ارزش افزوده خرید {inv['number']}"})
        out.append({**party, "account_id": setting_account_id(conn, "acc_ap"), "credit": party_line_amount,
                    "description": f"فاکتور خرید {inv['number']}"})
        if inv["extra_cost"]:
            out.append({"account_id": inv["extra_cost_account_id"], "tafsili_id": inv["extra_cost_tafsili_id"],
                        "credit": from_amt(inv["extra_cost"]),
                        "description": f"هزینه‌های جانبی خرید فاکتور {inv['number']}"})
    return out


def _voucher_desc(inv):
    return f"فاکتور {KIND_NAMES[inv['kind']]} شماره {inv['number']} - {inv['party_name']}"


def post_invoice(conn, invoice_id) -> int:
    with tx(conn):
        inv = get_invoice(conn, invoice_id)
        if inv["status"] != "draft":
            raise AppError("فقط فاکتور پیش‌نویس قطعی می‌شود.")
        check_lock(conn, inv["date"])
        lines = invoice_lines(conn, invoice_id)
        conn.execute("UPDATE invoices SET status='posted' WHERE id=?", (invoice_id,))
        for ln in lines:
            if inv["kind"] == "sale":
                inventory.add_move(conn, item_id=ln["item_id"], warehouse_id=inv["warehouse_id"],
                                   date=inv["date"], qty=-ln["qty"], kind="sale", total_cost=0,
                                   doc_type="invoice", doc_id=invoice_id, doc_line_id=ln["id"])
            else:
                inventory.add_move(conn, item_id=ln["item_id"], warehouse_id=inv["warehouse_id"],
                                   date=inv["date"], qty=ln["qty"], kind="purchase",
                                   total_cost=ln["cost_total"], doc_type="invoice", doc_id=invoice_id,
                                   doc_line_id=ln["id"])
        inventory.recalc_items(conn, [ln["item_id"] for ln in lines],
                               skip_voucher_for=("invoice", invoice_id))
        inventory._sync_doc_line_costs(conn, "invoice", invoice_id)
        lines = invoice_lines(conn, invoice_id)
        vid = create_voucher(conn, inv["date"], _voucher_desc(inv), _voucher_lines(conn, inv, lines),
                             source=inv["kind"], source_id=invoice_id, post=True)
        conn.execute("UPDATE invoices SET voucher_id=? WHERE id=?", (vid, invoice_id))
        audit(conn, "post", "invoice", invoice_id)
        return vid


def rebuild_voucher(conn, invoice_id):
    inv = get_invoice(conn, invoice_id)
    if inv["status"] != "posted" or not inv["voucher_id"]:
        return
    lines = invoice_lines(conn, invoice_id)
    replace_system_voucher(conn, inv["voucher_id"], inv["date"], _voucher_desc(inv),
                           _voucher_lines(conn, inv, lines))


def cancel_invoice(conn, invoice_id):
    """Draft: delete it. Posted: remove its stock moves and voucher, recompute costs."""
    with tx(conn):
        inv = get_invoice(conn, invoice_id)
        if inv["status"] == "cancelled":
            raise AppError("فاکتور قبلاً باطل شده است.")
        if inv["status"] == "draft":
            conn.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
            audit(conn, "delete", "invoice", invoice_id)
            return
        check_lock(conn, inv["date"])
        items = inventory.delete_doc_moves(conn, "invoice", invoice_id)
        vid = inv["voucher_id"]
        conn.execute("UPDATE invoices SET status='cancelled', voucher_id=NULL WHERE id=?", (invoice_id,))
        if vid:
            delete_voucher(conn, vid, system=True)
        inventory.recalc_items(conn, items)
        if inv["kind"] == "sale":
            conn.execute("UPDATE invoice_lines SET cost_total=0 WHERE invoice_id=?", (invoice_id,))
        audit(conn, "cancel", "invoice", invoice_id)


# ------------------------------------------------------------------ pricing
def suggested_price(conn, item_id, currency_code=BASE_CURRENCY, rate=None):
    """Unit sale price: item's list price, or moving-average cost (else last purchase cost)
    marked up by the item/category markup, rounded per settings. Returns Decimal or None."""
    item = inventory.get_item(conn, item_id)
    if item["sale_price"]:
        irr = from_amt(item["sale_price"])
    else:
        irr = suggested_from_cost(conn, item)
        if irr is None:
            return None
    if currency_code == BASE_CURRENCY:
        return irr
    r = from_rate(rate) if rate else None
    if not r:
        return None
    return (irr / r).quantize(D("0.01"))


def item_markup(conn, item):
    if item["markup_pct"] is not None:
        return from_amt(item["markup_pct"])
    if item["category_id"]:
        cat = one(conn, "SELECT markup_pct FROM item_categories WHERE id=?", (item["category_id"],))
        return from_amt(cat["markup_pct"]) if cat else D(0)
    return D(0)


def suggested_from_cost(conn, item):
    _, _, avg = inventory.item_status(conn, item["id"])
    base = avg if avg is not None else inventory.last_purchase_unit_cost(conn, item["id"])
    if base is None:
        return None
    price = base * (1 + item_markup(conn, item) / 100)
    step = D(get_setting(conn, "price_rounding") or "1")
    if step <= 0:
        step = D(1)
    return (price / step).quantize(D(1), rounding="ROUND_HALF_UP") * step


def apply_suggested_prices(conn, item_ids) -> int:
    n = 0
    with tx(conn):
        for iid in item_ids:
            item = inventory.get_item(conn, iid)
            p = suggested_from_cost(conn, item)
            if p is not None:
                conn.execute("UPDATE items SET sale_price=? WHERE id=?", (to_amt(p, 0), iid))
                n += 1
        audit(conn, "apply_prices", "item", None, {"count": n})
    return n


def profit_report(conn, date_from=None, date_to=None):
    sql = ("SELECT i.id, i.number, i.date, t.name AS party_name, i.currency, i.total, "
           "SUM(l.net_irr) AS revenue, SUM(l.cost_total) AS cogs FROM invoices i "
           "JOIN invoice_lines l ON l.invoice_id=i.id JOIN tafsili t ON t.id=i.party_id "
           "WHERE i.kind='sale' AND i.status='posted'")
    params = []
    if date_from:
        sql += " AND i.date>=?"
        params.append(date_from)
    if date_to:
        sql += " AND i.date<=?"
        params.append(date_to)
    return all_(conn, sql + " GROUP BY i.id ORDER BY i.date, i.id", params)


def item_profit_report(conn, date_from=None, date_to=None):
    sql = ("SELECT it.code, it.name, it.unit, SUM(l.qty) AS qty, SUM(l.net_irr) AS revenue, "
           "SUM(l.cost_total) AS cogs FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id "
           "JOIN items it ON it.id=l.item_id WHERE i.kind='sale' AND i.status='posted'")
    params = []
    if date_from:
        sql += " AND i.date>=?"
        params.append(date_from)
    if date_to:
        sql += " AND i.date<=?"
        params.append(date_to)
    return all_(conn, sql + " GROUP BY it.id ORDER BY it.code", params)

