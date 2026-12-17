"""ارزها و نرخ تسعیر."""
from __future__ import annotations

from ..db import all_, audit, one, tx
from ..jalali import parse_date
from ..money import BASE_CURRENCY, RATE, AppError, D, to_rate


def currencies(conn):
    return all_(conn, "SELECT * FROM currencies ORDER BY is_base DESC, code")


def currency(conn, code):
    row = one(conn, "SELECT * FROM currencies WHERE code=?", ((code or "").upper(),))
    if row is None:
        raise AppError(f"ارز «{code}» تعریف نشده است.")
    return row


def save_currency(conn, code, name, symbol="", decimals=2):
    code = (code or "").strip().upper()
    if not code.isalpha() or len(code) != 3:
        raise AppError("کد ارز باید سه حرف لاتین باشد (مثل USD).")
    with tx(conn):
        conn.execute("INSERT INTO currencies(code,name,symbol,decimals) VALUES (?,?,?,?) "
                     "ON CONFLICT(code) DO UPDATE SET name=excluded.name, symbol=excluded.symbol, "
                     "decimals=excluded.decimals", (code, name, symbol, int(decimals)))


def set_rate(conn, currency_code, date, rate) -> None:
    cur = currency(conn, currency_code)
    if cur["is_base"]:
        raise AppError("برای ارز پایه (ریال) نرخ تعریف نمی‌شود.")
    iso = parse_date(date)
    r = to_rate(rate)
    if r <= 0:
        raise AppError("نرخ ارز باید بزرگ‌تر از صفر باشد.")
    with tx(conn):
        conn.execute("INSERT INTO exchange_rates(currency,rate_date,rate) VALUES (?,?,?) "
                     "ON CONFLICT(currency,rate_date) DO UPDATE SET rate=excluded.rate",
                     (cur["code"], iso, r))
        audit(conn, "set_rate", "currency", None, {"currency": cur["code"], "date": iso, "rate": str(D(rate))})


def delete_rate(conn, rate_id):
    with tx(conn):
        conn.execute("DELETE FROM exchange_rates WHERE id=?", (rate_id,))


def rate_on(conn, currency_code, iso_date, required=True) -> int:
    """Latest rate on or before date (scaled int). 1 unit for the base currency."""
    if (currency_code or BASE_CURRENCY) == BASE_CURRENCY:
        return RATE
    row = one(conn, "SELECT rate FROM exchange_rates WHERE currency=? AND rate_date<=? "
                    "ORDER BY rate_date DESC LIMIT 1", (currency_code, iso_date))
    if row is None:
        if required:
            raise AppError(f"نرخ ارز {currency_code} برای تاریخ مورد نظر ثبت نشده است.")
        return 0
    return row["rate"]


def rates(conn, currency_code=None):
    sql = "SELECT * FROM exchange_rates"
    params = ()
    if currency_code:
        sql += " WHERE currency=?"
        params = (currency_code,)
    return all_(conn, sql + " ORDER BY rate_date DESC, currency", params)
