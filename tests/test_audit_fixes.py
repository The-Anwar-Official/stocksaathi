"""Deep-audit fixes (2026-12-25): khali/bada/galat input, dates, barcode,
partial PATCH, archive/restore, CSV safety, IST date."""
import datetime as dt

from tests.conftest import TODAY, add_stock, login_as, make_buyer, make_invoice, make_product, register


def test_whitespace_only_fields_rejected(client):
    r = client.post("/api/auth/register", json={
        "business_name": "   ", "name": "Owner",
        "email": "ws@example.com", "password": "password123"})
    assert r.status_code == 422
    assert "required" in r.json()["error"]["message"]


def test_huge_numbers_rejected_not_500(client, auth):
    r = client.post("/api/products", headers=auth, json={
        "name": "P", "sku": "HUGE", "purchase_price": "99999999999999999999"})
    assert r.status_code == 422
    p = make_product(client, auth, sku="HUGE2")
    r = client.post("/api/stock/add", headers=auth, json={
        "product_id": p["id"], "batch_number": "B", "qty": "999999999999999999"})
    assert r.status_code == 422
    r = client.post("/api/stock/add", headers=auth, json={
        "product_id": p["id"], "batch_number": "B", "qty": 99999999,
        "unit_type": "boxes"})
    assert r.status_code == 422  # boxes x pieces_per_box cap


def test_duplicate_barcode_blocked(client, auth):
    make_product(client, auth, sku="BC1")
    r = client.post("/api/products", headers=auth, json={
        "name": "X", "sku": "BC2", "barcode": ""})
    assert r.status_code == 200
    client.patch(f"/api/products/{r.json()['id']}", headers=auth,
                 json={"barcode": "890123"})
    r2 = client.post("/api/products", headers=auth, json={
        "name": "Y", "sku": "BC3", "barcode": "890123"})
    assert r2.status_code == 409


def test_stock_dates_validated(client, auth):
    p = make_product(client, auth, sku="DT1")
    r = client.post("/api/stock/add", headers=auth, json={
        "product_id": p["id"], "batch_number": "B", "qty": 5,
        "mfg_date": "2027-01-01", "expiry_date": "2026-01-01"})
    assert r.status_code == 422
    r = client.post("/api/stock/add", headers=auth, json={
        "product_id": p["id"], "batch_number": "B", "qty": 5,
        "mfg_date": (TODAY + dt.timedelta(days=30)).isoformat()})
    assert r.status_code == 422


def test_buyer_email_mobile_validated(client, auth):
    r = client.post("/api/buyers", headers=auth, json={
        "name": "B", "email": "not-an-email"})
    assert r.status_code == 422
    r = client.post("/api/buyers", headers=auth, json={
        "name": "B", "mobile": "abc"})
    assert r.status_code == 422
    r = client.post("/api/buyers", headers=auth, json={
        "name": "B", "mobile": "+91 98765 43210", "email": "b@example.com"})
    assert r.status_code == 200


def test_invoice_due_before_date_and_zero_total_and_method(client, auth):
    p = make_product(client, auth, sku="INV1")
    add_stock(client, auth, p["id"], qty=50)
    b = make_buyer(client, auth)
    r = make_invoice(client, auth, b["id"], p["id"], qty=1,
                     invoice_date="2026-12-20", due_date="2026-12-01")
    assert r.status_code == 422
    r = make_invoice(client, auth, b["id"], p["id"], qty=1, rate=0)
    assert r.status_code == 422
    r = make_invoice(client, auth, b["id"], p["id"], qty=1,
                     payment_method="X" * 100)
    assert r.status_code == 422


def test_partial_patch_does_not_reset(client, auth):
    p = make_product(client, auth, sku="PP1", selling=99)
    r = client.patch(f"/api/products/{p['id']}", headers=auth,
                     json={"name": "Renamed"})
    assert r.status_code == 200
    assert r.json()["name"] == "Renamed"
    assert r.json()["selling_price"] == 99
    assert r.json()["pieces_per_box"] == 12
    b = make_buyer(client, auth, terms=45)
    r = client.patch(f"/api/buyers/{b['id']}", headers=auth,
                     json={"city": "Delhi"})
    assert r.json()["payment_terms_days"] == 45
    assert r.json()["mobile"] == "9876543210"


