import datetime as dt

from tests.conftest import (TODAY, add_stock, login_as, make_buyer, make_invoice,
                      make_product, register)


def test_register_login_me_and_csrf(client):
    auth = register(client, "a@example.com")
    me = client.get("/api/me").json()
    assert me["role"] == "Admin" and me["business"]["name"] == "Sharma Distributors"
    # Missing CSRF on a write is rejected.
    r = client.post("/api/products", json={"name": "X", "sku": "X1"})
    assert r.status_code == 403
    r = client.post("/api/auth/logout", headers=auth, json={})
    assert r.status_code == 200
    assert client.get("/api/me").status_code == 401
    login_as(client, "a@example.com")
    assert client.get("/api/me").status_code == 200
    r = client.post("/api/auth/login",
                    json={"email": "a@example.com", "password": "wrong-pass"})
    assert r.status_code == 401


def test_tenant_isolation(client):
    auth_a = register(client, "tenant-a@example.com", "Business A")
    product = make_product(client, auth_a, sku="A-ONLY")
    add_stock(client, auth_a, product["id"], qty=50)
    buyer = make_buyer(client, auth_a)
    inv = make_invoice(client, auth_a, buyer["id"], product["id"], qty=5).json()

    from fastapi.testclient import TestClient
    from app.main import app
    other = TestClient(app)
    auth_b = register(other, "tenant-b@example.com", "Business B")
    assert other.get("/api/products").json()["total"] == 0
    assert other.get(f"/api/products/{product['id']}").status_code == 404
    assert other.get(f"/api/buyers/{buyer['id']}").status_code == 404
    assert other.get(f"/api/invoices/{inv['id']}").status_code == 404
    assert other.get("/api/dashboard").json()["total_products"] == 0
    # Same SKU is fine in another business, duplicate in own business is not.
    make_product(other, auth_b, sku="A-ONLY")
    r = client.post("/api/products", headers=auth_a,
                    json={"name": "Dup", "sku": "a-only"})
    assert r.status_code == 409


def test_product_batch_stock_add_and_boxes(client, auth):
    product = make_product(client, auth, pieces_per_box=12)
    out = add_stock(client, auth, product["id"], qty=2, unit_type="boxes",
                    location="shop")
    assert out["batch"]["qty_shop"] == 24  # 2 boxes x 12
    assert out["product"]["qty_total"] == 24
    assert out["product"]["stock_value"] == 240  # 24 x purchase 10
    history = client.get("/api/stock/history").json()["items"]
    assert history[0]["kind"] == "purchase" and history[0]["qty_delta"] == 24


def test_sale_fefo_deduction(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], batch="LATE", qty=50, expiry_days=200)
    add_stock(client, auth, product["id"], batch="EARLY", qty=30, expiry_days=10)
    buyer = make_buyer(client, auth)
    r = make_invoice(client, auth, buyer["id"], product["id"], qty=40)
    assert r.status_code == 200, r.text
    inv = r.json()
    assert inv["number"] == "INV-1001"
    assert inv["total"] == 600 and inv["balance"] == 600
    assert inv["status"] == "Pending"
    assert inv["due_date"] == (TODAY + dt.timedelta(days=15)).isoformat()
    batches = {b["batch_number"]: b for b in
               client.get(f"/api/products/{product['id']}").json()["batches"]}
    assert batches["EARLY"]["qty_total"] == 0   # earliest expiry sold first
    assert batches["LATE"]["qty_total"] == 40
    # Sequential numbering per business.
    inv2 = make_invoice(client, auth, buyer["id"], product["id"], qty=1).json()
    assert inv2["number"] == "INV-1002"


def test_sale_box_conversion_and_rate(client, auth):
    product = make_product(client, auth, pieces_per_box=12, selling=15)
    add_stock(client, auth, product["id"], qty=100)
    buyer = make_buyer(client, auth)
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=2,
                       unit_type="boxes").json()
    assert inv["items"][0]["qty_pieces"] == 24
    assert inv["total"] == 360  # 2 boxes x (15 x 12)
    assert client.get(f"/api/products/{product['id']}").json()["qty_total"] == 76


