"""گزارش‌های حسابداری: گردش حساب (ریالی/ارزی)، تراز آزمایشی، مانده تفصیلی‌ها،
مانده‌های ارزی و تسعیر، سود و زیان و ترازنامه."""
from __future__ import annotations

from collections import defaultdict

from ..db import all_, one
from ..money import BASE_CURRENCY, fx_to_irr
from .currency import rate_on

_DESC_CTE = ("WITH RECURSIVE d(id) AS (SELECT id FROM accounts WHERE id=? "
             "UNION ALL SELECT a.id FROM accounts a JOIN d ON a.parent_id=d.id) ")


def _status_cond(include_drafts):
    return "" if include_drafts else " AND v.status='posted'"


def ledger(conn, *, account_id=None, tafsili_id=None, date_from=None, date_to=None, currency=None,
           include_drafts=False):
    """گردش حساب با مانده لحظه‌ای. With `currency`, only lines in that currency and FX columns."""
    cte = _DESC_CTE if account_id else ""
    where = " WHERE 1=1" + _status_cond(include_drafts)
    params: list = [account_id] if account_id else []
    if account_id:
        where += " AND l.account_id IN (SELECT id FROM d)"
    if tafsili_id:
        where += " AND l.tafsili_id=?"
        params.append(tafsili_id)
    if currency:
        where += " AND l.currency=?"
        params.append(currency)
    base = (" FROM voucher_lines l JOIN vouchers v ON v.id=l.voucher_id "
            "JOIN accounts a ON a.id=l.account_id LEFT JOIN tafsili t ON t.id=l.tafsili_id")
    opening = {"irr": 0, "fx": 0}
    if date_from:
        row = one(conn, cte + "SELECT COALESCE(SUM(l.debit-l.credit),0) AS irr, "
                  "COALESCE(SUM(CASE WHEN l.debit>0 THEN l.fx_amount ELSE -l.fx_amount END),0) AS fx"
                  + base + where + " AND v.date<?", params + [date_from])
        opening = {"irr": row["irr"], "fx": row["fx"]}
    sql = (cte + "SELECT v.id AS voucher_id, v.number, v.date, v.status, v.description AS v_desc, l.*, "
           "a.code AS acc_code, a.name AS acc_name, t.code AS taf_code, t.name AS taf_name" + base + where)
    p2 = list(params)
    if date_from:
        sql += " AND v.date>=?"
        p2.append(date_from)
    if date_to:
        sql += " AND v.date<=?"
        p2.append(date_to)
    rows = all_(conn, sql + " ORDER BY v.date, v.number, l.line_no", p2)
    run_irr, run_fx = opening["irr"], opening["fx"]
    out = []
    tot = {"debit": 0, "credit": 0, "fx_debit": 0, "fx_credit": 0}
    for r in rows:
        run_irr += r["debit"] - r["credit"]
        fx_dr = r["fx_amount"] if r["debit"] else 0
        fx_cr = r["fx_amount"] if r["credit"] else 0
        run_fx += fx_dr - fx_cr
        tot["debit"] += r["debit"]
        tot["credit"] += r["credit"]
        tot["fx_debit"] += fx_dr
        tot["fx_credit"] += fx_cr
        out.append({**dict(r), "fx_debit": fx_dr, "fx_credit": fx_cr, "balance": run_irr, "fx_balance": run_fx})
    return {"opening": opening, "rows": out, "totals": tot, "closing": {"irr": run_irr, "fx": run_fx}}


