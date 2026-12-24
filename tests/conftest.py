import datetime as dt
import os
import tempfile

os.environ["DATABASE_URL"] = "sqlite:///" + tempfile.mktemp(suffix=".db")

import pytest
from fastapi.testclient import TestClient
from app.db import init_db
from app.main import app

init_db()
from zoneinfo import ZoneInfo
TODAY = dt.datetime.now(ZoneInfo('Asia/Kolkata')).date()  # app ka 'aaj' IST me hai
_counter = [0]


@pytest.fixture()
def client():
    return TestClient(app)


def register(client, email=None, business="Sharma Distributors"):
    _counter[0] += 1
    email = email or f"owner{_counter[0]}@example.com"
    r = client.post("/api/auth/register", json={
        "business_name": business, "name": "Owner", "email": email,
        "password": "password123"})
    assert r.status_code == 200, r.text
    return {"X-CSRF-Token": r.json()["csrf_token"]}


@pytest.fixture()
def auth(client):
    return register(client)


def make_product(client, auth, sku="SKU-1", pieces_per_box=12, purchase=10,
                 selling=15, threshold=5):
    r = client.post("/api/products", headers=auth, json={
        "name": f"Product {sku}", "sku": sku, "category": "Food",
        "company": "Sample Co", "pieces_per_box": pieces_per_box,
        "purchase_price": purchase, "selling_price": selling,
        "low_stock_threshold": threshold, "supplier": "Supplier A"})
    assert r.status_code == 200, r.text
    return r.json()


def add_stock(client, auth, product_id, batch="B1", qty=100, expiry_days=90,
              location="godown", unit_type="pieces"):
    r = client.post("/api/stock/add", headers=auth, json={
        "product_id": product_id, "batch_number": batch, "qty": qty,
        "unit_type": unit_type, "location": location,
        "expiry_date": (TODAY + dt.timedelta(days=expiry_days)).isoformat()})
    assert r.status_code == 200, r.text
    return r.json()


def make_buyer(client, auth, terms=15, mobile="9876543210"):
    r = client.post("/api/buyers", headers=auth, json={
        "name": "Ramesh", "shop_name": "Ramesh Store", "mobile": mobile,
        "whatsapp": mobile, "city": "Jaipur", "payment_terms_days": terms})
    assert r.status_code == 200, r.text
    return r.json()


def make_invoice(client, auth, buyer_id, product_id, qty=10, received=0,
                 unit_type="pieces", rate=None, **extra):
    item = {"product_id": product_id, "qty": qty, "unit_type": unit_type}
    if rate is not None:
        item["rate"] = rate
    body = {"buyer_id": buyer_id, "items": [item], "received": received, **extra}
    return client.post("/api/invoices", headers=auth, json=body)


def login_as(client, email, password="password123"):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"X-CSRF-Token": r.json()["csrf_token"]}