def test_expired_and_insufficient_stock_blocked(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], batch="OLD", qty=50, expiry_days=-1)
    buyer = make_buyer(client, auth)
    r = make_invoice(client, auth, buyer["id"], product["id"], qty=10)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "expired_stock"
    add_stock(client, auth, product["id"], batch="NEW", qty=5, expiry_days=90)
    r = make_invoice(client, auth, buyer["id"], product["id"], qty=10)
    assert r.status_code == 422  # only 5 non-expired
    r = make_invoice(client, auth, buyer["id"], product["id"], qty=500)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "insufficient_stock"
    # Nothing was deducted by the failed sales.
    assert client.get(f"/api/products/{product['id']}").json()["qty_total"] == 55


def test_transfer_and_adjustment_reason(client, auth):
    product = make_product(client, auth)
    out = add_stock(client, auth, product["id"], qty=100, location="godown")
    batch_id = out["batch"]["id"]
    r = client.post("/api/stock/transfer", headers=auth, json={
        "product_id": product["id"], "qty": 30,
        "from_location": "godown", "to_location": "shop"})
    assert r.status_code == 200, r.text
    p = r.json()["product"]
    assert p["qty_godown"] == 70 and p["qty_shop"] == 30
    # Adjustment without a reason is rejected.
    r = client.post("/api/stock/adjust", headers=auth, json={
        "batch_id": batch_id, "qty": 5, "location": "shop",
        "kind": "damaged", "reason": ""})
    assert r.status_code == 422
    r = client.post("/api/stock/adjust", headers=auth, json={
        "batch_id": batch_id, "qty": 5, "location": "shop",
        "kind": "damaged", "reason": "Packet phata hua"})
    assert r.status_code == 200
    assert r.json()["batch"]["qty_shop"] == 25
    kinds = [m["kind"] for m in client.get("/api/stock/history").json()["items"]]
    assert "transfer_out" in kinds and "transfer_in" in kinds
    assert "adjustment" in kinds


def test_scheme_and_damage_claim(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], qty=50)
    r = client.post("/api/stock/scheme", headers=auth, json={
        "product_id": product["id"], "qty": 12, "direction": "in",
        "location": "godown", "note": "10+1 scheme free goods"})
    assert r.status_code == 200, r.text
    assert r.json()["product"]["qty_total"] == 62
    r = client.post("/api/stock/scheme", headers=auth, json={
        "product_id": product["id"], "qty": 12, "direction": "out",
        "location": "shop", "note": "Buyer ko 10+1 free diya"})
    assert r.status_code == 200
    assert r.json()["product"]["qty_total"] == 50
    assert len(client.get("/api/stock/schemes").json()["items"]) == 2
    r = client.post("/api/claims", headers=auth, json={
        "company": "Sample Co", "product_id": product["id"],
        "batch_number": "B1", "qty": 5, "amount": 250})
    assert r.status_code == 200
    claim = r.json()
    assert claim["status"] == "Pending"
    r = client.patch(f"/api/claims/{claim['id']}", headers=auth,
                     json={"status": "Approved"})
    assert r.json()["status"] == "Approved"


def test_buyer_outstanding_payment_partial_to_paid(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], qty=100)
    buyer = make_buyer(client, auth, terms=30)
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=10,
                       received=50).json()
    assert inv["total"] == 150 and inv["received"] == 50
    assert inv["status"] == "Partial"
    b = client.get(f"/api/buyers/{buyer['id']}").json()
    assert b["total_supplied"] == 150 and b["total_received"] == 50
    assert b["outstanding"] == 100
    # Overpayment blocked.
    r = client.post("/api/payments", headers=auth,
                    json={"invoice_id": inv["id"], "amount": 101})
    assert r.status_code == 422
    r = client.post("/api/payments", headers=auth,
                    json={"invoice_id": inv["id"], "amount": 100, "method": "UPI"})
    assert r.status_code == 200, r.text
    assert r.json()["invoice"]["status"] == "Paid"
    assert r.json()["invoice"]["balance"] == 0
    history = client.get(f"/api/buyers/{buyer['id']}/history").json()
    assert history["buyer"]["outstanding"] == 0
    assert len(history["payments"]) == 2
    # Reminders stop once paid.
    assert client.get("/api/reminders").json()["total"] == 0