def test_archive_and_restore(client, auth):
    p = make_product(client, auth, sku="AR1")
    client.post(f"/api/products/{p['id']}/archive", headers=auth, json={})
    assert client.get("/api/products", headers=auth).json()["total"] == 0
    arch = client.get("/api/products?archived=true", headers=auth).json()
    assert arch["total"] == 1 and arch["items"][0]["archived"] is True
    r = client.post(f"/api/products/{p['id']}/unarchive", headers=auth, json={})
    assert r.status_code == 200 and r.json()["archived"] is False
    b = make_buyer(client, auth)
    client.post(f"/api/buyers/{b['id']}/archive", headers=auth, json={})
    r = client.post(f"/api/buyers/{b['id']}/unarchive", headers=auth, json={})
    assert r.status_code == 200 and r.json()["archived"] is False


def test_scheme_and_claim_batch_mismatch(client, auth):
    p1 = make_product(client, auth, sku="SM1")
    p2 = make_product(client, auth, sku="SM2")
    add_stock(client, auth, p2["id"], qty=50)
    batch2 = client.get(f"/api/products/{p2['id']}", headers=auth).json()["batches"][0]
    r = client.post("/api/stock/scheme", headers=auth, json={
        "product_id": p1["id"], "batch_id": batch2["id"], "qty": 5,
        "direction": "in", "note": "scheme test"})
    assert r.status_code == 422
    assert client.get(f"/api/products/{p2['id']}", headers=auth).json()["qty_total"] == 50
    r = client.post("/api/claims", headers=auth, json={
        "company": "X", "product_id": p1["id"], "batch_id": batch2["id"],
        "qty": 1, "amount": 10})
    assert r.status_code == 422
    r = client.post("/api/claims", headers=auth, json={"company": "X"})
    assert r.status_code == 422  # qty+amount dono 0


def test_expired_batch_not_transferred_to_shop(client, auth):
    p = make_product(client, auth, sku="EX1")
    add_stock(client, auth, p["id"], qty=20, expiry_days=-5)
    add_stock(client, auth, p["id"], batch="B2", qty=20, expiry_days=90)
    r = client.post("/api/stock/transfer", headers=auth, json={
        "product_id": p["id"], "qty": 20,
        "from_location": "godown", "to_location": "shop"})
    assert r.status_code == 200
    batches = client.get(f"/api/products/{p['id']}", headers=auth).json()["batches"]
    expired = [b for b in batches if b["expired"]][0]
    assert expired["qty_shop"] == 0  # expired dukaan par nahi gaya


def test_search_wildcard_is_literal(client, auth):
    make_product(client, auth, sku="SW1")
    r = client.get("/api/products?q=%25", headers=auth)  # q="%"
    assert r.json()["total"] == 0


def test_csv_formula_injection_escaped(client, auth):
    client.post("/api/products", headers=auth, json={
        "name": "=2+5", "sku": "EVIL1"})
    text = client.get("/api/reports/export/products.csv", headers=auth).text
    assert "'=2+5" in text


def test_reports_bad_period_and_unknown_api(client, auth):
    assert client.get("/api/reports?period=banana", headers=auth).status_code == 422
    r = client.get("/api/nope", headers=auth)
    assert r.status_code == 404 and "error" in r.json()


def test_invoice_date_is_ist_today(client, auth):
    p = make_product(client, auth, sku="IST1")
    add_stock(client, auth, p["id"], qty=10)
    b = make_buyer(client, auth)
    inv = make_invoice(client, auth, b["id"], p["id"], qty=1).json()
    assert inv["invoice_date"] == TODAY.isoformat()


def test_staff_cannot_reports_team_settings_audit(client, auth):
    client.post("/api/team", headers=auth, json={
        "name": "Staff One", "email": "audit-staff@example.com",
        "password": "password123", "role": "Staff"})
    staff = login_as(client, "audit-staff@example.com")
    assert client.get("/api/reports", headers=staff).status_code == 403
    assert client.get("/api/team", headers=staff).status_code == 403
    assert client.get("/api/audit", headers=staff).status_code == 403
    assert client.get("/api/backup/export.json", headers=staff).status_code == 403
    me = client.get("/api/me", headers=staff).json()
    assert "reports" not in me["permissions"] and "team" not in me["permissions"]
