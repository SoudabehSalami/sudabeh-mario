import io
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hesab.db import connect, init_db, scalar  # noqa: E402
from hesab.services import accounts, currency, inventory  # noqa: E402


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_db(c, admin_password="test")
    yield c
    c.close()


def acc(conn, code):
    return scalar(conn, "SELECT id FROM accounts WHERE code=?", (code,))


@pytest.fixture
def world(conn):
    """Customer, supplier, bank, two warehouses, two items, USD rate."""
    w = {
        "customer": accounts.save_tafsili(conn, code="100001", name="مشتری الف", kind="company"),
        "supplier": accounts.save_tafsili(conn, code="200001", name="تامین‌کننده ب", kind="company"),
        "bank": accounts.save_tafsili(conn, code="300001", name="بانک ملت", kind="bank"),
        "wh1": scalar(conn, "SELECT id FROM warehouses WHERE code='01'"),
        "wh2": inventory.save_warehouse(conn, code="02", name="انبار دوم"),
    }
    cat = inventory.save_category(conn, code="10", name="لوازم", markup_pct=25)
    w["cat"] = cat
    w["item1"] = inventory.save_item(conn, code="100001", name="کالای یک", category_id=cat)
    w["item2"] = inventory.save_item(conn, code="100002", name="کالای دو", category_id=cat)
    currency.set_rate(conn, "USD", "1405/01/01", "1000000")
    currency.set_rate(conn, "EUR", "1405/01/01", "1100000")
    currency.set_rate(conn, "TRY", "1405/01/01", "30000")
    return w


def xlsx(headers, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
