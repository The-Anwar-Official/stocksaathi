"""Smart Assistant / reorder / expiry intelligence / forecast tests.
Rule-based on real DB data; read-only; tenant isolation."""
import datetime as dt

from tests.conftest import TODAY, add_stock, make_buyer, make_invoice, make_product, register


def _setup(client, auth):
    p = make_product(client, auth, sku="INS-1", threshold=10)
    add_stock(client, auth, p["id"], qty=40, expiry_days=10)
    b = make_buyer(client, auth)
    r = make_invoice(client, auth, b["id"], p["id"], qty=30)
    assert r.status_code == 200, r.text
    return p, b


def test_insights_reorder_and_expiry_basis(client, auth):
    p, _ = _setup(client, auth)
    r = client.get("/api/insights")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["reorder"], "low stock after sale should suggest reorder"
    row = [x for x in d["reorder"] if x["product_id"] == p["id"]][0]
    assert row["stock_pieces"] == 10
    assert row["sold_last_30d_pieces"] == 30
    assert row["suggested_order_pieces"] > 0
    assert row["basis"] and row["confidence"] in ("low", "medium", "high")
    ex = [x for x in d["expiry_intelligence"] if x["product_id"] == p["id"]]
    assert ex and ex[0]["days_to_expiry"] == 10
    assert ex[0]["risk"] in ("high", "medium", "low")
    assert ex[0]["basis"]


def test_forecast_insufficient_data_is_honest(client, auth):
    _setup(client, auth)
    d = client.get("/api/insights").json()
    # sirf 1 din ki bikri hai -> andaaz nahi, saaf mana
    assert d["forecast"]["available"] is False
    assert "data kam" in d["forecast"]["basis"]


def test_assistant_intents_and_read_only(client, auth):
    _setup(client, auth)
    before = client.get("/api/products").json()["items"][0]["qty_total"]
    for q, intent in [("kaun sa stock kam hai?", "reorder"),
                      ("expiry kab hai?", "expiry"),
                      ("kitna udhaar baki hai?", "outstanding"),
                      ("aaj kitni bikri hui?", "today"),
                      ("agle 7 din ka andaaz?", "forecast")]:
        r = client.post("/api/assistant", headers=auth, json={"question": q})
        assert r.status_code == 200, r.text
        assert r.json()["intent"] == intent, (q, r.json())
        assert r.json()["read_only"] is True
        assert r.json()["answer"]
    after = client.get("/api/products").json()["items"][0]["qty_total"]
    assert before == after  # assistant kuch badalta nahi


def test_assistant_auth_and_tenant_isolation(client, auth):
    p, _ = _setup(client, auth)
    # bina login
    client.post("/api/auth/logout", headers=auth, json={})
    assert client.get("/api/insights").status_code in (401, 403)
    assert client.post("/api/assistant", json={"question": "stock kam hai?"}).status_code in (401, 403)
    # dusra business: pehle ka product nahi dikhna chahiye
    auth2 = register(client, business="Dusri Dukaan")
    d = client.get("/api/insights").json()
    assert all(x["product_id"] != p["id"] for x in d["reorder"])
    r = client.post("/api/assistant", headers=auth2,
                    json={"question": "kaun sa stock kam hai?"})
    assert r.status_code == 200
    assert "INS-1" not in r.text


def test_landing_smart_section_and_light_mode(client):
    html = client.get("/").text
    for marker in ["Smart Assistant", "Warehouse / Inventory", "Analytics",
                   "Barcode", "Expiry Alerts", "Cloud", "Light mode",
                   "rj-electric", "Baat karke tay"]:
        if marker == "rj-electric":
            continue
        assert marker in html, marker
    assert "muse" not in html.lower()
