import os
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from .models import Base


def normalize_database_url(url):
    """Neon/Supabase URL -> SQLAlchemy + psycopg3, SSL required."""
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("postgresql+psycopg://"):
        parts = urlparse(url)
        q = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
        if "neon.tech" in (parts.hostname or "") and not any(k == "sslmode" for k, _ in q):
            q.append(("sslmode", "require"))
        url = urlunparse(parts._replace(query=urlencode(q)))
    return url


def default_database_url():
    # On Vercel the filesystem is read-only except /tmp, and /tmp is
    # EPHEMERAL: this SQLite fallback is only so the app boots for a
    # first look. Data in it resets on cold starts/redeploys.
    # Production MUST set DATABASE_URL to a free Postgres (Neon/Supabase).
    if os.environ.get("VERCEL"):
        return "sqlite:////tmp/stocksaathi.db"
    return "sqlite:///./stocksaathi.db"


DATABASE_URL = normalize_database_url(
    os.environ.get("DATABASE_URL", "").strip() or default_database_url())
if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _rec):  # concurrent writers wait instead of erroring
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()
else:
    # Serverless-friendly: no long-lived pool held by frozen functions.
    engine = create_engine(DATABASE_URL, poolclass=NullPool, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db():
    Base.metadata.create_all(engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
