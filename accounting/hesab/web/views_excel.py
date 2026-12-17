"""Excel hub: templates, bank statement import/matching, invoice & master-data import."""
from __future__ import annotations

from flask import flash, g, redirect, render_template, request, url_for

from .. import db as dbm
from ..money import AppError
from ..services import accounts, currency, excel_io
from . import xlsx_response


def register(app):
    @app.route("/excel", methods=["GET", "POST"])
    def excel_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            file = request.files.get("file")
            if not file or not file.filename:
                raise AppError("فایل اکسل را انتخاب کنید.")
            what = f.get("what")
            if what == "bank":
                res = excel_io.import_bank_statement(
                    conn, file, bank_account_id=f.get("bank_account_id", type=int),
                    bank_tafsili_id=f.get("bank_tafsili_id", type=int), currency=f.get("currency") or "IRR",
                    fx_rate=f.get("fx_rate") or None)
                flash(f"{res['added']} ردیف گردش بانک خوانده شد" +
                      (f" و {res['skipped']} ردیف تکراری نادیده گرفته شد" if res["skipped"] else "") + ".", "ok")
                return redirect(url_for("bank_page"))
            if what in ("sales", "purchases"):
                ids = excel_io.import_invoices(conn, file, kind="sale" if what == "sales" else "purchase",
                                               post=bool(f.get("post")))
                flash(f"{len(ids)} فاکتور از اکسل صادر شد.", "ok")
                return redirect(url_for("invoices_page", kind="sale" if what == "sales" else "purchase"))
            fn = {"items": excel_io.import_items, "tafsili": excel_io.import_tafsili,
                  "accounts": excel_io.import_accounts, "rates": excel_io.import_rates}.get(what)
            if fn is None:
                raise AppError("نوع ورود نامعتبر است.")
            n = fn(conn, file)
            flash(f"{n} ردیف ثبت/به‌روز شد.", "ok")
            return redirect(url_for("excel_page"))
        return render_template("excel.html", accounts=accounts.posting_accounts(conn),
                               tafsilis=dbm.all_(conn, "SELECT * FROM tafsili WHERE is_active=1 ORDER BY code"),
                               currencies=currency.currencies(conn))

    @app.route("/excel/template/<kind>")
    def excel_template(kind):
        return xlsx_response(excel_io.template_bytes(kind), f"template-{kind}.xlsx")

    @app.route("/bank", methods=["GET", "POST"])
    def bank_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            act = f.get("action")
            if act == "rule":
                excel_io.save_rule(conn, f.get("keyword"), f.get("account_id", type=int),
                                   f.get("tafsili_id", type=int))
                flash("قاعده ذخیره و روی ردیف‌های باز اعمال شد.", "ok")
            elif act == "delete_rule":
                with dbm.tx(conn):
                    conn.execute("DELETE FROM bank_rules WHERE id=?", (f.get("id", type=int),))
            elif act == "unpost":
                excel_io.unpost_bank_line(conn, f.get("id", type=int))
                flash("سند ردیف بانک حذف شد و ردیف به حالت باز برگشت.", "ok")
            else:
                ids = [int(x) for x in f.getlist("sel")]
                with dbm.tx(conn):
                    for lid in [int(x) for x in f.getlist("line_id")]:
                        acc = f.get(f"acc_{lid}", type=int)
                        taf = f.get(f"taf_{lid}", type=int)
                        excel_io.set_bank_line_counter(conn, lid, acc, taf)
                    if act == "ignore":
                        for lid in ids:
                            excel_io.ignore_bank_line(conn, lid)
                    elif act == "post":
                        if not ids:
                            raise AppError("هیچ ردیفی انتخاب نشده است.")
                        n = excel_io.post_bank_lines(conn, ids)
                if act == "post":
                    flash(f"برای {n} ردیف گردش بانک سند حسابداری صادر شد.", "ok")
                elif act == "ignore":
                    flash("ردیف‌های انتخابی نادیده گرفته شدند.", "ok")
                else:
                    flash("حساب‌های مقابل ذخیره شد.", "ok")
            return redirect(url_for("bank_page", status=request.args.get("status", "pending")))
        status = request.args.get("status", "pending")
        return render_template("bank.html", rows=excel_io.bank_lines(conn, status or None), status=status,
                               accounts=accounts.posting_accounts(conn),
                               tafsilis=dbm.all_(conn, "SELECT * FROM tafsili WHERE is_active=1 ORDER BY code"),
                               rules=dbm.all_(conn, "SELECT r.*, a.code, a.name, t.name AS taf FROM bank_rules r "
                                                    "JOIN accounts a ON a.id=r.account_id "
                                                    "LEFT JOIN tafsili t ON t.id=r.tafsili_id ORDER BY r.keyword"))
