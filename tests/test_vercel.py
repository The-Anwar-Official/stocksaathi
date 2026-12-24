"""Vercel entrypoint checks: api/index.py must serve the same app."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from api.index import app as vercel_app
from app.db import default_database_url, normalize_database_url

ROOT = Path(__file__).resolve().parent.parent


def test_vercel_entrypoint_serves_frontend_and_health():
    client = TestClient(vercel_app)
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    r = client.get("/")
    assert r.status_code == 200
    assert "StockSaathi" in r.text


def test_vercel_json_routes_everything_to_api_and_bundles_web():
    cfg = json.loads((ROOT / "vercel.json").read_text())
    assert cfg["rewrites"] == [{"source": "/(.*)", "destination": "/api/index"}]
    assert cfg["functions"]["api/index.py"]["includeFiles"] == "web/**"


def test_sqlite_fallback_uses_tmp_on_vercel(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    assert default_database_url() == "sqlite:////tmp/stocksaathi.db"
    monkeypatch.delenv("VERCEL")
    assert default_database_url() == "sqlite:///./stocksaathi.db"


def test_postgres_url_normalization():
    assert normalize_database_url("postgres://u:p@host/db") == \
        "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("postgresql+psycopg://u:p@host/db") == \
        "postgresql+psycopg://u:p@host/db"


def test_cookie_secure_accepts_1_true_yes(monkeypatch):
    from app.main import cookie_secure
    for value in ("1", "true", "yes", "TRUE"):
        monkeypatch.setenv("COOKIE_SECURE", value)
        assert cookie_secure() is True
    monkeypatch.setenv("COOKIE_SECURE", "0")
    assert cookie_secure() is False


def test_neon_url_normalization():
    from app.db import normalize_database_url
    u = normalize_database_url("postgresql://u:p@ep-x.neon.tech/db?sslmode=require&channel_binding=require")
    assert u.startswith("postgresql+psycopg://")
    assert "channel_binding" not in u and "sslmode=require" in u
    assert "sslmode=require" in normalize_database_url("postgres://u:p@ep-x.neon.tech/db")
