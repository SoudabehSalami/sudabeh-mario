"""اسناد انبار: موجودی اول دوره، اضافی انبار، کسری انبار، انتقال بین انبارها."""
from __future__ import annotations

from ..db import all_, audit, one, scalar, setting_account_id, tx
from ..jalali import parse_date
from ..money import AppError, from_amt, qty_times_price, round_rial, to_amt, to_qty
from . import inventory
from .vouchers import check_lock, create_voucher, delete_voucher, replace_system_voucher

KIND_NAMES = {"opening": "موجودی اول دوره", "adjust_in": "اضافی انبار (رسید)",
              "adjust_out": "کسری انبار (حواله)", "transfer": "انتقال بین انبارها"}


def get_doc(conn, doc_id):
    d = one(conn, "SELECT d.*, w.name AS wh_name, w2.name AS to_wh_name, v.number AS voucher_number "
                  "FROM stock_docs d JOIN warehouses w ON w.id=d.warehouse_id "
                  "LEFT JOIN warehouses w2 ON w2.id=d.to_warehouse_id "
                  "LEFT JOIN vouchers v ON v.id=d.voucher_id WHERE d.id=?", (doc_id,))
    if d is None:
        raise AppError("سند انبار پیدا نشد.")
    return d


def doc_lines(conn, doc_id):
    return all_(conn, "SELECT l.*, i.code AS item_code, i.name AS item_name, i.unit FROM stock_doc_lines l "
                      "JOIN items i ON i.id=l.item_id WHERE doc_id=? ORDER BY l.id", (doc_id,))


def list_docs(conn, limit=500):
    return all_(conn, "SELECT d.*, w.name AS wh_name, w2.name AS to_wh_name, v.number AS voucher_number, "
                      "(SELECT SUM(total_cost) FROM stock_doc_lines WHERE doc_id=d.id) AS total "
                      "FROM stock_docs d JOIN warehouses w ON w.id=d.warehouse_id "
                      "LEFT JOIN warehouses w2 ON w2.id=d.to_warehouse_id "
                      "LEFT JOIN vouchers v ON v.id=d.voucher_id ORDER BY d.date DESC, d.id DESC LIMIT ?",
                (limit,))


def _voucher_lines(conn, d, lines):
    total = sum(x["total_cost"] for x in lines)
    if total <= 0:
        return None
    inv_acc = setting_account_id(conn, "acc_inventory")
    counter = {"account_id": d["counter_account_id"], "tafsili_id": d["counter_tafsili_id"]}
    desc = f"{KIND_NAMES[d['kind']]} شماره {d['number']}"
    if d["kind"] in ("opening", "adjust_in"):
        return [{"account_id": inv_acc, "debit": from_amt(total), "description": desc},
                {**counter, "credit": from_amt(total), "description": desc}]
    return [{**counter, "debit": from_amt(total), "description": desc},
            {"account_id": inv_acc, "credit": from_amt(total), "description": desc}]


