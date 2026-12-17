"""Live Google Sheets connections."""
from __future__ import annotations

import json

from flask import current_app, flash, g, redirect, render_template, request, url_for

from .. import db as dbm
from ..money import AppError
from ..services import accounts, currency, gsheets


def register(app):
    @app.route("/sheets", methods=["GET", "POST"])
    def sheets_page():
        conn = g.conn
        if request.method == "POST":
            f = request.form
            act = f.get("action")
            if act == "service_key":
                file = request.files.get("file")
                if not file or not file.filename:
                    raise AppError("فایل JSON کلید حساب سرویس را انتخاب کنید.")
                email = gsheets.save_service_account(conn, file.read(), current_app.config["DATA_DIR"])
                flash(f"کلید ذخیره شد. شیت‌های خصوصی را با ایمیل {email} (دسترسی Viewer) به اشتراک بگذارید.", "ok")
            elif act == "delete":
                gsheets.delete_link(conn, f.get("id", type=int))
                flash("اتصال حذف شد.", "ok")
            elif act == "sync":
                ok, msg = gsheets.sync_link(conn, f.get("id", type=int))
                flash(("همگام‌سازی انجام شد: " if ok else "همگام‌سازی ناموفق؛ هیچ ردیفی ثبت نشد:\n") + msg,
                      "ok" if ok else "error")
            elif act == "sync_all":
                results = [gsheets.sync_link(conn, ln["id"]) for ln in gsheets.links(conn) if ln["is_active"]]
                bad = sum(1 for ok, _ in results if not ok)
                flash(f"{len(results)} اتصال همگام شد" + (f"؛ {bad} مورد خطا داشت (جدول زیر)." if bad else "."),
                      "error" if bad else "ok")
            else:
                kind = f.get("kind")
                opts = {}
                if kind == "bank":
                    opts = {"bank_account_id": f.get("bank_account_id", type=int),
                            "bank_tafsili_id": f.get("bank_tafsili_id", type=int),
                            "currency": f.get("currency") or "IRR", "fx_rate": f.get("fx_rate") or None}
                elif kind in ("sales", "purchases"):
                    opts = {"post": bool(f.get("post"))}
                lid = gsheets.save_link(conn, name=f.get("name"), kind=kind, url=f.get("url"),
                                        auth=f.get("auth", "link"), tab_name=f.get("tab_name", ""), options=opts,
                                        interval_min=f.get("interval_min") or 0, is_active=bool(f.get("is_active")),
                                        link_id=f.get("id", type=int))
                flash("اتصال ذخیره شد. برای اطمینان «پیش‌نمایش» را بزنید.", "ok")
                return redirect(url_for("sheets_page", preview=lid))
            return redirect(url_for("sheets_page"))
        edit = dbm.one(conn, "SELECT * FROM sheet_links WHERE id=?", (request.args.get("edit", 0),))
        prev = None
        pid = request.args.get("preview", type=int)
        if pid:
            link = gsheets.get_link(conn, pid)
            try:
                values, fields, n = gsheets.preview(conn, link)
                prev = {"link": link, "values": values, "fields": fields, "n": n}
            except AppError as e:
                prev = {"link": link, "error": str(e)}
        return render_template("sheets.html", links=gsheets.links(conn), edit=edit,
                               edit_opts=json.loads(edit["options"]) if edit else {}, prev=prev,
                               kinds=gsheets.KIND_NAMES, auths=gsheets.AUTH_NAMES, labels=gsheets.FIELD_LABELS,
                               sa_email=gsheets.service_account_email(conn),
                               accounts=accounts.posting_accounts(conn),
                               tafsilis=dbm.all_(conn, "SELECT * FROM tafsili WHERE is_active=1 ORDER BY code"),
                               currencies=currency.currencies(conn))