def test_reminder_schedule_whatsapp_and_mark_sent(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], qty=100)
    buyer = make_buyer(client, auth, terms=15, mobile="9876543210")
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=10).json()
    schedule = client.get("/api/reminders").json()["items"]
    assert [s["kind"] for s in schedule] == ["due-7", "due-1", "due", "overdue"]
    due = TODAY + dt.timedelta(days=15)
    assert schedule[0]["remind_on"] == (due - dt.timedelta(days=7)).isoformat()
    assert schedule[3]["remind_on"] == (due + dt.timedelta(days=1)).isoformat()
    url = schedule[0]["whatsapp_url"]
    assert url.startswith("https://wa.me/919876543210?text=")
    assert "INV-1001" in schedule[0]["message"]
    r = client.post(f"/api/reminders/{inv['id']}/sent", headers=auth,
                    json={"kind": "due-7"})
    assert r.status_code == 200
    history = client.get("/api/reminders/history").json()["items"]
    assert len(history) == 1 and history[0]["kind"] == "due-7"
    again = client.get("/api/reminders").json()["items"]
    assert again[0]["last_sent_at"] is not None


def test_expiry_alerts_grouped_and_settings(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], batch="E1", qty=10, expiry_days=5)
    add_stock(client, auth, product["id"], batch="E2", qty=10, expiry_days=20)
    add_stock(client, auth, product["id"], batch="E3", qty=10, expiry_days=80)
    add_stock(client, auth, product["id"], batch="E0", qty=10, expiry_days=-2)
    alerts = client.get("/api/expiry/alerts").json()
    assert alerts["thresholds"] == [90, 30, 7, 1]
    assert alerts["expired_count"] == 1
    counts = {g["days"]: g["count"] for g in alerts["groups"]}
    assert counts == {1: 0, 7: 1, 30: 1, 90: 1}
    # Configurable thresholds via settings (Admin).
    me = client.get("/api/me").json()["business"]
    r = client.patch("/api/settings", headers=auth, json={
        "name": me["name"], "expiry_alert_days": [60, 10]})
    assert r.status_code == 200, r.text
    alerts = client.get("/api/expiry/alerts").json()
    assert alerts["thresholds"] == [60, 10]
    assert {g["days"]: g["count"] for g in alerts["groups"]} == {10: 1, 60: 1}


def _add_member(client, auth, email, role):
    r = client.post("/api/team", headers=auth, json={
        "name": role + " User", "email": email,
        "password": "password123", "role": role})
    assert r.status_code == 200, r.text
    return r.json()