def _account_sums(conn, date_from, date_to, include_drafts, by_tafsili=False):
    """Per posting account: opening (before date_from) and period debit/credit."""
    grp = "l.account_id, l.tafsili_id" if by_tafsili else "l.account_id"
    params: list = []
    st = _status_cond(include_drafts)
    if date_from:
        open_expr = "SUM(CASE WHEN v.date<? THEN l.debit-l.credit ELSE 0 END)"
        dr_expr = "SUM(CASE WHEN v.date>=? THEN l.debit ELSE 0 END)"
        cr_expr = "SUM(CASE WHEN v.date>=? THEN l.credit ELSE 0 END)"
        params += [date_from, date_from, date_from]
    else:
        open_expr, dr_expr, cr_expr = "0", "SUM(l.debit)", "SUM(l.credit)"
    sql = (f"SELECT {grp}, {open_expr} AS opening, {dr_expr} AS dr, {cr_expr} AS cr "
           f"FROM voucher_lines l JOIN vouchers v ON v.id=l.voucher_id WHERE 1=1{st}")
    if date_to:
        sql += " AND v.date<=?"
        params.append(date_to)
    return all_(conn, sql + f" GROUP BY {grp}", params)


def trial_balance(conn, *, level=3, date_from=None, date_to=None, include_drafts=False, hide_zero=True):
    """تراز آزمایشی در سطح گروه/کل/معین."""
    accounts = {r["id"]: r for r in all_(conn, "SELECT * FROM accounts")}
    agg = defaultdict(lambda: {"opening": 0, "dr": 0, "cr": 0})
    for r in _account_sums(conn, date_from, date_to, include_drafts):
        acc_id = r["account_id"]
        node = accounts[acc_id]
        while node is not None:
            if node["level"] == level:
                a = agg[node["id"]]
                a["opening"] += r["opening"] or 0
                a["dr"] += r["dr"] or 0
                a["cr"] += r["cr"] or 0
                break
            node = accounts.get(node["parent_id"])
    rows = []
    for acc in sorted((a for a in accounts.values() if a["level"] == level), key=lambda a: a["code"]):
        a = agg.get(acc["id"], {"opening": 0, "dr": 0, "cr": 0})
        closing = a["opening"] + a["dr"] - a["cr"]
        if hide_zero and not (a["opening"] or a["dr"] or a["cr"]):
            continue
        rows.append({"id": acc["id"], "code": acc["code"], "name": acc["name"], "type": acc["type"],
                     "opening_dr": max(a["opening"], 0), "opening_cr": max(-a["opening"], 0),
                     "dr": a["dr"], "cr": a["cr"],
                     "closing_dr": max(closing, 0), "closing_cr": max(-closing, 0)})
    totals = {k: sum(r[k] for r in rows) for k in
              ("opening_dr", "opening_cr", "dr", "cr", "closing_dr", "closing_cr")}
    return {"rows": rows, "totals": totals}


def tafsili_balances(conn, *, account_id=None, kind=None, date_from=None, date_to=None, include_drafts=False):
    """مانده حساب‌های تفصیلی (اختیاری: فقط زیر یک حساب)."""
    params: list = []
    cte = ""
    sql = ("SELECT t.id, t.code, t.name, t.kind, SUM(CASE WHEN ? IS NOT NULL AND v.date<? THEN l.debit-l.credit "
           "ELSE 0 END) AS opening, SUM(CASE WHEN ? IS NULL OR v.date>=? THEN l.debit ELSE 0 END) AS dr, "
           "SUM(CASE WHEN ? IS NULL OR v.date>=? THEN l.credit ELSE 0 END) AS cr "
           "FROM voucher_lines l JOIN vouchers v ON v.id=l.voucher_id JOIN tafsili t ON t.id=l.tafsili_id "
           "WHERE 1=1" + _status_cond(include_drafts))
    params += [date_from, date_from, date_from, date_from, date_from, date_from]
    if account_id:
        cte = _DESC_CTE
        params = [account_id] + params
        sql += " AND l.account_id IN (SELECT id FROM d)"
    if kind:
        sql += " AND t.kind=?"
        params.append(kind)
    if date_to:
        sql += " AND v.date<=?"
        params.append(date_to)
    rows = []
    for r in all_(conn, cte + sql + " GROUP BY t.id ORDER BY t.code", params):
        closing = (r["opening"] or 0) + (r["dr"] or 0) - (r["cr"] or 0)
        rows.append({**dict(r), "closing": closing})
    return rows


