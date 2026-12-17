import csv
import io
import json

import pytest

from conftest import acc
from hesab.db import scalar
from hesab.money import AppError, to_amt
from hesab.services import gsheets, invoices

SID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


class FakeResp:
    def __init__(self, status=200, text="", ctype="text/csv; charset=utf-8", payload=None):
        self.status_code = status
        self.content = text.encode("utf-8")
        self.headers = {"Content-Type": ctype}
        self._payload = payload

    def json(self):
        return self._payload


def to_csv(rows):
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue()


@pytest.fixture
def sheet(monkeypatch):
    """A fake public Google Sheet whose rows the test can change between syncs."""
    state = {"rows": [], "ctype": "text/csv", "status": 200, "calls": []}

    def fake_get(url, params=None, timeout=None):
        state["calls"].append((url, params))
        return FakeResp(state["status"], to_csv(state["rows"]), state["ctype"])
    monkeypatch.setattr(gsheets.requests, "get", fake_get)
    return state


def test_parse_url():
    assert gsheets.parse_url(f"https://docs.google.com/spreadsheets/d/{SID}/edit#gid=123") == (SID, "123")
    assert gsheets.parse_url(f"https://docs.google.com/spreadsheets/d/{SID}/edit?usp=sharing") == (SID, None)
    assert gsheets.parse_url(SID) == (SID, None)
    with pytest.raises(AppError):
        gsheets.parse_url("https://example.com/x")


def bank_link(conn, world, interval=0):
    return gsheets.save_link(conn, name="بانک", kind="bank", url=f"https://docs.google.com/spreadsheets/d/{SID}/edit#gid=7",
                             options={"bank_account_id": acc(conn, "1102"), "bank_tafsili_id": world["bank"]},
                             interval_min=interval)


def test_bank_sync_is_incremental_and_idempotent(conn, world, sheet):
    from hesab.services import excel_io
    excel_io.save_rule(conn, "کارمزد", acc(conn, "7104"))
    lid = bank_link(conn, world)
    sheet["rows"] = [["تاریخ", "شرح", "شماره پیگیری", "واریز", "برداشت"],
                     ["1405/09/01", "واریز مشتری", "1", "25,000,000", ""]]
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok and msg.startswith("1 ردیف جدید")
    assert sheet["calls"][0][1]["gid"] == "7"
    sheet["rows"].append(["1405/09/02", "کارمزد", "2", "", "50000"])
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok and msg.startswith("1 ردیف جدید") and "1 ردیف قبلاً" in msg
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok and msg.startswith("0 ردیف جدید")
    assert scalar(conn, "SELECT COUNT(*) FROM bank_lines") == 2
    assert scalar(conn, "SELECT counter_account_id FROM bank_lines WHERE reference='2'") == acc(conn, "7104")
    link = gsheets.get_link(conn, lid)
    assert link["last_status"] == "ok"


def test_private_sheet_reports_error_and_imports_nothing(conn, world, sheet):
    lid = bank_link(conn, world)
    sheet["ctype"] = "text/html"
    sheet["rows"] = [["<html>login</html>"]]
    ok, msg = gsheets.sync_link(conn, lid)
    assert not ok and "Anyone with the link" in msg
    assert gsheets.get_link(conn, lid)["last_status"] == "error"
    sheet["ctype"], sheet["status"] = "text/csv", 403
    ok, msg = gsheets.sync_link(conn, lid)
    assert not ok and "دسترسی" in msg


def test_bad_row_rolls_back_whole_sync(conn, world, sheet):
    lid = bank_link(conn, world)
    sheet["rows"] = [["تاریخ", "شرح", "واریز", "برداشت"], ["1405/09/01", "a", "100", ""], ["bad", "b", "100", ""]]
    ok, msg = gsheets.sync_link(conn, lid)
    assert not ok and "ردیف 3" in msg
    assert scalar(conn, "SELECT COUNT(*) FROM bank_lines") == 0


def sale_link(conn):
    return gsheets.save_link(conn, name="فروش", kind="sales", url=f"https://docs.google.com/spreadsheets/d/{SID}/edit",
                             options={"post": True})