def test_roles_permissions_enforced(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], qty=100)
    buyer = make_buyer(client, auth)
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=10).json()
    _add_member(client, auth, "staff1@example.com", "Staff")
    _add_member(client, auth, "accounts1@example.com", "Accounts")
    _add_member(client, auth, "manager1@example.com", "Manager")

    staff = login_as(client, "staff1@example.com")
    # Staff: entries/delivery allowed...
    r = client.post("/api/stock/add", headers=staff, json={
        "product_id": product["id"], "batch_number": "STAFF-B", "qty": 10,
        "expiry_date": (TODAY + dt.timedelta(days=90)).isoformat()})
    assert r.status_code == 200
    assert make_invoice(client, staff, buyer["id"], product["id"], qty=1).status_code == 200
    # ...but no delete/archive, no reports/export, no payments, no team/settings.
    assert client.post(f"/api/products/{product['id']}/archive",
                       headers=staff, json={}).status_code == 403
    assert client.get("/api/reports/summary").status_code == 403
    assert client.get("/api/reports/export/sales.csv").status_code == 403
    assert client.post("/api/payments", headers=staff,
                       json={"invoice_id": inv["id"], "amount": 10}).status_code == 403
    assert client.get("/api/team").status_code == 403
    assert client.patch("/api/settings", headers=staff,
                        json={"name": "Hacked"}).status_code == 403
    assert client.post("/api/products", headers=staff,
                       json={"name": "X", "sku": "STAFF-X"}).status_code == 403

    accounts = login_as(client, "accounts1@example.com")
    # Accounts: payments + reports allowed, product/stock writes denied.
    r = client.post("/api/payments", headers=accounts,
                    json={"invoice_id": inv["id"], "amount": 50})
    assert r.status_code == 200
    assert client.get("/api/reports/summary").status_code == 200
    assert client.post("/api/products", headers=accounts,
                       json={"name": "X", "sku": "ACC-X"}).status_code == 403
    assert client.post("/api/stock/add", headers=accounts, json={
        "product_id": product["id"], "batch_number": "ACC-B", "qty": 1}).status_code == 403

    manager = login_as(client, "manager1@example.com")
    # Manager: most things, but not team/settings.
    assert client.post("/api/products", headers=manager,
                       json={"name": "Mgr Product", "sku": "MGR-1"}).status_code == 200
    assert client.get("/api/reports/summary").status_code == 200
    assert client.get("/api/team").status_code == 403
    assert client.patch("/api/settings", headers=manager,
                        json={"name": "Hacked"}).status_code == 403
    assert client.get("/api/audit").status_code == 200


def test_dashboard_numbers(client, auth):
    product = make_product(client, auth, threshold=200)
    add_stock(client, auth, product["id"], batch="D1", qty=100, expiry_days=10)
    add_stock(client, auth, product["id"], batch="D0", qty=20, expiry_days=-3)
    buyer = make_buyer(client, auth, terms=15)
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=10,
                       received=50).json()
    # Backdated overdue invoice via explicit dates.
    make_invoice(client, auth, buyer["id"], product["id"], qty=10,
                 invoice_date=(TODAY - dt.timedelta(days=40)).isoformat(),
                 due_date=(TODAY - dt.timedelta(days=25)).isoformat())
    d = client.get("/api/dashboard").json()
    assert d["total_products"] == 1
    assert d["total_stock_units"] == 100  # 120 - 20 sold
    assert d["stock_value"] == 1000
    assert d["expiry_soon_count"] == 1 and d["expired_count"] == 1
    assert d["pending_payments_count"] == 2
    assert d["pending_payments_total"] == 100 + 150
    assert d["today_collection"] == 50
    assert d["overdue_count"] == 1 and d["overdue_total"] == 150
    assert d["due_soon_count"] == 0  # first invoice due in 15 days
    assert d["low_stock_count"] == 1
    assert d["recent_transactions"]


def test_reports_and_csv_exports(client, auth):
    product = make_product(client, auth, purchase=10, selling=15)
    add_stock(client, auth, product["id"], qty=100)
    buyer = make_buyer(client, auth)
    make_invoice(client, auth, buyer["id"], product["id"], qty=10, received=150)
    report = client.get("/api/reports/summary?period=monthly").json()
    assert report["sales_total"] == 150
    assert report["profit"] == 50  # (15-10) x 10
    assert report["product_wise"][0]["qty_pieces"] == 10
    assert report["buyer_wise"][0]["sales"] == 150
    assert report["sales_daily"] and report["sales_weekly"] and report["sales_monthly"]
    assert report["stock_in"] == 100 and report["stock_out"] == 10
    for kind, needle in [("products", "SKU-1"), ("buyers", "Ramesh"),
                         ("sales", "INV-1001"), ("expiry", "B1")]:
        r = client.get(f"/api/reports/export/{kind}.csv")
        assert r.status_code == 200, kind
        assert "text/csv" in r.headers["content-type"]
        assert needle in r.text


