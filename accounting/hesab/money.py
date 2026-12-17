"""Exact money / quantity / rate arithmetic.

Every amount is stored in the database as an INTEGER scaled by a fixed factor,
so that SQL SUM() is exact and there is never any floating-point error:

* amounts  (rial and foreign currency)  -> x 100      (2 decimals)
* quantities                            -> x 1000     (3 decimals)
* exchange rates (rial per 1 unit)      -> x 10000    (4 decimals)

Rial amounts are always kept as whole rials (multiples of 100 internally).
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

AMT = 100
QTY = 1000
RATE = 10000

BASE_CURRENCY = "IRR"

_PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٫", "01234567890123456789.")


class AppError(Exception):
    """A user-facing error (message is shown to the user, in Persian)."""


def normalize_digits(text: str) -> str:
    return str(text).translate(_PERSIAN_DIGITS)


def D(value, field: str = "مقدار") -> Decimal:
    """Parse user input (str/int/float/Decimal, Persian digits, commas) to Decimal."""
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(repr(value))
    text = normalize_digits(value).replace(",", "").replace("٬", "").replace("،", "").strip()
    if text == "":
        return Decimal(0)
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    try:
        result = Decimal(text)
    except InvalidOperation:
        raise AppError(f"{field} نامعتبر است: «{value}»")
    if not result.is_finite():
        raise AppError(f"{field} نامعتبر است: «{value}»")
    return -result if negative else result


def div_round(a: int, b: int) -> int:
    """Integer division rounded half away from zero (exact)."""
    if b == 0:
        raise ZeroDivisionError
    if b < 0:
        a, b = -a, -b
    q, r = divmod(abs(a), b)
    if 2 * r >= b:
        q += 1
    return q if a >= 0 else -q


def _scale(value, factor: int, places: int | None = None) -> int:
    d = D(value)
    if places is not None:
        d = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return int((d * factor).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_amt(value, decimals: int = 2) -> int:
    """Decimal amount -> scaled int; rounded to `decimals` places (0 for rial)."""
    return _scale(value, AMT, decimals)


def to_qty(value) -> int:
    return _scale(value, QTY, 3)


def to_rate(value) -> int:
    return _scale(value, RATE, 4)


def from_amt(i: int | None) -> Decimal:
    return Decimal(i or 0) / AMT


def from_qty(i: int | None) -> Decimal:
    return Decimal(i or 0) / QTY


def from_rate(i: int | None) -> Decimal:
    return Decimal(i or 0) / RATE


def round_rial(amt_int: int) -> int:
    """Round a scaled amount to whole rials (still scaled)."""
    return div_round(amt_int, AMT) * AMT


def round_to(amt_int: int, decimals: int) -> int:
    step = 10 ** (2 - decimals) if decimals < 2 else 1
    return div_round(amt_int, step) * step


def fx_to_irr(fx_amt: int, rate: int) -> int:
    """Foreign amount (scaled) x rate (scaled) -> rial amount (scaled, whole rials)."""
    return div_round(fx_amt * rate, RATE * AMT) * AMT


def qty_times_price(qty: int, price: int) -> int:
    """quantity (scaled) x unit price (scaled amt) -> amount (scaled, unrounded to cents)."""
    return div_round(qty * price, QTY)


def allocate(total: int, weights: list[int]) -> list[int]:
    """Split `total` proportionally to `weights` so that parts sum exactly to total
    (largest-remainder method). Works in whatever unit `total` is in."""
    if not weights:
        return []
    wsum = sum(weights)
    if wsum == 0:
        base = [0] * len(weights)
        base[-1] = total
        return base
    sign = -1 if total < 0 else 1
    t = abs(total)
    raw = [(t * w) for w in weights]
    parts = [r // wsum for r in raw]
    remainder = t - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (raw[i] % wsum), reverse=True)
    for i in order[:remainder]:
        parts[i] += 1
    return [sign * p for p in parts]


def allocate_rials(total: int, weights: list[int]) -> list[int]:
    """Like allocate(), but `total` is a scaled rial amount and every part is whole rials."""
    parts = allocate(total // AMT, weights)
    return [p * AMT for p in parts]


def plain(d) -> str:
    """Decimal -> plain string without exponent or trailing zeros (10 -> '10', 1.50 -> '1.5')."""
    s = format(D(d), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def fmt_amt(i: int | None, decimals: int = 0, blank_zero: bool = False) -> str:
    if i is None or (blank_zero and i == 0):
        return ""
    d = from_amt(i)
    q = d.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    s = f"{abs(q):,.{decimals}f}"
    return f"({s})" if q < 0 else s


def fmt_qty(i: int | None, blank_zero: bool = False) -> str:
    if i is None or (blank_zero and i == 0):
        return ""
    d = from_qty(i).normalize()
    s = f"{abs(d):,f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return f"({s})" if d < 0 else s


def fmt_rate(i: int | None) -> str:
    if not i:
        return ""
    d = from_rate(i)
    s = f"{d:,.4f}".rstrip("0").rstrip(".")
    return s
