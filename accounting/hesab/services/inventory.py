"""انبار: کالا، گروه کالا، انبارها، گردش کالا و محاسبه بهای تمام شده
به روش میانگین موزون متحرک (با بازمحاسبه خودکار هنگام ثبت اسناد عطف به ماسبق)."""
from __future__ import annotations

from collections import defaultdict

from ..db import all_, audit, one, scalar, tx
from ..jalali import to_jalali
from ..money import (AppError, D, div_round, fmt_qty, from_qty, round_rial, to_amt)
from .accounts import _clean_code

IN_KINDS = {"purchase", "opening", "adjust_in"}
OUT_KINDS = {"sale", "adjust_out"}
KIND_NAMES = {"purchase": "خرید", "sale": "فروش", "opening": "موجودی اول دوره",
              "adjust_in": "اضافی انبار", "adjust_out": "کسری انبار",
              "transfer_in": "انتقال (ورود)", "transfer_out": "انتقال (خروج)"}


# ------------------------------------------------------------ master data
def save_category(conn, *, code, name, parent_id=None, markup_pct=0, category_id=None) -> int:
    code = _clean_code(code)
    if not (name or "").strip():
        raise AppError("نام گروه کالا الزامی است.")
    if parent_id:
        parent = one(conn, "SELECT * FROM item_categories WHERE id=?", (parent_id,))
        if parent is None:
            raise AppError("گروه والد پیدا نشد.")
        if not code.startswith(parent["code"]) or len(code) <= len(parent["code"]):
            raise AppError(f"کد گروه باید با کد والد ({parent['code']}) شروع شود.")
        if category_id and int(parent_id) == int(category_id):
            raise AppError("گروه نمی‌تواند والد خودش باشد.")
    if one(conn, "SELECT id FROM item_categories WHERE code=? AND id IS NOT ?", (code, category_id)):
        raise AppError(f"کد گروه کالا {code} تکراری است.")
    mk = to_amt(markup_pct)
    with tx(conn):
        if category_id:
            conn.execute("UPDATE item_categories SET code=?,name=?,parent_id=?,markup_pct=? WHERE id=?",
                         (code, name.strip(), parent_id or None, mk, category_id))
            return category_id
        return conn.execute("INSERT INTO item_categories(code,name,parent_id,markup_pct) VALUES (?,?,?,?)",
                            (code, name.strip(), parent_id or None, mk)).lastrowid


def suggest_item_code(conn, category_id=None) -> str:
    prefix = ""
    if category_id:
        cat = one(conn, "SELECT code FROM item_categories WHERE id=?", (category_id,))
        prefix = cat["code"] if cat else ""
    codes = [r["code"][len(prefix):] for r in
             all_(conn, "SELECT code FROM items WHERE code LIKE ?", (prefix + "%",))]
    nums = [int(c) for c in codes if c.isdigit()]
    return prefix + str((max(nums) + 1) if nums else 1).zfill(4)


def save_item(conn, *, code, name, category_id=None, unit="عدد", sale_price=0, markup_pct=None,
              barcode="", is_active=True, item_id=None) -> int:
    code = _clean_code(code)
    if not (name or "").strip():
        raise AppError("نام کالا الزامی است.")
    if one(conn, "SELECT id FROM items WHERE code=? AND id IS NOT ?", (code, item_id)):
        raise AppError(f"کد کالا {code} تکراری است.")
    if category_id and not one(conn, "SELECT id FROM item_categories WHERE id=?", (category_id,)):
        raise AppError("گروه کالا پیدا نشد.")
    price = to_amt(sale_price, 0)
    if price < 0:
        raise AppError("قیمت فروش نمی‌تواند منفی باشد.")
    mk = None if markup_pct in (None, "") else to_amt(markup_pct)
    vals = (code, name.strip(), category_id or None, (unit or "عدد").strip(), price, mk,
            barcode or "", 1 if is_active else 0)
    with tx(conn):
        if item_id:
            conn.execute("UPDATE items SET code=?,name=?,category_id=?,unit=?,sale_price=?,markup_pct=?,"
                         "barcode=?,is_active=? WHERE id=?", vals + (item_id,))
            audit(conn, "update", "item", item_id, {"code": code})
            return item_id
        iid = conn.execute("INSERT INTO items(code,name,category_id,unit,sale_price,markup_pct,barcode,"
                           "is_active) VALUES (?,?,?,?,?,?,?,?)", vals).lastrowid
        audit(conn, "create", "item", iid, {"code": code})
        return iid