def test_sales_sync_creates_each_invoice_once(conn, world, sheet):
    from test_core import purchase
    purchase(conn, world, "1405/08/01", world["item1"], 10, 100000)
    lid = sale_link(conn)
    head = ["شماره فاکتور", "تاریخ", "کد مشتری", "کد کالا", "تعداد", "فی"]
    sheet["rows"] = [head, ["S-1", "1405/09/10", "100001", "100001", "2", ""],
                     ["S-1", "1405/09/10", "100001", "100001", "1", "200000"]]
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok, msg
    inv_id = scalar(conn, "SELECT id FROM invoices WHERE number='S-1'")
    inv = invoices.get_invoice(conn, inv_id)
    assert inv["status"] == "posted" and inv["source"] == "sheet"
    assert invoices.invoice_lines(conn, inv_id)[0]["unit_price"] == to_amt(125000, 0)  # auto pricing
    sheet["rows"].append(["S-2", "1405/09/11", "100001", "100001", "1", "180000"])
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok and msg.startswith("1 فاکتور جدید") and "1 فاکتور قبلاً" in msg
    # editing an already-imported invoice in the sheet is reported, not duplicated
    sheet["rows"][2][4] = "3"
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok and "تغییر کرده" in msg
    assert scalar(conn, "SELECT COUNT(*) FROM invoices") == 3  # 1 purchase + S-1 + S-2
    # invoice number is mandatory for live sync
    sheet["rows"] = [head, ["", "1405/09/12", "100001", "100001", "1", "1"]]
    ok, msg = gsheets.sync_link(conn, lid)
    assert not ok and "شماره فاکتور" in msg


def test_service_account_mode(conn, world, monkeypatch, tmp_path):
    key = {"type": "service_account", "private_key": "x", "client_email": "bot@proj.iam.gserviceaccount.com"}
    with pytest.raises(AppError):
        gsheets.save_service_account(conn, b'{"type": "user"}', str(tmp_path))
    assert gsheets.save_service_account(conn, json.dumps(key).encode(), str(tmp_path)) == key["client_email"]
    assert gsheets.service_account_email(conn) == key["client_email"]

    calls = []

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            calls.append(url)
            if url.endswith(SID):
                return FakeResp(payload={"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}},
                                                    {"properties": {"sheetId": 55, "title": "بانک"}}]})
            # numbers come back as numbers, dates as serial numbers (46373 = 2026-12-17)
            return FakeResp(payload={"values": [["تاریخ", "شرح", "واریز", "برداشت"], [46373, "واریز", 1500000, ""]]})
    monkeypatch.setattr(gsheets, "_service_session", lambda c: FakeSession())
    lid = gsheets.save_link(conn, name="بانک خصوصی", kind="bank", auth="service",
                            url=f"https://docs.google.com/spreadsheets/d/{SID}/edit#gid=55",
                            options={"bank_account_id": acc(conn, "1102"), "bank_tafsili_id": world["bank"]})
    ok, msg = gsheets.sync_link(conn, lid)
    assert ok, msg
    assert calls[1].endswith("/values/%D8%A8%D8%A7%D9%86%DA%A9")  # resolved gid 55 -> tab «بانک»
    row = conn.execute("SELECT date, deposit FROM bank_lines").fetchone()
    assert row["date"] == "2026-12-17" and row["deposit"] == to_amt(1500000, 0)


def test_items_sync_updates_prices(conn, world, sheet):
    lid = gsheets.save_link(conn, name="قیمت", kind="items", url=SID)
    sheet["rows"] = [["کد", "نام", "قیمت فروش"], ["100001", "کالای یک", "990000"]]
    assert gsheets.sync_link(conn, lid)[0]
    assert scalar(conn, "SELECT sale_price FROM items WHERE code='100001'") == to_amt(990000, 0)


def test_due_links_and_interval_validation(conn, world):
    lid = bank_link(conn, world, interval=15)
    manual = gsheets.save_link(conn, name="دستی", kind="rates", url=SID, interval_min=0)
    due = [r["id"] for r in gsheets.due_links(conn)]
    assert lid in due and manual not in due
    conn.execute("UPDATE sheet_links SET last_sync=datetime('now') WHERE id=?", (lid,))
    assert gsheets.due_links(conn) == []
    conn.execute("UPDATE sheet_links SET last_sync=datetime('now','-16 minutes') WHERE id=?", (lid,))
    assert [r["id"] for r in gsheets.due_links(conn)] == [lid]
    with pytest.raises(AppError):
        gsheets.save_link(conn, name="x", kind="rates", url=SID, interval_min=2)
    with pytest.raises(AppError):  # bank link needs an account
        gsheets.save_link(conn, name="x", kind="bank", url=SID)
