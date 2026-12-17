import re

import pytest

from conftest import xlsx
from hesab.web import create_app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HESAB_DATA", str(tmp_path))
    app = create_app(db_path=str(tmp_path / "t.db"), testing=True)
    c = app.test_client()
    page = c.get("/login").get_data(as_text=True)
    token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    r = c.post("/login", data={"username": "admin", "password": "admin", "_csrf": token})
    assert r.status_code == 302
    c.token = re.search(r'name="_csrf" value="([^"]+)"', c.get("/").get_data(as_text=True)).group(1)
    return c


def post(c, url, data, **kw):
    data = {"_csrf": c.token, **data}
    return c.post(url, data=data, **kw)


def ok(r):
    assert r.status_code in (200, 302), r.get_data(as_text=True)[:2000]
    return r.get_data(as_text=True)


def test_requires_login(tmp_path, monkeypatch):
    monkeypatch.setenv("HESAB_DATA", str(tmp_path))
    app = create_app(db_path=str(tmp_path / "x.db"))
    r = app.test_client().get("/vouchers")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_csrf_enforced(client):
    r = client.post("/tafsili", data={"code": "1", "name": "x"})
    assert r.status_code == 400


def test_full_flow_through_ui(client):
    c = client
    ok(post(c, "/tafsili", {"code": "100001", "name": "مشتری", "kind": "company", "is_active": "1"}))
    ok(post(c, "/tafsili", {"code": "200001", "name": "فروشنده", "kind": "company", "is_active": "1"}))
    ok(post(c, "/tafsili", {"code": "300001", "name": "بانک ملت", "kind": "bank", "is_active": "1"}))
    ok(post(c, "/inventory/setup", {"action": "category", "code": "10", "name": "عمومی", "markup_pct": "20"}))
    ok(post(c, "/items", {"code": "100001", "name": "کالا", "category_id": "1", "unit": "عدد", "is_active": "1"}))
    ok(post(c, "/currencies", {"action": "rate", "currency": "USD", "date": "1405/01/01", "rate": "1,000,000"}))
    # purchase invoice and post
    r = post(c, "/invoices/purchase/new", {"number": "", "date": "1405/02/01", "party_id": "2", "warehouse_id": "1",
                                           "currency": "IRR", "vat_pct": "10", "action": "post",
                                           "item_id[]": ["1"], "qty[]": ["10"], "unit_price[]": ["1,000,000"],
                                           "discount[]": [""]})
    assert r.status_code == 302 and "/invoice/" in r.headers["Location"]
    # sale invoice in USD
    r = post(c, "/invoices/sale/new", {"number": "", "date": "1405/02/02", "party_id": "1", "warehouse_id": "1",
                                       "currency": "USD", "fx_rate": "", "vat_pct": "10", "action": "post",
                                       "item_id[]": ["1"], "qty[]": ["2"], "unit_price[]": ["1.5"],
                                       "discount[]": [""]})
    assert r.status_code == 302, r.get_data(as_text=True)[:3000]
    html = ok(c.get(r.headers["Location"]))
    assert "قطعی" in html
    # failing sale (insufficient stock) re-renders the form with an error
    r = post(c, "/invoices/sale/new", {"date": "1405/02/03", "party_id": "1", "warehouse_id": "1", "currency": "IRR",
                                       "action": "post", "item_id[]": ["1"], "qty[]": ["100"],
                                       "unit_price[]": ["1"], "discount[]": [""]})
    assert r.status_code == 200 and "کافی نیست" in r.get_data(as_text=True)
    # manual voucher (unbalanced -> error, balanced -> ok)
    r = post(c, "/vouchers/new", {"date": "1405/02/05", "description": "x", "action": "post",
                                  "account_id[]": ["16", "38"], "tafsili_id[]": ["", ""],
                                  "description[]": ["", ""], "currency[]": ["IRR", "IRR"], "fx_rate[]": ["", ""],
                                  "debit[]": ["1000", ""], "credit[]": ["", "900"]})
    assert "تراز نیست" in r.get_data(as_text=True)
    r = post(c, "/vouchers/new", {"date": "1405/02/05", "description": "x", "action": "post",
                                  "account_id[]": ["16", "38", ""], "tafsili_id[]": ["", "", ""],
                                  "description[]": ["", "", ""], "currency[]": ["IRR", "IRR", "IRR"],
                                  "fx_rate[]": ["", "", ""], "debit[]": ["1,000", "", ""], "credit[]": ["", "1000", ""]})
    assert r.status_code == 302 and "/vouchers/" in r.headers["Location"]
    ok(c.get(r.headers["Location"].replace("/vouchers/", "/vouchers/") ))
    # bank import via excel
    data = xlsx(["تاریخ", "شرح", "شماره پیگیری", "واریز", "برداشت"], [["1405/02/06", "کارمزد", "9", None, 5000]])
    import io
    r = c.post("/excel", data={"_csrf": c.token, "what": "bank", "bank_account_id": "4", "bank_tafsili_id": "3",
                               "currency": "IRR", "file": (io.BytesIO(data), "bank.xlsx")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    html = ok(c.get("/bank"))
    assert "کارمزد" in html
    # asset + depreciation
    ok(post(c, "/assets/form", {"name": "لپ‌تاپ", "category_id": "4", "acquisition_date": "1405/01/01",
                                "cost": "36,000,000"}))
    ok(post(c, "/assets/depreciation", {"year": "1405", "month": "1"}))
    # every page renders
    for url in ["/", "/accounts", "/accounts?parent=2", "/accounts?edit=3", "/tafsili", "/tafsili?edit=1",
                "/vouchers", "/vouchers/new", "/vouchers/1", "/currencies", "/settings", "/audit",
                "/items", "/items?edit=1", "/inventory/setup", "/stock", "/kardex/1", "/stock-docs",
                "/stock-docs/new?kind=opening", "/stock-docs/new?kind=transfer", "/invoices/sale",
                "/invoices/purchase", "/invoices/sale/new", "/invoices/purchase/new", "/invoice/1", "/invoice/2",
                "/pricing", "/reports/ledger", "/reports/ledger?account_id=10&currency=USD",
                "/reports/ledger?account_id=1", "/reports/trial-balance", "/reports/trial-balance?level=1",
                "/reports/tafsili", "/reports/fx", "/reports/statements", "/reports/profit",
                "/reports/profit?by=item", "/assets", "/assets/form", "/assets/form?id=1", "/assets/categories",
                "/assets/depreciation", "/excel", "/bank", "/bank?status=posted"]:
        r = c.get(url)
        assert r.status_code == 200, (url, r.get_data(as_text=True)[:3000])
    for url in ["/stock?export=1", "/kardex/1?export=1", "/invoices/sale?export=1", "/pricing?export=1",
                "/reports/ledger?account_id=1&export=1", "/reports/trial-balance?export=1",
                "/reports/tafsili?export=1", "/reports/fx?export=1", "/reports/profit?export=1",
                "/assets?export=1", "/excel/template/bank", "/excel/template/sales"]:
        r = c.get(url)
        assert r.status_code == 200 and r.data[:2] == b"PK", url


def test_edit_forms_show_plain_numbers(client):
    c = client
    ok(post(c, "/tafsili", {"code": "100001", "name": "مشتری", "kind": "company", "is_active": "1"}))
    ok(post(c, "/items", {"code": "1", "name": "کالا", "unit": "عدد", "is_active": "1"}))
    r = post(c, "/vouchers/new", {"date": "1405/02/05", "description": "draft", "action": "save",
                                  "account_id[]": ["52", "38"], "tafsili_id[]": ["", ""], "description[]": ["", ""],
                                  "currency[]": ["IRR", "IRR"], "fx_rate[]": ["", ""],
                                  "debit[]": ["10,000,000", ""], "credit[]": ["", "10000000"]})
    vid = r.headers["Location"].rsplit("/", 1)[1]
    html = ok(c.get(f"/vouchers/{vid}/edit"))
    assert 'value="10000000"' in html and "E+" not in html
    r = post(c, "/invoices/sale/new", {"date": "1405/02/03", "party_id": "1", "warehouse_id": "1", "currency": "IRR",
                                       "vat_pct": "10", "action": "save", "item_id[]": ["1"], "qty[]": ["100"],
                                       "unit_price[]": ["1000"], "discount[]": [""]})
    iid = r.headers["Location"].rsplit("/", 1)[1]
    html = ok(c.get(f"/invoice/{iid}/edit"))
    assert 'value="10"' in html and 'value="100"' in html and "E+" not in html
    assert "E+" not in ok(c.get(f"/invoice/{iid}"))


def test_sheets_page(client, monkeypatch):
    from hesab.services import gsheets
    c = client
    monkeypatch.setattr(gsheets.requests, "get", lambda url, params=None, timeout=None: type(
        "R", (), {"status_code": 200, "headers": {"Content-Type": "text/csv"},
                  "content": "کد,نام,قیمت فروش\n1,کالا,1000\n".encode()})())
    ok(c.get("/sheets"))
    r = post(c, "/sheets", {"name": "قیمت‌ها", "kind": "items", "auth": "link", "interval_min": "15", "is_active": "1",
                            "url": "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit"})
    assert r.status_code == 302
    html = ok(c.get(r.headers["Location"]))
    assert "قیمت فروش" in html and "1 ردیف داده" in html
    r = post(c, "/sheets", {"action": "sync", "id": "1"})
    html = ok(c.get("/sheets"))
    assert "1 ردیف ثبت/به‌روز شد" in html
