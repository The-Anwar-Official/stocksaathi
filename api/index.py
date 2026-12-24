"""Vercel Python (serverless) entrypoint for StockSaathi.

Vercel imports ``app`` from this module and serves it as an ASGI app.
All routes are rewritten here by ``vercel.json``.

Configuration comes only from environment variables set in the Vercel
dashboard: ``DATABASE_URL`` (free Postgres, e.g. Neon/Supabase) and
``COOKIE_SECURE=1``. No secret is ever stored in code or in this repo.
Without DATABASE_URL the app falls back to ephemeral /tmp SQLite and
data resets — set DATABASE_URL before real use.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402,F401

# Serverless functions do not reliably run ASGI startup events, so make
# sure the tables exist on cold start. create_all is idempotent.
init_db()