def delete_item(conn, item_id):
    with tx(conn):
        if scalar(conn, "SELECT COUNT(*) FROM stock_moves WHERE item_id=?", (item_id,)) or \
           scalar(conn, "SELECT COUNT(*) FROM invoice_lines WHERE item_id=?", (item_id,)):
            raise AppError("این کالا گردش دارد و قابل حذف نیست؛ می‌توانید آن را غیرفعال کنید.")
        conn.execute("DELETE FROM items WHERE id=?", (item_id,))


def save_warehouse(conn, *, code, name, is_active=True, warehouse_id=None) -> int:
    code = _clean_code(code)
    if not (name or "").strip():
        raise AppError("نام انبار الزامی است.")
    if one(conn, "SELECT id FROM warehouses WHERE code=? AND id IS NOT ?", (code, warehouse_id)):
        raise AppError(f"کد انبار {code} تکراری است.")
    with tx(conn):
        if warehouse_id:
            conn.execute("UPDATE warehouses SET code=?,name=?,is_active=? WHERE id=?",
                         (code, name.strip(), 1 if is_active else 0, warehouse_id))
            return warehouse_id
        return conn.execute("INSERT INTO warehouses(code,name,is_active) VALUES (?,?,?)",
                            (code, name.strip(), 1 if is_active else 0)).lastrowid


def item_by_code(conn, code):
    return one(conn, "SELECT * FROM items WHERE code=?", (str(code).strip(),))


def get_item(conn, item_id):
    it = one(conn, "SELECT * FROM items WHERE id=?", (item_id,))
    if it is None:
        raise AppError("کالا پیدا نشد.")
    return it


# ---------------------------------------------------------------- movements
def add_move(conn, *, item_id, warehouse_id, date, qty, kind, total_cost=0, doc_type, doc_id,
             doc_line_id=None, pair_id=None) -> int:
    if kind not in KIND_NAMES:
        raise AppError("نوع گردش کالا نامعتبر است.")
    if qty == 0:
        raise AppError("مقدار صفر مجاز نیست.")
    if (kind in IN_KINDS or kind == "transfer_in") != (qty > 0):
        raise AppError("علامت مقدار با نوع گردش سازگار نیست.")
    it = get_item(conn, item_id)
    if not it["is_active"]:
        raise AppError(f"کالای {it['code']} غیرفعال است.")
    return conn.execute(
        "INSERT INTO stock_moves(item_id,warehouse_id,move_date,qty,total_cost,kind,doc_type,doc_id,"
        "doc_line_id,pair_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (item_id, warehouse_id, date, qty, total_cost, kind, doc_type, doc_id, doc_line_id, pair_id)
    ).lastrowid


def delete_doc_moves(conn, doc_type, doc_id) -> set[int]:
    items = {r["item_id"] for r in all_(conn, "SELECT DISTINCT item_id FROM stock_moves "
                                              "WHERE doc_type=? AND doc_id=?", (doc_type, doc_id))}
    # transfer_in rows reference transfer_out rows; delete them first
    conn.execute("DELETE FROM stock_moves WHERE doc_type=? AND doc_id=? AND pair_id IS NOT NULL",
                 (doc_type, doc_id))
    conn.execute("DELETE FROM stock_moves WHERE doc_type=? AND doc_id=?", (doc_type, doc_id))
    return items


