"""Jalali (Shamsi) <-> Gregorian helpers.

Dates are stored in the database as ISO Gregorian strings (YYYY-MM-DD) so that
they sort and compare correctly; the UI shows and accepts Jalali dates.
"""
from __future__ import annotations

import datetime as _dt
import re

import jdatetime

from .money import AppError, normalize_digits

MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
          "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def today_iso() -> str:
    return _dt.date.today().isoformat()


def parse_date(value, field: str = "تاریخ") -> str:
    """Accept a Jalali date (1405/09/26), an ISO Gregorian date (2026-12-17),
    or a date/datetime object; return ISO Gregorian string."""
    if value is None or str(value).strip() == "":
        raise AppError(f"{field} وارد نشده است")
    if isinstance(value, _dt.datetime):
        return value.date().isoformat()
    if isinstance(value, _dt.date):
        return value.isoformat()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 20000 < value < 80000:
        # spreadsheet serial date (days since 1899-12-30), as returned by Google Sheets / Excel
        return (_dt.date(1899, 12, 30) + _dt.timedelta(days=int(value))).isoformat()
    if isinstance(value, jdatetime.date):
        return value.togregorian().isoformat()
    text = normalize_digits(str(value)).strip()
    m = re.fullmatch(r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})(?:[ T].*)?", text)
    if not m:
        m8 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
        if not m8:
            raise AppError(f"{field} نامعتبر است: «{value}» (نمونه: 1405/09/26)")
        m = m8
    y, mo, d = (int(x) for x in m.groups())
    try:
        if y < 1700:  # Jalali
            return jdatetime.date(y, mo, d).togregorian().isoformat()
        return _dt.date(y, mo, d).isoformat()
    except ValueError:
        raise AppError(f"{field} نامعتبر است: «{value}»")


def to_jalali(iso: str | None) -> str:
    if not iso:
        return ""
    g = _dt.date.fromisoformat(str(iso)[:10])
    j = jdatetime.date.fromgregorian(date=g)
    return f"{j.year:04d}/{j.month:02d}/{j.day:02d}"


def jalali_month_range(year: int, month: int) -> tuple[str, str]:
    """First and last Gregorian ISO dates of a Jalali month."""
    if not 1 <= month <= 12:
        raise AppError("ماه نامعتبر است")
    start = jdatetime.date(year, month, 1)
    if month == 12:
        nxt = jdatetime.date(year + 1, 1, 1)
    else:
        nxt = jdatetime.date(year, month + 1, 1)
    end = nxt.togregorian() - _dt.timedelta(days=1)
    return start.togregorian().isoformat(), end.isoformat()


def current_jalali_year_month() -> tuple[int, int]:
    j = jdatetime.date.today()
    return j.year, j.month


def jalali_year_start(iso: str | None = None) -> str:
    g = _dt.date.fromisoformat(iso) if iso else _dt.date.today()
    j = jdatetime.date.fromgregorian(date=g)
    return jdatetime.date(j.year, 1, 1).togregorian().isoformat()


def to_jalali_datetime(utc_text: str | None) -> str:
    """'YYYY-MM-DD HH:MM:SS' (UTC, as stored by SQLite) -> Jalali date and Tehran time (UTC+03:30)."""
    if not utc_text:
        return ""
    t = _dt.datetime.fromisoformat(str(utc_text)) + _dt.timedelta(hours=3, minutes=30)
    j = jdatetime.datetime.fromgregorian(datetime=t)
    return f"{j.year:04d}/{j.month:02d}/{j.day:02d} {t:%H:%M}"
