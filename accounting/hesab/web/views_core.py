"""Dashboard, chart of accounts, tafsili, vouchers, currencies, settings, users."""
from __future__ import annotations

from flask import flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from .. import db as dbm
from ..jalali import parse_date, to_jalali
from ..money import AppError
from ..services import accounts, currency, reports, vouchers
from . import form_lines, opt_date

LINE_FIELDS = ["account_id", "tafsili_id", "description", "currency", "fx_rate", "debit", "credit"]


def lookups(conn):
    return {"posting_accounts": accounts.posting_accounts(conn),
            "all_accounts": accounts.account_tree(conn),
            "tafsilis": dbm.all_(conn, "SELECT * FROM tafsili WHERE is_active=1 ORDER BY code"),
            "currencies": currency.currencies(conn),
            "warehouses": dbm.all_(conn, "SELECT * FROM warehouses WHERE is_active=1 ORDER BY code")}


def register(app):
    # ---------------------------------------------------------- dashboard
    @app.route("/")
    def dashboard():
        return render_template("dashboard.html", d=reports.dashboard(g.conn),
                               recent=vouchers.list_vouchers(g.conn, limit=8),
                               sources=vouchers.SOURCE_NAMES)

    # -------------------------------------------------------- accounts
    @app.route("/accounts", methods=["GET", "POST"])
    def accounts_page():
        conn = g.conn
        edit = None
        if request.method == "POST":
            f = request.form
            if f.get("action") == "delete":
                accounts.delete_account(conn, int(f["id"]))
                flash("حساب حذف شد.", "ok")
            else:
                accounts.save_account(conn, code=f.get("code"), name=f.get("name"),
                                      parent_id=int(f["parent_id"]) if f.get("parent_id") else None,
                                      type=f.get("type") or None, nature=f.get("nature", "none"),
                                      needs_tafsili=bool(f.get("needs_tafsili")),
                                      is_active=bool(f.get("is_active")),
                                      account_id=int(f["id"]) if f.get("id") else None)
                flash("حساب ذخیره شد.", "ok")
            return redirect(url_for("accounts_page"))
        if request.args.get("edit"):
            edit = dbm.one(conn, "SELECT * FROM accounts WHERE id=?", (request.args["edit"],))
        parent = request.args.get("parent", type=int)
        return render_template("accounts.html", tree=accounts.account_tree(conn), edit=edit, parent=parent,
                               suggested=accounts.suggest_child_code(conn, parent) if not edit else "",
                               types=accounts.TYPE_NAMES, natures=accounts.NATURE_NAMES,
                               levels=accounts.LEVEL_NAMES)

    @app.route("/tafsili", methods=["GET", "POST"])
    def tafsili_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            if f.get("action") == "delete":
                accounts.delete_tafsili(conn, int(f["id"]))
                flash("تفصیلی حذف شد.", "ok")
            else:
                accounts.save_tafsili(conn, code=f.get("code"), name=f.get("name"), kind=f.get("kind"),
                                      phone=f.get("phone"), national_id=f.get("national_id"),
                                      address=f.get("address"), is_active=bool(f.get("is_active")),
                                      tafsili_id=int(f["id"]) if f.get("id") else None)
                flash("تفصیلی ذخیره شد.", "ok")
            return redirect(url_for("tafsili_page"))
        edit = dbm.one(conn, "SELECT * FROM tafsili WHERE id=?", (request.args["edit"],)) \
            if request.args.get("edit") else None
        kind = request.args.get("kind") or None
        q = request.args.get("q", "").strip()
        sql = "SELECT * FROM tafsili WHERE 1=1"
        params = []
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if q:
            sql += " AND (name LIKE ? OR code LIKE ?)"
            params += [f"%{q}%", f"{q}%"]
        rows = dbm.all_(conn, sql + " ORDER BY code", params)
        return render_template("tafsili.html", rows=rows, edit=edit, kinds=accounts.TAFSILI_KINDS,
                               suggested=accounts.suggest_tafsili_code(conn))

    # -------------------------------------------------------- vouchers
    @app.route("/vouchers")
    def vouchers_page():
        rows = vouchers.list_vouchers(g.conn, date_from=opt_date("from"), date_to=opt_date("to"),
                                      status=request.args.get("status") or None,
                                      source=request.args.get("source") or None,
                                      q=request.args.get("q", "").strip() or None)
        return render_template("vouchers.html", rows=rows, sources=vouchers.SOURCE_NAMES)

    def _voucher_form(voucher=None, lines=None, form=None):
        return render_template("voucher_form.html", v=voucher, lines=lines or [{}, {}],
                               form=form or {}, **lookups(g.conn))

    @app.route("/vouchers/new", methods=["GET", "POST"])
    def voucher_new():
        if request.method == "POST":
            lines = form_lines(LINE_FIELDS)
            try:
                vid = vouchers.create_voucher(g.conn, request.form.get("date"), request.form.get("description"),
                                              lines, post=request.form.get("action") == "post")
            except AppError as e:
                flash(str(e), "error")
                return _voucher_form(lines=lines, form=request.form)
            flash("سند ثبت شد.", "ok")
            return redirect(url_for("voucher_view", vid=vid))
        return _voucher_form(form={"date": to_jalali(dbm.one(g.conn, "SELECT date('now') d")["d"])})

    @app.route("/vouchers/<int:vid>")
    def voucher_view(vid):
        v = vouchers.get_voucher(g.conn, vid)
        lines = vouchers.voucher_lines(g.conn, vid)
        rev = dbm.one(g.conn, "SELECT id, number FROM vouchers WHERE reversal_of_id=?", (vid,))
        orig = dbm.one(g.conn, "SELECT id, number FROM vouchers WHERE id=?", (v["reversal_of_id"],)) \
            if v["reversal_of_id"] else None
        return render_template("voucher_view.html", v=v, lines=lines, rev=rev, orig=orig,
                               sources=vouchers.SOURCE_NAMES, system=v["source"] in vouchers.SYSTEM_SOURCES)

    @app.route("/vouchers/<int:vid>/edit", methods=["GET", "POST"])
    def voucher_edit(vid):
        v = vouchers.get_voucher(g.conn, vid)
        if request.method == "POST":
            lines = form_lines(LINE_FIELDS)
            try:
                vouchers.update_voucher(g.conn, vid, request.form.get("date"), request.form.get("description"),
                                        lines)
                if request.form.get("action") == "post":
                    vouchers.post_voucher(g.conn, vid)
            except AppError as e:
                flash(str(e), "error")
                return _voucher_form(v, lines, request.form)
            flash("سند ذخیره شد.", "ok")
            return redirect(url_for("voucher_view", vid=vid))
        lines = []
        for ln in vouchers.voucher_lines(g.conn, vid):
            fx = ln["currency"] != "IRR"
            amount = ln["fx_amount"] if fx else (ln["debit"] or ln["credit"])
            from ..money import from_amt, from_rate, plain
            val = plain(from_amt(amount))
            lines.append({"account_id": ln["account_id"], "tafsili_id": ln["tafsili_id"] or "",
                          "description": ln["description"], "currency": ln["currency"],
                          "fx_rate": plain(from_rate(ln["fx_rate"])) if fx else "",
                          "debit": val if ln["debit"] else "", "credit": val if ln["credit"] else ""})
        return _voucher_form(v, lines, {"date": to_jalali(v["date"]), "description": v["description"]})

    @app.route("/vouchers/<int:vid>/action", methods=["POST"])
    def voucher_action(vid):
        act = request.form.get("action")
        if act == "post":
            vouchers.post_voucher(g.conn, vid)
            flash("سند قطعی شد.", "ok")
        elif act == "delete":
            vouchers.delete_voucher(g.conn, vid)
            flash("سند حذف شد.", "ok")
            return redirect(url_for("vouchers_page"))
        elif act == "reverse":
            new = vouchers.reverse_voucher(g.conn, vid, request.form.get("date") or None)
            flash("سند برگشتی صادر شد.", "ok")
            return redirect(url_for("voucher_view", vid=new))
        return redirect(url_for("voucher_view", vid=vid))

    # ------------------------------------------------------ currencies
    @app.route("/currencies", methods=["GET", "POST"])
    def currencies_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            if f.get("action") == "currency":
                currency.save_currency(conn, f.get("code"), f.get("name"), f.get("symbol", ""),
                                       f.get("decimals", 2))
                flash("ارز ذخیره شد.", "ok")
            elif f.get("action") == "delete_rate":
                currency.delete_rate(conn, int(f["id"]))
                flash("نرخ حذف شد.", "ok")
            else:
                currency.set_rate(conn, f.get("currency"), f.get("date"), f.get("rate"))
                flash("نرخ ارز ثبت شد.", "ok")
            return redirect(url_for("currencies_page"))
        latest = {c["code"]: currency.rate_on(conn, c["code"], dbm.one(conn, "SELECT date('now') d")["d"],
                                              required=False) for c in currency.currencies(conn)}
        return render_template("currencies.html", currencies=currency.currencies(conn),
                               rates=currency.rates(conn, request.args.get("currency") or None)[:300],
                               latest=latest)

    # -------------------------------------------------------- settings
    @app.route("/settings", methods=["GET", "POST"])
    def settings_page():
        conn = g.conn
        keys = list(dbm.DEFAULT_SETTINGS)
        if request.method == "POST":
            f = request.form
            with dbm.tx(conn):
                for k in keys:
                    if k not in f:
                        continue
                    val = f.get(k, "").strip()
                    if k == "lock_date" and val:
                        val = parse_date(val)
                    if k.startswith("acc_") and val:
                        a = accounts.account_by_code(conn, val)
                        if a is None or a["level"] != 3:
                            raise AppError(f"کد {val} برای «{k}» حساب معین معتبر نیست.")
                    dbm.set_setting(conn, k, val)
                dbm.audit(conn, "update", "settings")
            flash("تنظیمات ذخیره شد.", "ok")
            return redirect(url_for("settings_page"))
        values = {k: dbm.get_setting(conn, k) for k in keys}
        values["lock_date"] = to_jalali(values["lock_date"]) if values["lock_date"] else ""
        return render_template("settings.html", values=values,
                               users=dbm.all_(conn, "SELECT * FROM users ORDER BY id"),
                               accounts=accounts.posting_accounts(conn))

    @app.route("/users", methods=["POST"])
    def users_save():
        f = request.form
        conn = g.conn
        username = f.get("username", "").strip()
        pw = f.get("password", "")
        uid = f.get("id")
        if uid:
            if pw:
                if len(pw) < 6:
                    raise AppError("رمز عبور حداقل ۶ کاراکتر باشد.")
                with dbm.tx(conn):
                    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pw), uid))
            if f.get("toggle"):
                if int(uid) == g.user["id"]:
                    raise AppError("نمی‌توانید کاربر خودتان را غیرفعال کنید.")
                with dbm.tx(conn):
                    conn.execute("UPDATE users SET is_active=1-is_active WHERE id=?", (uid,))
        else:
            if not username or len(pw) < 6:
                raise AppError("نام کاربری و رمز عبور (حداقل ۶ کاراکتر) الزامی است.")
            if dbm.one(conn, "SELECT id FROM users WHERE username=?", (username,)):
                raise AppError("نام کاربری تکراری است.")
            with dbm.tx(conn):
                conn.execute("INSERT INTO users(username,password_hash,full_name) VALUES (?,?,?)",
                             (username, generate_password_hash(pw), f.get("full_name", "")))
        flash("کاربر ذخیره شد.", "ok")
        return redirect(url_for("settings_page"))

    @app.route("/audit")
    def audit_page():
        rows = dbm.all_(g.conn, "SELECT a.*, u.username FROM audit_log a LEFT JOIN users u ON u.id=a.user_id "
                                "ORDER BY a.id DESC LIMIT 500")
        return render_template("audit.html", rows=rows)