def test_print_invoice_and_audit_log(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], qty=50)
    buyer = make_buyer(client, auth)
    inv = make_invoice(client, auth, buyer["id"], product["id"], qty=5,
                       received=25).json()
    r = client.get(f"/api/invoices/{inv['id']}/print")
    assert r.status_code == 200
    assert "INV-1001" in r.text and "Ramesh" in r.text
    actions = [a["action"] for a in client.get("/api/audit").json()["items"]]
    for expected in ("product_create", "stock_add", "buyer_create", "invoice_create"):
        assert expected in actions


def test_security_headers_and_size_limit(client, auth):
    r = client.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    big = client.post("/api/products", headers=auth,
                      json={"name": "x" * 300_000, "sku": "BIG"})
    assert big.status_code == 413


def test_confirm_password_mismatch_and_cookie_attrs(client):
    r = client.post("/api/auth/register", json={
        "business_name": "Mismatch Co", "name": "Owner",
        "email": "mismatch@example.com", "password": "password123",
        "confirm_password": "different123"})
    assert r.status_code == 422
    r = client.post("/api/auth/register", json={
        "business_name": "Match Co", "name": "Owner",
        "email": "match@example.com", "password": "password123",
        "confirm_password": "password123"})
    assert r.status_code == 200, r.text
    cookie = r.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert client.get("/api/me").status_code == 200


def test_product_unit_dropdown_values(client):
    auth = register(client, "units@example.com")
    for i, unit in enumerate(["piece", "box", "litre", "ml", "kg", "gram",
                              "dozen", "packet", "bottle", "carton"]):
        r = client.post("/api/products", headers=auth, json={
            "name": f"P{i}", "sku": f"U-{i}", "unit": unit})
        assert r.status_code == 200 and r.json()["unit"] == unit, r.text
    r = client.post("/api/products", headers=auth, json={
        "name": "Bad", "sku": "U-BAD", "unit": "furlong"})
    assert r.status_code == 422


def test_frontend_auth_and_form_fixes(client):
    html = client.get("/").text
    assert 'data-eye="aPass"' in html and 'data-eye="aPass2"' in html
    assert 'id="aPass2"' in html and "confirm_password" in html
    assert 'credentials:"same-origin"' in html and "sessionExpired" in html
    assert '<select id="pUnit">' in html
    for unit in ["litre", "kg", "gram", "dozen", "carton"]:
        assert f'value="{unit}"' in html
    assert 'input[type="number"]' in html and ".select()" in html
    # Search is in product list area, not inside New product form panel
    form = html.split('id="productFormTitle"')[1].split("Save product")[0]
    assert "productQ" not in form and "Search product" not in form


def test_dashboard_chart_data_and_public_demo(client, auth):
    product = make_product(client, auth)
    add_stock(client, auth, product["id"], batch="C1", qty=100, expiry_days=10)
    buyer = make_buyer(client, auth)
    make_invoice(client, auth, buyer["id"], product["id"], qty=10, received=50)
    d = client.get("/api/dashboard").json()
    assert d["today_sales"] == 150
    assert len(d["sales_7d"]) == 7 and d["sales_7d"][-1]["sales"] == 150
    assert d["sales_7d"][-1]["collection"] == 50
    assert d["company_stock"] and d["godown_units"] + d["shop_units"] == d["total_stock_units"]
    assert d["top_products"][0]["qty_pieces"] == 10
    assert d["top_buyers"][0]["outstanding"] == 100
    assert d["expiry_alerts"]
    home = client.get("/").text
    assert "Demo data" in home and "demoBody" in home and "Sales trend" in home


def test_dashboard_responsive_and_short_rupees(client, auth):
    home = client.get("/").text
    # Responsive grids: minmax(min(...)) + min-width:0 so cards never overflow
    assert "minmax(min(150px,100%),1fr)" in home
    assert "minmax(min(280px,100%),1fr)" in home
    assert "overflow-x:hidden" in home and ".kpi" in home and "min-width:0" in home
    assert "@media(max-width:560px)" in home
    # Short Indian rupees with full value in title/tooltip
    assert "inrShort" in home and '"Cr"' in home and '"L"' in home and '"K"' in home
    assert 'title="${esc(inr(v))}"' in home and "moneyShort" in home