def create_doc(conn, *, kind, date, warehouse_id, lines, to_warehouse_id=None,
               counter_account_id=None, counter_tafsili_id=None, description="") -> int:
    if kind not in KIND_NAMES:
        raise AppError("نوع سند انبار نامعتبر است.")
    iso = parse_date(date)
    check_lock(conn, iso)
    if not one(conn, "SELECT id FROM warehouses WHERE id=?", (warehouse_id or 0,)):
        raise AppError("انبار را انتخاب کنید.")
    if kind == "transfer":
        if not one(conn, "SELECT id FROM warehouses WHERE id=?", (to_warehouse_id or 0,)):
            raise AppError("انبار مقصد را انتخاب کنید.")
        if int(to_warehouse_id) == int(warehouse_id):
            raise AppError("انبار مبدأ و مقصد نباید یکسان باشند.")
        counter_account_id = counter_tafsili_id = None
    else:
        to_warehouse_id = None
        if not counter_account_id:
            counter_account_id = setting_account_id(
                conn, "acc_opening" if kind == "opening" else "acc_inv_adjust")
    with tx(conn):
        number = (scalar(conn, "SELECT MAX(number) FROM stock_docs WHERE kind=?", (kind,)) or 0) + 1
        doc_id = conn.execute(
            "INSERT INTO stock_docs(kind,number,date,warehouse_id,to_warehouse_id,counter_account_id,"
            "counter_tafsili_id,description) VALUES (?,?,?,?,?,?,?,?)",
            (kind, number, iso, warehouse_id, to_warehouse_id, counter_account_id,
             counter_tafsili_id or None, (description or "").strip())).lastrowid
        items = []
        n = 0
        for idx, ln in enumerate(lines, start=1):
            if not ln.get("item_id"):
                continue
            q = to_qty(ln.get("qty"))
            if q <= 0:
                raise AppError(f"ردیف {idx}: مقدار باید بزرگ‌تر از صفر باشد.")
            inventory.get_item(conn, ln["item_id"])
            unit_cost = total = 0
            if kind in ("opening", "adjust_in"):
                unit_cost = to_amt(ln.get("unit_cost"), 2)
                if unit_cost < 0:
                    raise AppError(f"ردیف {idx}: بهای واحد نامعتبر است.")
                total = round_rial(qty_times_price(q, unit_cost))
            line_id = conn.execute("INSERT INTO stock_doc_lines(doc_id,item_id,qty,unit_cost,total_cost) "
                                   "VALUES (?,?,?,?,?)", (doc_id, ln["item_id"], q, unit_cost, total)).lastrowid
            common = dict(item_id=ln["item_id"], date=iso, doc_type="stock_doc", doc_id=doc_id,
                          doc_line_id=line_id)
            if kind in ("opening", "adjust_in"):
                inventory.add_move(conn, warehouse_id=warehouse_id, qty=q, kind=kind, total_cost=total, **common)
            elif kind == "adjust_out":
                inventory.add_move(conn, warehouse_id=warehouse_id, qty=-q, kind="adjust_out", **common)
            else:
                out_id = inventory.add_move(conn, warehouse_id=warehouse_id, qty=-q, kind="transfer_out",
                                            **common)
                inventory.add_move(conn, warehouse_id=to_warehouse_id, qty=q, kind="transfer_in",
                                   pair_id=out_id, **common)
            items.append(ln["item_id"])
            n += 1
        if n == 0:
            raise AppError("سند انبار باید حداقل یک ردیف داشته باشد.")
        inventory.recalc_items(conn, items, skip_voucher_for=("stock_doc", doc_id))
        inventory._sync_doc_line_costs(conn, "stock_doc", doc_id)
        if kind == "adjust_out":
            conn.execute("UPDATE stock_doc_lines SET unit_cost = CASE WHEN qty>0 THEN "
                         "(total_cost*1000)/qty ELSE 0 END WHERE doc_id=?", (doc_id,))
        d = get_doc(conn, doc_id)
        vlines = _voucher_lines(conn, d, doc_lines(conn, doc_id)) if kind != "transfer" else None
        if vlines:
            vid = create_voucher(conn, iso, f"{KIND_NAMES[kind]} شماره {number} {d['description']}".strip(),
                                 vlines, source="stock", source_id=doc_id, post=True)
            conn.execute("UPDATE stock_docs SET voucher_id=? WHERE id=?", (vid, doc_id))
        audit(conn, "create", "stock_doc", doc_id, {"kind": kind})
        return doc_id


def rebuild_voucher(conn, doc_id):
    d = get_doc(conn, doc_id)
    if d["status"] != "posted" or d["kind"] == "transfer":
        return
    conn.execute("UPDATE stock_doc_lines SET unit_cost = CASE WHEN qty>0 THEN (total_cost*1000)/qty "
                 "ELSE 0 END WHERE doc_id=? AND ?='adjust_out'", (doc_id, d["kind"]))
    vlines = _voucher_lines(conn, d, doc_lines(conn, doc_id))
    desc = f"{KIND_NAMES[d['kind']]} شماره {d['number']} {d['description']}".strip()
    if d["voucher_id"] and vlines:
        replace_system_voucher(conn, d["voucher_id"], d["date"], desc, vlines)
    elif d["voucher_id"] and not vlines:
        delete_voucher(conn, d["voucher_id"], system=True)
        conn.execute("UPDATE stock_docs SET voucher_id=NULL WHERE id=?", (doc_id,))
    elif vlines:
        vid = create_voucher(conn, d["date"], desc, vlines, source="stock", source_id=doc_id, post=True)
        conn.execute("UPDATE stock_docs SET voucher_id=? WHERE id=?", (vid, doc_id))


def cancel_doc(conn, doc_id):
    with tx(conn):
        d = get_doc(conn, doc_id)
        if d["status"] != "posted":
            raise AppError("این سند قبلاً باطل شده است.")
        check_lock(conn, d["date"])
        items = inventory.delete_doc_moves(conn, "stock_doc", doc_id)
        conn.execute("UPDATE stock_docs SET status='cancelled', voucher_id=NULL WHERE id=?", (doc_id,))
        if d["voucher_id"]:
            delete_voucher(conn, d["voucher_id"], system=True)
        inventory.recalc_items(conn, items)
        audit(conn, "cancel", "stock_doc", doc_id)