def _ordered_moves(conn, item_id):
    """Processing order: by date; on the same day receipts first, then transfers, then issues;
    then entry order. transfer_in rows are processed together with their transfer_out."""
    rows = all_(conn, "SELECT m.*, w.name AS wh_name FROM stock_moves m "
                      "JOIN warehouses w ON w.id=m.warehouse_id WHERE item_id=? ORDER BY move_date, id",
                (item_id,))
    pairs = {r["pair_id"]: r for r in rows if r["kind"] == "transfer_in"}
    prio = {"purchase": 0, "opening": 0, "adjust_in": 0, "transfer_out": 1, "sale": 2, "adjust_out": 2}
    main = sorted((r for r in rows if r["kind"] != "transfer_in"),
                  key=lambda r: (r["move_date"], prio[r["kind"]], r["id"]))
    return main, pairs


def replay(conn, item_id, *, write=False):
    """Run the moving-average costing for one item.

    Returns a list of kardex rows. With write=True, updates stored issue costs and
    returns (rows, changed_docs). Raises AppError on negative stock at any point."""
    item = get_item(conn, item_id)
    main, pairs = _ordered_moves(conn, item_id)
    qty = 0
    value = 0
    wh = defaultdict(int)
    out_rows = []
    changed: dict[int, int] = {}

    def issue_cost(q):
        if q == qty:
            return value
        return round_rial(div_round(value * q, qty))

    for m in main:
        kind = m["kind"]
        if kind in IN_KINDS:
            qty += m["qty"]
            value += m["total_cost"]
            wh[m["warehouse_id"]] += m["qty"]
            cost = m["total_cost"]
            out_rows.append((m, m["qty"], cost, qty, value))
            continue
        q = -m["qty"]
        if wh[m["warehouse_id"]] < q:
            short = q - wh[m["warehouse_id"]]
            raise AppError(f"موجودی کالای {item['code']} - {item['name']} در «{m['wh_name']}» "
                           f"در تاریخ {to_jalali(m['move_date'])} کافی نیست "
                           f"(کسری {fmt_qty(short)} {item['unit']}).")
        cost = issue_cost(q)
        wh[m["warehouse_id"]] -= q
        if kind == "transfer_out":
            if m["total_cost"] != -cost:
                changed[m["id"]] = -cost
            out_rows.append((m, -q, -cost, qty - q, value - cost))
            tin = pairs.get(m["id"])
            if tin is None:
                raise AppError("ردیف ورود انتقال پیدا نشد (داده ناسازگار).")
            wh[tin["warehouse_id"]] += q
            if tin["total_cost"] != cost:
                changed[tin["id"]] = cost
            out_rows.append((tin, q, cost, qty, value))
            continue
        qty -= q
        value -= cost
        if m["total_cost"] != -cost:
            changed[m["id"]] = -cost
        out_rows.append((m, -q, -cost, qty, value))
        if qty == 0 and value != 0:
            value = 0  # cannot happen (full issue takes all value) – defensive
    if not write:
        return out_rows
    docs = set()
    for move_id, new_cost in changed.items():
        conn.execute("UPDATE stock_moves SET total_cost=? WHERE id=?", (new_cost, move_id))
        mv = one(conn, "SELECT doc_type, doc_id, kind FROM stock_moves WHERE id=?", (move_id,))
        if mv["kind"] in OUT_KINDS:
            docs.add((mv["doc_type"], mv["doc_id"]))
    return out_rows, docs


def _sync_doc_line_costs(conn, doc_type, doc_id):
    if doc_type == "invoice":
        conn.execute("UPDATE invoice_lines SET cost_total = COALESCE((SELECT -SUM(total_cost) FROM "
                     "stock_moves m WHERE m.doc_type='invoice' AND m.doc_id=invoice_lines.invoice_id AND "
                     "m.doc_line_id=invoice_lines.id), 0) WHERE invoice_id=? AND "
                     "(SELECT kind FROM invoices WHERE id=?)='sale'", (doc_id, doc_id))
    else:
        conn.execute("UPDATE stock_doc_lines SET total_cost = COALESCE((SELECT -SUM(total_cost) FROM "
                     "stock_moves m WHERE m.doc_type='stock_doc' AND m.doc_id=stock_doc_lines.doc_id AND "
                     "m.doc_line_id=stock_doc_lines.id AND m.kind='adjust_out'), total_cost) "
                     "WHERE doc_id=? AND (SELECT kind FROM stock_docs WHERE id=?)='adjust_out'",
                     (doc_id, doc_id))


