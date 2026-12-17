"""Items, warehouses, stock documents, invoices, pricing."""
from __future__ import annotations

from flask import abort, flash, g, redirect, render_template, request, url_for

from .. import db as dbm
from ..jalali import to_jalali
from ..money import AppError, from_amt, from_qty, from_rate, plain
from ..services import excel_io, inventory, invoices, stock_docs
from . import form_lines, opt_date, xlsx_response
from .views_core import lookups


def _today_j(conn):
    return to_jalali(dbm.one(conn, "SELECT date('now') d")["d"])


def register(app):
    # ------------------------------------------------------------ items
    @app.route("/items", methods=["GET", "POST"])
    def items_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            if f.get("action") == "delete":
                inventory.delete_item(conn, int(f["id"]))
                flash("کالا حذف شد.", "ok")
            else:
                inventory.save_item(conn, code=f.get("code"), name=f.get("name"),
                                    category_id=int(f["category_id"]) if f.get("category_id") else None,
                                    unit=f.get("unit"), sale_price=f.get("sale_price") or 0,
                                    markup_pct=f.get("markup_pct") or None, barcode=f.get("barcode", ""),
                                    is_active=bool(f.get("is_active")),
                                    item_id=int(f["id"]) if f.get("id") else None)
                flash("کالا ذخیره شد.", "ok")
            return redirect(url_for("items_page"))
        edit = dbm.one(conn, "SELECT * FROM items WHERE id=?", (request.args["edit"],)) \
            if request.args.get("edit") else None
        cat = request.args.get("category_id", type=int)
        q = request.args.get("q", "").strip()
        sql = ("SELECT i.*, c.name AS cat_name, c.code AS cat_code FROM items i "
               "LEFT JOIN item_categories c ON c.id=i.category_id WHERE 1=1")
        params = []
        if cat:
            sql += " AND i.category_id=?"
            params.append(cat)
        if q:
            sql += " AND (i.name LIKE ? OR i.code LIKE ? OR i.barcode=?)"
            params += [f"%{q}%", f"{q}%", q]
        return render_template("items.html", rows=dbm.all_(conn, sql + " ORDER BY i.code", params), edit=edit,
                               cats=dbm.all_(conn, "SELECT * FROM item_categories ORDER BY code"),
                               suggested=inventory.suggest_item_code(conn, cat))

    @app.route("/inventory/setup", methods=["GET", "POST"])
    def inventory_setup():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            if f.get("action") == "category":
                inventory.save_category(conn, code=f.get("code"), name=f.get("name"),
                                        parent_id=int(f["parent_id"]) if f.get("parent_id") else None,
                                        markup_pct=f.get("markup_pct") or 0,
                                        category_id=int(f["id"]) if f.get("id") else None)
                flash("گروه کالا ذخیره شد.", "ok")
            else:
                inventory.save_warehouse(conn, code=f.get("code"), name=f.get("name"),
                                         is_active=bool(f.get("is_active")),
                                         warehouse_id=int(f["id"]) if f.get("id") else None)
                flash("انبار ذخیره شد.", "ok")
            return redirect(url_for("inventory_setup"))
        return render_template("inventory_setup.html",
                               cats=dbm.all_(conn, "SELECT c.*, p.code AS parent_code FROM item_categories c "
                                                   "LEFT JOIN item_categories p ON p.id=c.parent_id ORDER BY c.code"),
                               whs=dbm.all_(conn, "SELECT * FROM warehouses ORDER BY code"),
                               edit_cat=dbm.one(conn, "SELECT * FROM item_categories WHERE id=?",
                                                (request.args.get("cat", 0),)),
                               edit_wh=dbm.one(conn, "SELECT * FROM warehouses WHERE id=?",
                                               (request.args.get("wh", 0),)))

    @app.route("/stock")
    def stock_page():
        wh = request.args.get("warehouse_id", type=int)
        as_of = opt_date("as_of")
        rows = inventory.stock_balance(g.conn, warehouse_id=wh, as_of=as_of)
        if request.args.get("export"):
            whs = {w["id"]: w["name"] for w in dbm.all_(g.conn, "SELECT * FROM warehouses")}
            data = excel_io.workbook_bytes("موجودی", ["کد", "نام کالا", "گروه", "انبار", "واحد", "مقدار",
                                                      "بهای واحد", "ارزش"],
                                           [[r["code"], r["name"], r["cat_name"] or "", whs.get(r["warehouse_id"], ""),
                                             r["unit"], from_qty(r["qty"]),
                                             round(r["avg_cost"]) if r["avg_cost"] is not None else "",
                                             from_amt(r["value"])] for r in rows])
            return xlsx_response(data, "stock.xlsx")
        return render_template("stock.html", rows=rows, total=sum(r["value"] for r in rows),
                               whs=dbm.all_(g.conn, "SELECT * FROM warehouses ORDER BY code"))

    @app.route("/kardex/<int:item_id>")
    def kardex_page(item_id):
        item = inventory.get_item(g.conn, item_id)
        wh = request.args.get("warehouse_id", type=int)
        rows = inventory.kardex(g.conn, item_id, wh)
        if request.args.get("export"):
            data = excel_io.workbook_bytes("کاردکس", ["تاریخ", "نوع", "انبار", "مقدار", "بهای واحد", "مبلغ",
                                                      "مانده مقدار کل", "مانده انبار", "مانده ریالی"],
                                           [[to_jalali(r["date"]), r["kind_name"], r["warehouse"], from_qty(r["qty"]),
                                             round(r["unit_cost"]) if r["unit_cost"] is not None else "",
                                             from_amt(r["cost"]), from_qty(r["run_qty"]), from_qty(r["wh_qty"]),
                                             from_amt(r["run_value"])] for r in rows])
            return xlsx_response(data, f"kardex-{item['code']}.xlsx")
        return render_template("kardex.html", item=item, rows=rows,
                               whs=dbm.all_(g.conn, "SELECT * FROM warehouses ORDER BY code"))

    # ------------------------------------------------------ stock docs
    @app.route("/stock-docs")
    def stock_docs_page():
        return render_template("stock_docs.html", rows=stock_docs.list_docs(g.conn), kinds=stock_docs.KIND_NAMES)

    @app.route("/stock-docs/new", methods=["GET", "POST"])
    def stock_doc_new():
        kind = request.values.get("kind", "opening")
        if kind not in stock_docs.KIND_NAMES:
            abort(404)
        lines = [{}, {}, {}]
        form = {"date": _today_j(g.conn)}
        if request.method == "POST":
            f = request.form
            lines = form_lines(["item_id", "qty", "unit_cost"])
            try:
                did = stock_docs.create_doc(
                    g.conn, kind=kind, date=f.get("date"), warehouse_id=f.get("warehouse_id", type=int),
                    to_warehouse_id=f.get("to_warehouse_id", type=int), lines=lines,
                    counter_account_id=f.get("counter_account_id", type=int),
                    counter_tafsili_id=f.get("counter_tafsili_id", type=int), description=f.get("description"))
            except AppError as e:
                flash(str(e), "error")
                form = f
            else:
                flash("سند انبار ثبت شد.", "ok")
                return redirect(url_for("stock_doc_view", did=did))
        return render_template("stock_doc_form.html", kind=kind, kinds=stock_docs.KIND_NAMES, lines=lines,
                               form=form, items=dbm.all_(g.conn, "SELECT * FROM items WHERE is_active=1 ORDER BY code"),
                               **lookups(g.conn))

    @app.route("/stock-docs/<int:did>", methods=["GET", "POST"])
    def stock_doc_view(did):
        if request.method == "POST":
            stock_docs.cancel_doc(g.conn, did)
            flash("سند انبار باطل شد.", "ok")
        return render_template("stock_doc_view.html", d=stock_docs.get_doc(g.conn, did),
                               lines=stock_docs.doc_lines(g.conn, did), kinds=stock_docs.KIND_NAMES)

    # -------------------------------------------------------- invoices
    @app.route("/invoices/<kind>")
    def invoices_page(kind):
        if kind not in invoices.KIND_NAMES:
            abort(404)
        rows = invoices.list_invoices(g.conn, kind, date_from=opt_date("from"), date_to=opt_date("to"),
                                      status=request.args.get("status") or None)
        if request.args.get("export"):
            data = excel_io.workbook_bytes("فاکتورها", ["شماره", "تاریخ", "طرف حساب", "ارز", "مبلغ کل (ارز فاکتور)",
                                                        "مبلغ کل ریالی", "وضعیت", "شماره سند"],
                                           [[r["number"], to_jalali(r["date"]), r["party_name"], r["currency"],
                                             from_amt(r["total"]), from_amt(r["total_irr"]),
                                             invoices.STATUS_NAMES[r["status"]], r["voucher_number"] or ""]
                                            for r in rows])
            return xlsx_response(data, f"invoices-{kind}.xlsx")
        return render_template("invoices.html", kind=kind, rows=rows, kinds=invoices.KIND_NAMES,
                               statuses=invoices.STATUS_NAMES)

    def _invoice_form(kind, inv=None, lines=None, form=None):
        conn = g.conn
        items = dbm.all_(conn, "SELECT * FROM items WHERE is_active=1 ORDER BY code")
        prices = {}
        if kind == "sale":
            for it in items:
                p = invoices.suggested_price(conn, it["id"])
                prices[it["id"]] = str(p) if p is not None else ""
        return render_template("invoice_form.html", kind=kind, inv=inv, lines=lines or [{}, {}, {}],
                               form=form or {}, items=items, prices=prices, kinds=invoices.KIND_NAMES,
                               default_vat=dbm.get_setting(conn, "vat_pct"), **lookups(conn))

    INV_LINE_FIELDS = ["item_id", "qty", "unit_price", "discount"]

    def _header(kind):
        f = request.form
        return {"kind": kind, "number": f.get("number"), "date": f.get("date"),
                "party_id": f.get("party_id", type=int), "warehouse_id": f.get("warehouse_id", type=int),
                "currency": f.get("currency") or "IRR", "fx_rate": f.get("fx_rate"), "vat_pct": f.get("vat_pct"),
                "extra_cost": f.get("extra_cost"), "extra_cost_account_id": f.get("extra_cost_account_id", type=int),
                "extra_cost_tafsili_id": f.get("extra_cost_tafsili_id", type=int),
                "description": f.get("description")}

    @app.route("/invoices/<kind>/new", methods=["GET", "POST"])
    def invoice_new(kind):
        if kind not in invoices.KIND_NAMES:
            abort(404)
        if request.method == "POST":
            lines = form_lines(INV_LINE_FIELDS)
            try:
                with dbm.tx(g.conn):
                    iid = invoices.save_invoice(g.conn, _header(kind), lines)
                    if request.form.get("action") == "post":
                        invoices.post_invoice(g.conn, iid)
            except AppError as e:
                flash(str(e), "error")
                return _invoice_form(kind, lines=lines, form=request.form)
            flash("فاکتور ثبت شد.", "ok")
            return redirect(url_for("invoice_view", iid=iid))
        return _invoice_form(kind, form={"date": _today_j(g.conn), "vat_pct": dbm.get_setting(g.conn, "vat_pct"),
                                         "number": invoices.next_number(g.conn, kind)})

    @app.route("/invoice/<int:iid>/edit", methods=["GET", "POST"])
    def invoice_edit(iid):
        inv = invoices.get_invoice(g.conn, iid)
        if inv["status"] != "draft":
            raise AppError("فقط فاکتور پیش‌نویس قابل ویرایش است.")
        kind = inv["kind"]
        if request.method == "POST":
            lines = form_lines(INV_LINE_FIELDS)
            try:
                with dbm.tx(g.conn):
                    invoices.save_invoice(g.conn, _header(kind), lines, invoice_id=iid)
                    if request.form.get("action") == "post":
                        invoices.post_invoice(g.conn, iid)
            except AppError as e:
                flash(str(e), "error")
                return _invoice_form(kind, inv, lines, request.form)
            flash("فاکتور ذخیره شد.", "ok")
            return redirect(url_for("invoice_view", iid=iid))
        cur_dec = dbm.one(g.conn, "SELECT decimals FROM currencies WHERE code=?", (inv["currency"],))["decimals"]

        def money(v):
            return f"{from_amt(v):.{cur_dec}f}"
        lines = [{"item_id": ln["item_id"], "qty": plain(from_qty(ln["qty"])),
                  "unit_price": money(ln["unit_price"]), "discount": money(ln["discount"]) if ln["discount"] else ""}
                 for ln in invoices.invoice_lines(g.conn, iid)]
        form = {**dict(inv), "date": to_jalali(inv["date"]), "vat_pct": plain(from_amt(inv["vat_pct"])),
                "fx_rate": plain(from_rate(inv["fx_rate"])) if inv["fx_rate"] else "",
                "extra_cost": plain(from_amt(inv["extra_cost"])) if inv["extra_cost"] else ""}
        return _invoice_form(kind, inv, lines, form)

    @app.route("/invoice/<int:iid>", methods=["GET", "POST"])
    def invoice_view(iid):
        if request.method == "POST":
            act = request.form.get("action")
            if act == "post":
                invoices.post_invoice(g.conn, iid)
                flash("فاکتور قطعی شد؛ موجودی و سند حسابداری به‌روز شد.", "ok")
            elif act == "cancel":
                inv = invoices.get_invoice(g.conn, iid)
                invoices.cancel_invoice(g.conn, iid)
                flash("فاکتور حذف/باطل شد.", "ok")
                if inv["status"] == "draft":
                    return redirect(url_for("invoices_page", kind=inv["kind"]))
            return redirect(url_for("invoice_view", iid=iid))
        inv = invoices.get_invoice(g.conn, iid)
        cur = dbm.one(g.conn, "SELECT * FROM currencies WHERE code=?", (inv["currency"],))
        return render_template("invoice_view.html", inv=inv, lines=invoices.invoice_lines(g.conn, iid), cur=cur,
                               kinds=invoices.KIND_NAMES, statuses=invoices.STATUS_NAMES,
                               party=dbm.one(g.conn, "SELECT * FROM tafsili WHERE id=?", (inv["party_id"],)))

    # --------------------------------------------------------- pricing
    @app.route("/pricing", methods=["GET", "POST"])
    def pricing_page():
        conn = g.conn
        if request.method == "POST":
            ids = [int(x) for x in request.form.getlist("item_id")]
            n = invoices.apply_suggested_prices(conn, ids)
            flash(f"قیمت فروش {n} کالا به‌روز شد.", "ok")
            return redirect(url_for("pricing_page"))
        rows = []
        for it in dbm.all_(conn, "SELECT i.*, c.name AS cat_name FROM items i LEFT JOIN item_categories c "
                                 "ON c.id=i.category_id WHERE i.is_active=1 ORDER BY i.code"):
            qty, value, avg = inventory.item_status(conn, it["id"])
            last = inventory.last_purchase_unit_cost(conn, it["id"])
            rows.append({"item": it, "qty": qty, "avg": avg, "last": last,
                         "markup": invoices.item_markup(conn, it),
                         "suggested": invoices.suggested_from_cost(conn, it)})
        if request.args.get("export"):
            data = excel_io.workbook_bytes("قیمت‌گذاری", ["کد", "نام", "گروه", "موجودی", "بهای میانگین",
                                                          "آخرین بهای خرید", "درصد سود", "قیمت پیشنهادی",
                                                          "قیمت فروش فعلی"],
                                           [[r["item"]["code"], r["item"]["name"], r["item"]["cat_name"] or "",
                                             from_qty(r["qty"]), round(r["avg"]) if r["avg"] is not None else "",
                                             round(r["last"]) if r["last"] is not None else "", r["markup"],
                                             r["suggested"] if r["suggested"] is not None else "",
                                             from_amt(r["item"]["sale_price"])] for r in rows])
            return xlsx_response(data, "pricing.xlsx")
        return render_template("pricing.html", rows=rows, rounding=dbm.get_setting(conn, "price_rounding"))
