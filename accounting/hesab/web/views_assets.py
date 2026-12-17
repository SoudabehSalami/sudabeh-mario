"""Fixed assets: categories, register, depreciation."""
from __future__ import annotations

from flask import flash, g, redirect, render_template, request, url_for

from .. import db as dbm
from ..jalali import current_jalali_year_month, to_jalali
from ..money import AppError, from_amt, plain
from ..services import accounts, assets, excel_io
from . import opt_date, xlsx_response


def register(app):
    @app.route("/assets")
    def assets_page():
        as_of = opt_date("as_of")
        rows = assets.register(g.conn, as_of)
        if request.args.get("export"):
            head = ["کد اموال", "شماره پلاک", "نام", "طبقه", "تاریخ تحصیل", "بهای تمام شده", "استهلاک انباشته",
                    "ارزش دفتری", "روش", "محل", "تحویل‌گیرنده", "شماره سریال", "وضعیت"]
            data = [[r["code"], r["tag_no"], r["name"], r["cat_name"], to_jalali(r["acquisition_date"]),
                     from_amt(r["cost"]), from_amt(r["accum"]), from_amt(r["book"]), assets.METHOD_NAMES[r["method"]],
                     r["location"], r["custodian"] or "", r["serial_no"],
                     "فعال" if r["status"] == "active" else "واگذار شده"] for r in rows]
            return xlsx_response(excel_io.workbook_bytes("دفتر اموال", head, data), "assets.xlsx")
        return render_template("assets.html", rows=rows, methods=assets.METHOD_NAMES,
                               totals={k: sum(r[k] for r in rows) for k in ("cost", "accum", "book")})

    @app.route("/assets/form", methods=["GET", "POST"])
    def asset_form():
        conn = g.conn
        aid = request.values.get("id", type=int)
        if request.method == "POST":
            f = request.form
            if f.get("action") == "dispose":
                assets.dispose_asset(conn, aid, f.get("disposed_date"))
                flash("دارایی به‌عنوان واگذار شده ثبت شد.", "ok")
                return redirect(url_for("assets_page"))
            try:
                aid = assets.save_asset(
                    conn, name=f.get("name"), category_id=f.get("category_id", type=int),
                    acquisition_date=f.get("acquisition_date"), cost=f.get("cost"), salvage=f.get("salvage") or 0,
                    code=f.get("code") or None, tag_no=f.get("tag_no", "").strip(), method=f.get("method") or None,
                    useful_life_months=f.get("useful_life_months") or None, rate_pct=f.get("rate_pct") or None,
                    opening_accum=f.get("opening_accum") or 0, location=f.get("location", ""),
                    custodian_id=f.get("custodian_id", type=int), serial_no=f.get("serial_no", ""),
                    description=f.get("description", ""), asset_id=aid)
            except AppError as e:
                flash(str(e), "error")
                return _render(conn, f, aid)
            flash("دارایی ذخیره شد.", "ok")
            return redirect(url_for("assets_page"))
        form = {}
        if aid:
            a = dbm.one(conn, "SELECT * FROM assets WHERE id=?", (aid,))
            form = {**dict(a), "acquisition_date": to_jalali(a["acquisition_date"]),
                    "cost": plain(from_amt(a["cost"])), "salvage": plain(from_amt(a["salvage"])),
                    "opening_accum": plain(from_amt(a["opening_accum"])),
                    "rate_pct": plain(from_amt(a["rate_pct"]))}
        return _render(conn, form, aid)

    def _render(conn, form, aid):
        hist = []
        if aid:
            hist = dbm.all_(conn, "SELECT r.jyear, r.jmonth, e.amount, v.number, v.id AS vid FROM depreciation_entries e "
                                  "JOIN depreciation_runs r ON r.id=e.run_id LEFT JOIN vouchers v ON v.id=r.voucher_id "
                                  "WHERE e.asset_id=? ORDER BY r.period_end", (aid,))
        return render_template("asset_form.html", form=form, aid=aid, hist=hist, methods=assets.METHOD_NAMES,
                               cats=dbm.all_(conn, "SELECT * FROM asset_categories ORDER BY code"),
                               tafsilis=dbm.all_(conn, "SELECT * FROM tafsili WHERE is_active=1 ORDER BY code"))

    @app.route("/assets/categories", methods=["GET", "POST"])
    def asset_categories():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            assets.save_category(conn, code=f.get("code"), name=f.get("name"), method=f.get("method"),
                                 useful_life_months=f.get("useful_life_months") or 0, rate_pct=f.get("rate_pct") or 0,
                                 asset_account_id=f.get("asset_account_id", type=int),
                                 accum_account_id=f.get("accum_account_id", type=int),
                                 expense_account_id=f.get("expense_account_id", type=int),
                                 category_id=f.get("id", type=int))
            flash("طبقه اموال ذخیره شد.", "ok")
            return redirect(url_for("asset_categories"))
        rows = dbm.all_(conn, "SELECT c.*, a1.code AS a_code, a2.code AS ac_code, a3.code AS e_code, "
                              "(SELECT COUNT(*) FROM assets WHERE category_id=c.id) AS n FROM asset_categories c "
                              "JOIN accounts a1 ON a1.id=c.asset_account_id JOIN accounts a2 ON a2.id=c.accum_account_id "
                              "JOIN accounts a3 ON a3.id=c.expense_account_id ORDER BY c.code")
        edit = dbm.one(conn, "SELECT * FROM asset_categories WHERE id=?", (request.args.get("edit", 0),))
        return render_template("asset_categories.html", rows=rows, edit=edit, methods=assets.METHOD_NAMES,
                               accounts=accounts.posting_accounts(conn))

    @app.route("/assets/depreciation", methods=["GET", "POST"])
    def depreciation_page():
        conn = g.conn
        y, m = current_jalali_year_month()
        y = request.values.get("year", y, type=int)
        m = request.values.get("month", m, type=int)
        if request.method == "POST":
            if request.form.get("action") == "delete":
                assets.delete_run(conn, request.form.get("run_id", type=int))
                flash("ثبت استهلاک حذف شد.", "ok")
            else:
                assets.run_depreciation(conn, y, m)
                flash(f"استهلاک ماه {m}/{y} محاسبه و سند آن صادر شد.", "ok")
            return redirect(url_for("depreciation_page", year=y, month=m))
        start, end, preview = assets.preview_depreciation(conn, y, m)
        runs = dbm.all_(conn, "SELECT r.*, v.number, (SELECT SUM(amount) FROM depreciation_entries WHERE run_id=r.id) "
                              "AS total FROM depreciation_runs r LEFT JOIN vouchers v ON v.id=r.voucher_id "
                              "ORDER BY r.period_end DESC")
        return render_template("depreciation.html", y=y, mo=m, preview=preview, runs=runs,
                               total=sum(p["amount"] for p in preview))