def recalc_items(conn, item_ids, skip_voucher_for=None):
    """Re-run costing for items and rebuild the vouchers of every posted document whose
    cost of goods changed. Must be called inside a transaction."""
    from . import invoices, stock_docs  # local import to avoid cycles
    all_docs = set()
    for iid in sorted(set(item_ids)):
        _, docs = replay(conn, iid, write=True)
        all_docs |= docs
    for doc_type, doc_id in sorted(all_docs):
        _sync_doc_line_costs(conn, doc_type, doc_id)
        if (doc_type, doc_id) == skip_voucher_for:
            continue
        if doc_type == "invoice":
            invoices.rebuild_voucher(conn, doc_id)
        else:
            stock_docs.rebuild_voucher(conn, doc_id)
    return all_docs


# ------------------------------------------------------------------ queries
def item_status(conn, item_id):
    """(qty, value, avg_unit_cost_as_Decimal) as of now."""
    rows = replay(conn, item_id)
    if not rows:
        return 0, 0, None
    _, _, _, qty, value = rows[-1]
    avg = (D(value) / D(qty)) if qty else None  # value is x100, qty x1000
    if avg is not None:
        avg = avg * 1000 / 100
    return qty, value, avg


def last_purchase_unit_cost(conn, item_id):
    row = one(conn, "SELECT qty, total_cost FROM stock_moves WHERE item_id=? AND kind IN "
                    "('purchase','opening','adjust_in') ORDER BY move_date DESC, id DESC LIMIT 1",
              (item_id,))
    if not row or row["qty"] <= 0:
        return None
    return D(row["total_cost"]) / 100 / (D(row["qty"]) / 1000)


def stock_balance(conn, warehouse_id=None, as_of=None, include_zero=False):
    """Quantity per item (and warehouse) with value at moving-average cost."""
    params: list = []
    where = "1=1"
    if as_of:
        where += " AND m.move_date<=?"
        params.append(as_of)
    rows = all_(conn, f"SELECT i.id, i.code, i.name, i.unit, i.sale_price, c.name AS cat_name, "
                      f"m.warehouse_id, SUM(m.qty) AS qty FROM items i "
                      f"LEFT JOIN item_categories c ON c.id=i.category_id "
                      f"LEFT JOIN stock_moves m ON m.item_id=i.id AND {where} "
                      f"GROUP BY i.id, m.warehouse_id ORDER BY i.code", params)
    totals = defaultdict(lambda: [0, 0])
    for item_id in {r["id"] for r in rows}:
        hist = replay(conn, item_id)
        if as_of:
            hist = [h for h in hist if h[0]["move_date"] <= as_of]
        if hist:
            totals[item_id] = [hist[-1][3], hist[-1][4]]
    result = []
    for r in rows:
        if warehouse_id and r["warehouse_id"] != int(warehouse_id):
            continue
        q = r["qty"] or 0
        if not include_zero and q == 0:
            continue
        tq, tv = totals[r["id"]]
        value = round_rial(div_round(tv * q, tq)) if tq else 0
        result.append({**dict(r), "qty": q, "value": value,
                       "avg_cost": (D(tv) * 10 / D(tq)) if tq else None})
    return result


def kardex(conn, item_id, warehouse_id=None):
    out = []
    wh_run = defaultdict(int)
    for m, q, cost, run_qty, run_value in replay(conn, item_id):
        wh_run[m["warehouse_id"]] += q
        if warehouse_id and m["warehouse_id"] != int(warehouse_id):
            continue
        out.append({"date": m["move_date"], "kind": m["kind"], "kind_name": KIND_NAMES[m["kind"]],
                    "warehouse": m["wh_name"], "qty": q, "cost": cost,
                    "unit_cost": (D(abs(cost)) * 10 / D(abs(q))) if q else None,
                    "run_qty": run_qty, "run_value": run_value, "wh_qty": wh_run[m["warehouse_id"]],
                    "doc_type": m["doc_type"], "doc_id": m["doc_id"]})
    return out


def qty_dec(q):
    return from_qty(q)
