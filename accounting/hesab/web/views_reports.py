"""Reports with Excel export."""
from __future__ import annotations

from flask import g, render_template, request

from .. import db as dbm
from ..jalali import jalali_year_start, to_jalali
from ..money import from_amt, from_qty, from_rate
from ..services import accounts, currency, excel_io, invoices, reports
from . import opt_date, xlsx_response


def _common():
    return {"date_from": opt_date("from"), "date_to": opt_date("to"),
            "include_drafts": bool(request.args.get("drafts"))}


def register(app):
    @app.route("/reports/ledger")
    def report_ledger():
        conn = g.conn
        c = _common()
        account_id = request.args.get("account_id", type=int)
        tafsili_id = request.args.get("tafsili_id", type=int)
        cur = request.args.get("currency") or None
        data = None
        if account_id or tafsili_id:
            data = reports.ledger(conn, account_id=account_id, tafsili_id=tafsili_id, currency=cur, **c)
            if request.args.get("export"):
                head = ["تاریخ", "شماره سند", "حساب", "تفصیلی", "شرح", "بدهکار", "بستانکار", "مانده"]
                if cur:
                    head += ["ارز", "نرخ", "بدهکار ارزی", "بستانکار ارزی", "مانده ارزی"]
                rows = [["", "", "", "", "مانده از قبل", "", "", from_amt(data["opening"]["irr"])] +
                        (["", "", "", "", from_amt(data["opening"]["fx"])] if cur else [])]
                for r in data["rows"]:
                    row = [to_jalali(r["date"]), r["number"], f"{r['acc_code']} {r['acc_name']}",
                           r["taf_name"] or "", r["description"] or r["v_desc"], from_amt(r["debit"]),
                           from_amt(r["credit"]), from_amt(r["balance"])]
                    if cur:
                        row += [r["currency"], from_rate(r["fx_rate"]), from_amt(r["fx_debit"]),
                                from_amt(r["fx_credit"]), from_amt(r["fx_balance"])]
                    rows.append(row)
                return xlsx_response(excel_io.workbook_bytes("گردش حساب", head, rows), "ledger.xlsx")
        return render_template("report_ledger.html", data=data, account_id=account_id, tafsili_id=tafsili_id,
                               cur=cur, accounts=accounts.account_tree(conn),
                               tafsilis=dbm.all_(conn, "SELECT * FROM tafsili ORDER BY code"),
                               currencies=currency.currencies(conn))

    @app.route("/reports/trial-balance")
    def report_trial():
        c = _common()
        level = request.args.get("level", 3, type=int)
        data = reports.trial_balance(g.conn, level=level, **c)
        if request.args.get("export"):
            head = ["کد", "نام حساب", "مانده اول دوره بدهکار", "مانده اول دوره بستانکار", "گردش بدهکار",
                    "گردش بستانکار", "مانده بدهکار", "مانده بستانکار"]
            rows = [[r["code"], r["name"]] + [from_amt(r[k]) for k in
                                              ("opening_dr", "opening_cr", "dr", "cr", "closing_dr", "closing_cr")]
                    for r in data["rows"]]
            return xlsx_response(excel_io.workbook_bytes("تراز آزمایشی", head, rows), "trial-balance.xlsx")
        return render_template("report_trial.html", data=data, level=level, levels=accounts.LEVEL_NAMES)

    @app.route("/reports/tafsili")
    def report_tafsili():
        c = _common()
        account_id = request.args.get("account_id", type=int)
        kind = request.args.get("kind") or None
        rows = reports.tafsili_balances(g.conn, account_id=account_id, kind=kind, **c)
        if request.args.get("export"):
            head = ["کد", "نام", "مانده اول دوره", "گردش بدهکار", "گردش بستانکار", "مانده"]
            data = [[r["code"], r["name"], from_amt(r["opening"]), from_amt(r["dr"]), from_amt(r["cr"]),
                     from_amt(r["closing"])] for r in rows]
            return xlsx_response(excel_io.workbook_bytes("مانده تفصیلی", head, data), "tafsili.xlsx")
        return render_template("report_tafsili.html", rows=rows, account_id=account_id, kind=kind,
                               accounts=accounts.account_tree(g.conn), kinds=accounts.TAFSILI_KINDS)

    @app.route("/reports/fx")
    def report_fx():
        as_of = opt_date("as_of") or dbm.one(g.conn, "SELECT date('now') d")["d"]
        rows = reports.fx_balances(g.conn, as_of=as_of, include_drafts=bool(request.args.get("drafts")))
        if request.args.get("export"):
            head = ["حساب", "تفصیلی", "ارز", "مانده ارزی", "مانده ریالی دفتری", "نرخ روز", "ارزش به نرخ روز",
                    "سود (زیان) تسعیر"]
            data = [[f"{r['acc_code']} {r['acc_name']}", r["taf_name"] or "", r["currency"], from_amt(r["fx"]),
                     from_amt(r["irr"]), from_rate(r["rate"]) if r["rate"] else "",
                     from_amt(r["revalued"]) if r["revalued"] is not None else "",
                     from_amt(r["diff"]) if r["diff"] is not None else ""] for r in rows]
            return xlsx_response(excel_io.workbook_bytes("مانده ارزی", head, data), "fx-balances.xlsx")
        return render_template("report_fx.html", rows=rows, as_of=as_of)

    @app.route("/reports/statements")
    def report_statements():
        conn = g.conn
        today = dbm.one(conn, "SELECT date('now') d")["d"]
        date_from = opt_date("from") or jalali_year_start(today)
        date_to = opt_date("to") or today
        drafts = bool(request.args.get("drafts"))
        pl = reports.income_statement(conn, date_from=date_from, date_to=date_to, include_drafts=drafts)
        bs = reports.balance_sheet(conn, as_of=date_to, include_drafts=drafts)
        return render_template("report_statements.html", pl=pl, bs=bs, date_from=date_from, date_to=date_to)

    @app.route("/reports/profit")
    def report_profit():
        c = _common()
        by_item = request.args.get("by") == "item"
        rows = (invoices.item_profit_report if by_item else invoices.profit_report)(
            g.conn, c["date_from"], c["date_to"])
        if request.args.get("export"):
            if by_item:
                head = ["کد کالا", "نام", "مقدار فروش", "فروش خالص ریالی", "بهای تمام شده", "سود ناخالص"]
                data = [[r["code"], r["name"], from_qty(r["qty"]), from_amt(r["revenue"]), from_amt(r["cogs"]),
                         from_amt(r["revenue"] - r["cogs"])] for r in rows]
            else:
                head = ["شماره فاکتور", "تاریخ", "مشتری", "فروش خالص ریالی", "بهای تمام شده", "سود ناخالص"]
                data = [[r["number"], to_jalali(r["date"]), r["party_name"], from_amt(r["revenue"]),
                         from_amt(r["cogs"]), from_amt(r["revenue"] - r["cogs"])] for r in rows]
            return xlsx_response(excel_io.workbook_bytes("سود ناخالص", head, data), "gross-profit.xlsx")
        return render_template("report_profit.html", rows=rows, by_item=by_item)