def fx_balances(conn, *, as_of, include_drafts=False):
    """مانده‌های ارزی هر حساب/تفصیلی/ارز، ارزش دفتری ریالی و ارزش به نرخ روز (تسعیر)."""
    rows = all_(conn, "SELECT l.account_id, l.tafsili_id, l.currency, a.code AS acc_code, a.name AS acc_name, "
                      "t.code AS taf_code, t.name AS taf_name, "
                      "SUM(CASE WHEN l.debit>0 THEN l.fx_amount ELSE -l.fx_amount END) AS fx, "
                      "SUM(l.debit-l.credit) AS irr FROM voucher_lines l JOIN vouchers v ON v.id=l.voucher_id "
                      "JOIN accounts a ON a.id=l.account_id LEFT JOIN tafsili t ON t.id=l.tafsili_id "
                      "WHERE l.currency<>? AND v.date<=?" + _status_cond(include_drafts) +
                      " GROUP BY l.account_id, l.tafsili_id, l.currency ORDER BY a.code, t.code, l.currency",
                (BASE_CURRENCY, as_of))
    out = []
    for r in rows:
        if not r["fx"] and not r["irr"]:
            continue
        rate = rate_on(conn, r["currency"], as_of, required=False)
        revalued = (fx_to_irr(abs(r["fx"]), rate) * (1 if r["fx"] >= 0 else -1)) if rate else None
        out.append({**dict(r), "rate": rate, "revalued": revalued,
                    "diff": (revalued - r["irr"]) if revalued is not None else None})
    return out


def income_statement(conn, *, date_from=None, date_to=None, include_drafts=False):
    tb = trial_balance(conn, level=2, date_from=date_from, date_to=date_to,
                       include_drafts=include_drafts)
    rev, exp = [], []
    for r in tb["rows"]:
        period = r["dr"] - r["cr"]
        if r["type"] == "revenue":
            rev.append({**r, "amount": -period})
        elif r["type"] == "expense":
            exp.append({**r, "amount": period})
    total_rev = sum(r["amount"] for r in rev)
    total_exp = sum(r["amount"] for r in exp)
    return {"revenue": rev, "expense": exp, "total_revenue": total_rev, "total_expense": total_exp,
            "net": total_rev - total_exp}


def balance_sheet(conn, *, as_of, include_drafts=False):
    tb = trial_balance(conn, level=2, date_to=as_of, include_drafts=include_drafts)
    sections = {"asset": [], "liability": [], "equity": []}
    profit = 0
    for r in tb["rows"]:
        bal = r["closing_dr"] - r["closing_cr"]
        if r["type"] == "asset":
            sections["asset"].append({**r, "amount": bal})
        elif r["type"] in ("liability", "equity"):
            sections[r["type"]].append({**r, "amount": -bal})
        else:
            profit -= bal
    totals = {k: sum(x["amount"] for x in v) for k, v in sections.items()}
    return {"sections": sections, "profit": profit, "totals": totals,
            "balanced": totals["asset"] == totals["liability"] + totals["equity"] + profit}


def dashboard(conn):
    def bal(code):
        acc = one(conn, "SELECT id FROM accounts WHERE code=?", (code,))
        if not acc:
            return 0
        r = one(conn, _DESC_CTE + "SELECT COALESCE(SUM(l.debit-l.credit),0) AS b FROM voucher_lines l "
                "JOIN vouchers v ON v.id=l.voucher_id WHERE v.status='posted' AND l.account_id IN "
                "(SELECT id FROM d)", (acc["id"],))
        return r["b"]
    return {"cash": bal("11"), "ar": bal("12"), "inventory": bal("13"), "ap": -bal("31"),
            "sales": -bal("51"), "counts": {
                "vouchers": one(conn, "SELECT COUNT(*) c FROM vouchers")["c"],
                "drafts": one(conn, "SELECT COUNT(*) c FROM vouchers WHERE status='draft'")["c"],
                "item_count": one(conn, "SELECT COUNT(*) c FROM items")["c"],
                "assets": one(conn, "SELECT COUNT(*) c FROM assets")["c"],
                "pending_bank": one(conn, "SELECT COUNT(*) c FROM bank_lines WHERE status='pending'")["c"]}}