def test_top_header_and_three_languages(client):
    home = client.get("/").text
    # Top header: brand left, language switcher + Log in / Register top-right
    assert 'class="topbar"' in home and 'class="hdr-brand">StockSaathi' in home
    assert 'data-lang="en"' in home and 'data-lang="hi"' in home and 'data-lang="roman"' in home
    assert "English" in home and "हिन्दी" in home and "Roman" in home
    assert 'id="hdrLogin"' in home and 'id="hdrRegister"' in home
    assert 'id="hdrUser"' in home and 'id="hdrLogout"' in home  # logged-in state
    # i18n dictionary covers English / Devanagari Hindi / Roman Hinglish, persisted
    assert "const I18N=" in home and "आज की बिक्री" in home and "Aaj ki bikri" in home
    assert "Today's sales" in home and "Maal add karo" in home and "माल" not in home.split("const I18N=")[0]
    assert 'localStorage.getItem("stocksaathi-lang")' in home
    assert 'localStorage.setItem("stocksaathi-lang",l)' in home
    assert 'if(!LANGS.includes(lang))lang="en"' in home  # default English


def test_concurrent_sales_cannot_oversell(client, auth):
    """Two simultaneous invoices for the last stock: exactly one succeeds."""
    import threading
    from fastapi.testclient import TestClient
    from app.main import app
    p = make_product(client, auth, sku="RACE-1")
    add_stock(client, auth, p["id"], qty=10)
    b = make_buyer(client, auth)
    # second session for same business (team member)
    r = client.post("/api/team", headers=auth, json={
        "name": "Staff2", "email": "race-staff@example.com",
        "password": "password123", "role": "Staff"})
    assert r.status_code == 200, r.text
    results = []

    def sell(email):
        c = TestClient(app)
        h = login_as(c, email)
        results.append(make_invoice(c, h, b["id"], p["id"], qty=10).status_code)

    # owner email is unknown here; use two staff sessions instead
    r = client.post("/api/team", headers=auth, json={
        "name": "Staff3", "email": "race-staff3@example.com",
        "password": "password123", "role": "Staff"})
    assert r.status_code == 200, r.text
    threads = [threading.Thread(target=sell, args=(e,))
               for e in ("race-staff@example.com", "race-staff3@example.com")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert sorted(results) == [200, 422], results
    detail = client.get(f"/api/products/{p['id']}", headers=auth).json()
    assert detail["qty_total"] == 0  # never negative, never oversold
    invs = client.get("/api/invoices", headers=auth).json()
    assert invs["total"] == 1  # failed sale left no partial invoice


def test_db_rate_limit_login_and_register(client):
    for _ in range(10):
        r = client.post("/api/auth/login", json={
            "email": "ratelimit@example.com", "password": "wrong-password"})
        assert r.status_code == 401
    r = client.post("/api/auth/login", json={
        "email": "ratelimit@example.com", "password": "wrong-password"})
    assert r.status_code == 429
    # hits are in the DB (shared), not process memory
    from app.db import SessionLocal
    from app.models import AuthRateHit
    from sqlalchemy import func, select
    db = SessionLocal()
    n = db.scalar(select(func.count()).select_from(AuthRateHit).where(
        AuthRateHit.bucket == "login-email:ratelimit@example.com"))
    db.close()
    assert n >= 10


def test_backup_export_admin_only_no_secrets(client, auth):
    p = make_product(client, auth, sku="BK-1")
    add_stock(client, auth, p["id"], qty=5)
    r = client.get("/api/backup/export.json", headers=auth)
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    data = r.json()
    assert data["app"] == "stocksaathi"
    assert any(x["sku"] == "BK-1" for x in data["products"])
    assert "password_hash" not in r.text and "token_hash" not in r.text
    # staff cannot export
    client.post("/api/team", headers=auth, json={
        "name": "Staff Bk", "email": "bk-staff@example.com",
        "password": "password123", "role": "Staff"})
    from fastapi.testclient import TestClient
    from app.main import app
    c2 = TestClient(app)
    h2 = login_as(c2, "bk-staff@example.com")
    assert c2.get("/api/backup/export.json", headers=h2).status_code == 403


def test_password_reset_admin_link_single_use(client, auth):
    client.post("/api/team", headers=auth, json={
        "name": "Member M", "email": "reset-me@example.com",
        "password": "oldpassword1", "role": "Staff"})
    team = client.get("/api/team", headers=auth).json()["items"]
    member = [u for u in team if u["email"] == "reset-me@example.com"][0]
    r = client.post(f"/api/team/{member['id']}/password-reset-link",
                    headers=auth, json={})
    assert r.status_code == 200, r.text
    token = r.json()["reset_token"]
    # self-service request never claims email sent, same reply for unknown
    r2 = client.post("/api/auth/password-reset/request",
                     json={"email": "nobody-xyz@example.com"})
    assert r2.status_code == 200 and "Admin" in r2.json()["message"]
    # confirm works once
    r3 = client.post("/api/auth/password-reset/confirm", json={
        "token": token, "password": "newpassword1",
        "confirm_password": "newpassword1"})
    assert r3.status_code == 200, r3.text
    r4 = client.post("/api/auth/password-reset/confirm", json={
        "token": token, "password": "anotherpass1"})
    assert r4.status_code == 422  # single-use
    from fastapi.testclient import TestClient
    from app.main import app
    c2 = TestClient(app)
    assert c2.post("/api/auth/login", json={
        "email": "reset-me@example.com", "password": "oldpassword1"}).status_code == 401
    login_as(c2, "reset-me@example.com", "newpassword1")


def test_validation_422_clear_message_not_bare_error(client, auth):
    # short password (the reported screenshot case)
    r = client.post("/api/team", headers=auth, json={
        "name": "Amit Kumar", "email": "amit2@example.com",
        "password": "short", "role": "Staff"})
    assert r.status_code == 422, r.text
    assert r.json()["error"]["message"] == "Password must be at least 8 characters"
    assert "detail" not in r.json()
    # empty name / bad email also clear
    r = client.post("/api/team", headers=auth, json={
        "name": "", "email": "amit2@example.com",
        "password": "password123", "role": "Staff"})
    assert r.status_code == 422 and "Name" in r.json()["error"]["message"]
    r = client.post("/api/team", headers=auth, json={
        "name": "Amit Kumar", "email": "not-an-email",
        "password": "password123", "role": "Staff"})
    assert r.status_code == 422
    assert r.json()["error"]["message"] == "Enter a valid email address"
    # valid add still works
    r = client.post("/api/team", headers=auth, json={
        "name": "Amit Kumar", "email": "amit2@example.com",
        "password": "password123", "role": "Staff"})
    assert r.status_code == 200, r.text


def test_toast_popup_present_in_frontend(client):
    html = client.get("/").text
    assert 'id="toasts"' in html
    assert "function toast(" in html
    assert 'toast(m,true)' in html and 'toast(m,false)' in html
    # teeno bhasha ke toast shabd
    assert "हो गया —" in html and "नहीं हुआ —" in html
    assert "Ho gaya —" in html and "Nahi hua —" in html


def test_barcode_scan_ui_and_library(client, auth):
    html = client.get("/").text
    for marker in ["scanForSearch", "scanForProduct", "scanForInvoice",
                   "scanModal", "scanManual", "BarcodeDetector", "zxing.min.js",
                   "Camera nahi chala"]:
        assert marker in html, marker
    r = client.get("/zxing.min.js")
    assert r.status_code == 200 and len(r.content) > 100_000
    # barcode se product search kaam karta hai (scan ka peeche wala hissa)
    client.post("/api/products", headers=auth, json={
        "name": "Maggi", "sku": "MAG-1", "barcode": "8901058001234"})
    r = client.get("/api/products?q=8901058001234", headers=auth)
    assert r.status_code == 200
    assert any(p["barcode"] == "8901058001234" for p in r.json()["items"])
