"""Flask web application (Persian, right-to-left)."""
from __future__ import annotations

import os
import secrets
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request, session,
                   url_for)
from werkzeug.security import check_password_hash

from .. import db as dbm
from ..jalali import to_jalali, to_jalali_datetime
from ..money import AppError, fmt_amt, fmt_qty, fmt_rate, from_amt, from_qty, from_rate, plain


def create_app(db_path: str | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    instance = Path(os.environ.get("HESAB_DATA", Path.cwd() / "data"))
    instance.mkdir(parents=True, exist_ok=True)
    app.config["DB_PATH"] = db_path or os.environ.get("HESAB_DB") or str(instance / "hesab.db")
    key_file = instance / "secret.key"
    secret = os.environ.get("HESAB_SECRET")
    if not secret:
        if not key_file.exists():
            key_file.write_text(secrets.token_hex(32))
        secret = key_file.read_text().strip()
    app.config["DATA_DIR"] = str(instance)
    app.config.update(SECRET_KEY=secret, TESTING=testing, MAX_CONTENT_LENGTH=20 * 1024 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

    if app.config["DB_PATH"] == ":memory:":
        shared = dbm.connect(":memory:")
        dbm.init_db(shared)
        app.config["SHARED_CONN"] = shared
    else:
        c = dbm.connect(app.config["DB_PATH"])
        dbm.init_db(c)
        c.close()

    @app.before_request
    def _open_db():
        g.conn = app.config.get("SHARED_CONN") or dbm.connect(app.config["DB_PATH"])
        g.conn.user_id = session.get("uid")
        g.user = None
        if session.get("uid"):
            g.user = dbm.one(g.conn, "SELECT * FROM users WHERE id=? AND is_active=1", (session["uid"],))
        if request.endpoint in ("login", "static"):
            return None
        if g.user is None:
            return redirect(url_for("login", next=request.full_path))
        if request.method == "POST":
            token = request.form.get("_csrf") or request.headers.get("X-CSRF")
            if not token or token != session.get("csrf"):
                abort(400, "توکن امنیتی نامعتبر است؛ صفحه را دوباره بارگذاری کنید.")
        return None

    @app.teardown_request
    def _close_db(exc):
        conn = g.pop("conn", None)
        if conn is not None and conn is not app.config.get("SHARED_CONN"):
            conn.close()

    @app.errorhandler(AppError)
    def _app_error(e):
        flash(str(e), "error")
        return redirect(request.referrer or url_for("dashboard"))

    @app.context_processor
    def _ctx():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        company = dbm.get_setting(g.conn, "company_name") if getattr(g, "conn", None) else ""
        return {"csrf_token": session["csrf"], "company": company, "user": getattr(g, "user", None)}

    app.jinja_env.filters.update({
        "amt": lambda v, d=0: fmt_amt(v, d),
        "amtb": lambda v, d=0: fmt_amt(v, d, blank_zero=True),
        "qty": lambda v: fmt_qty(v),
        "qtyb": lambda v: fmt_qty(v, blank_zero=True),
        "rate": fmt_rate,
        "jdate": to_jalali,
        "jdt": to_jalali_datetime,
        "dec_amt": lambda v: "" if v is None else plain(from_amt(v)),
        "dec_qty": lambda v: "" if v is None else _plain(from_qty(v)),
        "dec_rate": lambda v: "" if not v else _plain(from_rate(v)),
        "money": lambda v, d=0: "" if v is None else f"{v:,.{d}f}",
    })

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if request.form.get("_csrf") != session.get("csrf"):
                abort(400)
            u = dbm.one(g.conn, "SELECT * FROM users WHERE username=? AND is_active=1",
                        (request.form.get("username", "").strip(),))
            if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
                session.clear()
                session["uid"] = u["id"]
                session["csrf"] = secrets.token_hex(16)
                nxt = request.args.get("next") or ""
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
            flash("نام کاربری یا رمز عبور اشتباه است.", "error")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    from . import views_core, views_stock, views_reports, views_assets, views_excel, views_sheets  # noqa: F401
    for mod in (views_core, views_stock, views_reports, views_assets, views_excel, views_sheets):
        mod.register(app)
    if not testing and app.config["DB_PATH"] != ":memory:" and os.environ.get("HESAB_SYNC", "1") != "0":
        from ..services.gsheets import start_scheduler
        start_scheduler(app.config["DB_PATH"])
    return app


def _plain(d):
    return plain(d)


def xlsx_response(data: bytes, filename: str) -> Response:
    from urllib.parse import quote
    return Response(data, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


def form_lines(prefix_fields: list[str]) -> list[dict]:
    """Collect repeated form fields named like `account_id[]` into a list of dicts."""
    cols = {f: request.form.getlist(f + "[]") for f in prefix_fields}
    n = max((len(v) for v in cols.values()), default=0)
    return [{f: (cols[f][i] if i < len(cols[f]) else "") for f in prefix_fields} for i in range(n)]


def opt_date(name):
    """Optional Jalali date from the query string -> ISO or None."""
    from ..jalali import parse_date
    v = request.args.get(name, "").strip()
    return parse_date(v) if v else None


def admin_only(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not g.user:
            abort(403)
        return f(*a, **kw)
    return wrapper


def back(default="dashboard", **kw):
    return redirect(request.referrer or url_for(default, **kw))


__all__ = ["create_app", "xlsx_response", "form_lines", "opt_date", "flash", "render_template", "redirect",
           "url_for", "request", "g", "back"]
