"""StockSaathi — stock, expiry, sales/delivery and payment tracking for
FMCG distributors and large shops. FastAPI + SQLAlchemy, one tenant
(business) per registration, every query scoped by business_id."""
import csv
import json
import datetime as dt
import html as html_lib
import io
import os
import re
import time
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field, field_validator
from zoneinfo import ZoneInfo
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session as DBSession

from .db import get_db, init_db
from .models import (AuditLog, AuthRateHit, Batch, Business, Buyer, DamageClaim,
                     Invoice, InvoiceItem, PasswordResetToken, Payment, Product,
                     ReminderLog, SchemeRecord, Session, StockMovement, User)
from .security import hash_password, new_token, token_hash, verify_password

app = FastAPI(title="StockSaathi", version="1.0.0")
WEB = Path(__file__).resolve().parent.parent / "web" / "index.html"
COOKIE = "stocksaathi_session"
ROLES = ("Admin", "Manager", "Staff", "Accounts")
LOCATIONS = ("godown", "shop")
PAYMENT_METHODS = ("Cash", "UPI", "Bank", "Cheque", "Other")
MAX_MONEY = Decimal("9999999999")  # Numeric(12,2) ke andar rahe
MAX_PIECES = 100_000_000
UNITS = ("piece", "box", "litre", "ml", "kg", "gram", "dozen", "packet", "bottle", "carton")
# Server-side permission matrix. Staff = entries/delivery only (no delete,
# no reports/export, no payments). Accounts = payments/invoices/reports.
# Manager = most things except team/settings. Admin = everything.
PERMISSIONS = {
    "products_write": ("Admin", "Manager"),
    "buyers_write": ("Admin", "Manager", "Staff", "Accounts"),
    "stock_write": ("Admin", "Manager", "Staff"),
    "sales_write": ("Admin", "Manager", "Staff", "Accounts"),
    "payments_write": ("Admin", "Manager", "Accounts"),
    "claims_write": ("Admin", "Manager", "Accounts"),
    "reports": ("Admin", "Manager", "Accounts"),
    "delete": ("Admin", "Manager"),
    "team": ("Admin",),
    "settings": ("Admin",),
    "audit": ("Admin", "Manager"),
    "backup": ("Admin",),
}


def today_local():
    """Business ka 'aaj' India time me. Server UTC par chalta hai, isliye
    today_local() raat 12 baje ke baad bhi kal ki date deta tha —
    invoice/dashboard ki date ek din peeche ho jaati thi."""
    return dt.datetime.now(ZoneInfo("Asia/Kolkata")).date()


def err(status, code, message):
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


@app.middleware("http")
async def guard(request: Request, call_next):
    try:
        _clen = int(request.headers.get("content-length") or 0)
    except ValueError:
        _clen = 0
    if _clen > 256_000:
        return err(413, "too_large", "Request too large")
    resp = await call_next(request)
    resp.headers.update({
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(self)",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                   "script-src 'self' 'unsafe-inline'; img-src 'self' data:",
    })
    return resp


@app.on_event("startup")
def startup():
    init_db()


class _Http(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


@app.exception_handler(_Http)
async def http_handler(_, exc: _Http):
    return err(exc.status, exc.code, exc.message)


_FIELD_LABELS = {
    "name": "Name", "email": "Email", "password": "Password",
    "confirm_password": "Confirm password", "business_name": "Business name",
    "sku": "SKU", "qty": "Quantity", "role": "Role", "phone": "Phone",
    "batch_number": "Batch number", "company": "Company", "product_id": "Product",
    "buyer_id": "Buyer", "invoice_id": "Invoice", "batch_id": "Batch",
    "amount": "Amount", "items": "Invoice items", "reason": "Reason",
    "payment_terms_days": "Payment terms (days)",
}


from starlette.exceptions import HTTPException as _StarletteHTTP


@app.exception_handler(_StarletteHTTP)
async def starlette_http_handler(_, exc):
    return err(exc.status_code, "not_found" if exc.status_code == 404 else "http_error",
               "Yeh page/cheez nahi mili" if exc.status_code == 404 else str(exc.detail))


@app.exception_handler(Exception)
async def unhandled_handler(_, exc: Exception):
    # Kabhi bare "Error 500" na dikhe: takraav (duplicate) par saaf message,
    # baaki par bhi user ko samajh aane wala message.
    from sqlalchemy.exc import IntegrityError
    if isinstance(exc, IntegrityError):
        return err(409, "conflict",
                   "Yeh pehle se save hai ya ek saath do entry takra gayi — page refresh karke dobara try karein")
    return err(500, "server_error",
               "Server par kuch gadbad ho gayi — thodi der baad dobara try karein")


@app.exception_handler(RequestValidationError)
async def validation_handler(_, exc: RequestValidationError):
    """Turn Pydantic's raw 422 detail into one clear, human message.

    Without this the frontend only saw FastAPI's default {"detail": [...]}
    shape and showed a bare "Error 422" (e.g. team member with a short
    password). Now every validation failure says exactly what to fix.
    """
    first = (exc.errors() or [{}])[0]
    loc = [str(p) for p in first.get("loc", []) if p != "body"]
    field = loc[-1] if loc else ""
    label = _FIELD_LABELS.get(field, field.replace("_", " ").strip().title() or "Field")
    etype = first.get("type", "")
    ctx = first.get("ctx") or {}
    if field == "password" and etype == "string_too_short":
        message = "Password must be at least 8 characters"
    elif field == "email":
        message = "Enter a valid email address"
    elif "required" in str(first.get("msg", "")):
        message = f"{label} is required — please fill it in"
    elif etype == "missing":
        message = f"{label} is required — please fill it in"
    elif etype == "string_too_short" and ctx.get("min_length") == 1:
        message = f"{label} is required — please fill it in"
    elif etype == "string_too_short":
        message = f"{label} is too short — at least {ctx.get('min_length', '')} characters needed".replace("  ", " ")
    elif etype == "too_short":
        message = f"{label}: add at least {ctx.get('min_length', 1)} item"
    elif etype == "string_too_long":
        message = f"{label} is too long — maximum {ctx.get('max_length', '')} characters".replace("  ", " ")
    elif etype in ("greater_than", "greater_than_equal", "less_than", "less_than_equal"):
        message = f"{label} has an invalid value — please check the number"
    elif etype in ("int_parsing", "float_parsing", "decimal_parsing", "date_parsing",
                   "datetime_parsing", "bool_parsing"):
        message = f"{label} is not valid — please check it and try again"
    else:
        message = f"{label}: {first.get('msg', 'invalid value')}"
    return err(422, "validation", message)


# ---------- schemas ----------
def _strip_required(v):
    if isinstance(v, str):
        v = v.strip()
        if not v:
            raise ValueError("required")
    return v


class RegisterIn(BaseModel):
    _req = field_validator('business_name', 'name', mode='before')(_strip_required)
    business_name: str = Field(min_length=2, max_length=160)
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=200)
    password: str = Field(min_length=8, max_length=200)
    phone: str = Field(default="", max_length=32)
    confirm_password: str | None = None


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class ProfileIn(BaseModel):
    _req = field_validator('name', mode='before')(_strip_required)
    name: str = Field(min_length=2, max_length=160)
    phone: str = Field(default="", max_length=32)
    address: str = Field(default="", max_length=400)
    city: str = Field(default="", max_length=100)
    gst: str = Field(default="", max_length=20)
    timezone: str = Field(default="Asia/Kolkata", max_length=64)
    expiry_alert_days: list[int] | None = Field(default=None, max_length=10)


class TeamMemberIn(BaseModel):
    _req = field_validator('name', mode='before')(_strip_required)
    name: str = Field(min_length=2, max_length=120)
    email: str = Field(min_length=5, max_length=200)
    password: str = Field(min_length=8, max_length=200)
    role: str = "Staff"


class TeamPatchIn(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    name: str | None = Field(default=None, max_length=120)


class ProductIn(BaseModel):
    _req = field_validator('name', 'sku', mode='before')(_strip_required)
    name: str = Field(min_length=1, max_length=200)
    sku: str = Field(min_length=1, max_length=80)
    category: str = Field(default="", max_length=100)
    company: str = Field(default="", max_length=120)
    barcode: str = Field(default="", max_length=80)
    unit: str = Field(default="piece", max_length=40)
    pieces_per_box: int = Field(default=1, ge=1, le=100000)
    purchase_price: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_MONEY)
    selling_price: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_MONEY)
    low_stock_threshold: int = Field(default=10, ge=0, le=MAX_PIECES)
    supplier: str = Field(default="", max_length=160)


class StockAddIn(BaseModel):
    _req = field_validator('batch_number', mode='before')(_strip_required)
    product_id: int
    batch_number: str = Field(min_length=1, max_length=80)
    mfg_date: dt.date | None = None
    expiry_date: dt.date | None = None
    qty: Decimal = Field(gt=0, le=MAX_PIECES)
    unit_type: str = "pieces"  # pieces|boxes
    location: str = "godown"
    purchase_price: Decimal | None = Field(default=None, ge=0, le=MAX_MONEY)
    note: str = Field(default="", max_length=1000)


class TransferIn(BaseModel):
    product_id: int
    batch_id: int | None = None
    qty: int = Field(gt=0, le=MAX_PIECES)  # pieces
    from_location: str = "godown"
    to_location: str = "shop"
    note: str = Field(default="", max_length=1000)


class AdjustmentIn(BaseModel):
    _req = field_validator('reason', mode='before')(_strip_required)
    batch_id: int
    qty: int = Field(gt=0, le=MAX_PIECES)  # pieces removed
    location: str = "godown"
    kind: str = "damaged"  # damaged|expired|other
    reason: str = Field(min_length=3, max_length=1000)  # mandatory


class SchemeIn(BaseModel):
    _req = field_validator('note', mode='before')(_strip_required)
    product_id: int
    batch_id: int | None = None
    qty: int = Field(gt=0, le=MAX_PIECES)  # free pieces
    direction: str  # in|out
    location: str = "godown"
    note: str = Field(min_length=3, max_length=1000)  # scheme note, mandatory
    expiry_date: dt.date | None = None


class ClaimIn(BaseModel):
    _req = field_validator('company', mode='before')(_strip_required)
    company: str = Field(min_length=1, max_length=160)
    product_id: int | None = None
    batch_id: int | None = None
    batch_number: str = Field(default="", max_length=80)
    qty: int = Field(default=0, ge=0, le=MAX_PIECES)
    amount: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_MONEY)
    status: str = "Pending"
    note: str = Field(default="", max_length=1000)


class ClaimPatchIn(BaseModel):
    status: str | None = None
    amount: Decimal | None = Field(default=None, ge=0, le=MAX_MONEY)
    note: str | None = Field(default=None, max_length=1000)


class BuyerIn(BaseModel):
    _req = field_validator('name', mode='before')(_strip_required)
    name: str = Field(min_length=1, max_length=160)
    shop_name: str = Field(default="", max_length=200)
    mobile: str = Field(default="", max_length=32)
    whatsapp: str = Field(default="", max_length=32)
    email: str = Field(default="", max_length=200)
    address: str = Field(default="", max_length=400)
    city: str = Field(default="", max_length=100)
    gst: str = Field(default="", max_length=20)
    payment_terms_days: int = Field(default=15, ge=0, le=365)


class InvoiceItemIn(BaseModel):
    product_id: int
    qty: Decimal = Field(gt=0, le=MAX_PIECES)
    unit_type: str = "pieces"  # pieces|boxes
    rate: Decimal | None = Field(default=None, ge=0, le=MAX_MONEY)  # per input unit; default selling price


class InvoiceIn(BaseModel):
    buyer_id: int
    invoice_date: dt.date | None = None
    due_date: dt.date | None = None
    items: list[InvoiceItemIn] = Field(min_length=1, max_length=100)
    received: Decimal = Field(default=Decimal("0"), ge=0, le=MAX_MONEY)
    payment_method: str = Field(default="Cash", max_length=40)
    note: str = Field(default="", max_length=1000)


class PaymentIn(BaseModel):
    invoice_id: int
    amount: Decimal = Field(gt=0, le=MAX_MONEY)
    payment_date: dt.date | None = None
    method: str = Field(default="Cash", max_length=40)
    note: str = Field(default="", max_length=1000)


class ReminderSentIn(BaseModel):
    kind: str = Field(default="due", max_length=20)


class PasswordResetRequestIn(BaseModel):
    email: str = Field(min_length=5, max_length=200)


class PasswordResetConfirmIn(BaseModel):
    token: str = Field(min_length=10, max_length=300)
    password: str = Field(min_length=8, max_length=200)
    confirm_password: str | None = None


class AdminPasswordResetIn(BaseModel):
    password: str = Field(min_length=8, max_length=200)


class ProductPatchIn(BaseModel):
    """PATCH matlab sirf bheje hue field badlo — baaki reset nahi honge."""
    _req = field_validator('name', 'sku', mode='before')(
        lambda v: _strip_required(v) if v is not None else v)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    sku: str | None = Field(default=None, min_length=1, max_length=80)
    category: str | None = Field(default=None, max_length=100)
    company: str | None = Field(default=None, max_length=120)
    barcode: str | None = Field(default=None, max_length=80)
    unit: str | None = Field(default=None, max_length=40)
    pieces_per_box: int | None = Field(default=None, ge=1, le=100000)
    purchase_price: Decimal | None = Field(default=None, ge=0, le=MAX_MONEY)
    selling_price: Decimal | None = Field(default=None, ge=0, le=MAX_MONEY)
    low_stock_threshold: int | None = Field(default=None, ge=0, le=MAX_PIECES)
    supplier: str | None = Field(default=None, max_length=160)


class BuyerPatchIn(BaseModel):
    _req = field_validator('name', mode='before')(
        lambda v: _strip_required(v) if v is not None else v)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    shop_name: str | None = Field(default=None, max_length=200)
    mobile: str | None = Field(default=None, max_length=32)
    whatsapp: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=200)
    address: str | None = Field(default=None, max_length=400)
    city: str | None = Field(default=None, max_length=100)
    gst: str | None = Field(default=None, max_length=20)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)


# ---------- auth helpers ----------
def current_user(request: Request, db: DBSession = Depends(get_db)):
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    sess = db.scalar(select(Session).where(Session.token_hash == token_hash(token)))
    if not sess:
        return None
    exp = sess.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=dt.timezone.utc)
    if exp < dt.datetime.now(dt.timezone.utc):
        return None
    user = db.get(User, sess.user_id)
    if user and user.is_active is False:
        return None
    if user:
        user._csrf = sess.csrf_token
    return user


def require_user(request: Request, db: DBSession = Depends(get_db)):
    user = current_user(request, db)
    if not user:
        raise _Http(401, "unauthorized", "Please log in")
    if request.method not in ("GET", "HEAD"):
        if request.headers.get("x-csrf-token") != getattr(user, "_csrf", None):
            raise _Http(403, "csrf", "Missing or wrong CSRF token")
    return user


def require_perm(user, perm):
    if (user.role or "Staff") not in PERMISSIONS[perm]:
        raise _Http(403, "forbidden",
                    f"Role {user.role} cannot do this ({perm}). Ask Admin/Manager.")


def cookie_secure():
    return os.environ.get("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")


def start_session(db, user):
    token, csrf = new_token(), new_token()
    db.add(Session(user_id=user.id, token_hash=token_hash(token), csrf_token=csrf,
                   expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=14)))
    db.commit()
    resp = JSONResponse({"ok": True, "csrf_token": csrf})
    resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", path="/",
                    secure=cookie_secure(), max_age=14 * 86400)
    return resp


def audit(db, user, action, entity="", entity_id=None, details=""):
    db.add(AuditLog(business_id=user.business_id, user_id=user.id, user_name=user.name,
                    action=action, entity=entity, entity_id=entity_id,
                    details=str(details)[:2000]))


def rate_check(db, bucket, limit, window_seconds):
    """Sirf check, hit record nahi karta."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=window_seconds)
    count = db.scalar(select(func.count()).select_from(AuthRateHit).where(
        AuthRateHit.bucket == bucket, AuthRateHit.created_at >= cutoff)) or 0
    return count >= limit


def rate_record(db, bucket):
    db.add(AuthRateHit(bucket=bucket, created_at=dt.datetime.now(dt.timezone.utc)))
    db.commit()


def rate_limited(db, bucket, limit, window_seconds):
    """Shared DB-backed limiter (works across serverless instances).
    Returns True if over limit; otherwise records this hit."""
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(seconds=window_seconds)
    db.execute(delete(AuthRateHit).where(AuthRateHit.bucket == bucket,
                                         AuthRateHit.created_at < cutoff))
    count = db.scalar(select(func.count()).select_from(AuthRateHit).where(
        AuthRateHit.bucket == bucket, AuthRateHit.created_at >= cutoff)) or 0
    if count >= limit:
        db.commit()
        return True
    db.add(AuthRateHit(bucket=bucket, created_at=now))
    db.commit()
    return False


def client_ip(request):
    return request.client.host if request and request.client else "?"


def _for_update(stmt, db):
    # SQLite has no row locks (its write lock + busy_timeout serializes
    # writers); Postgres gets real SELECT ... FOR UPDATE.
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return stmt.execution_options(populate_existing=True)


def lock_business(db, business_id):
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        # SQLite read txn lock nahi leta: pehle ek no-op UPDATE se write
        # lock lo (dusra writer busy_timeout tak rukega), phir fresh padho.
        # Warna do ek-saath invoice ek hi number bana kar takra sakte hain.
        from sqlalchemy import text
        db.execute(text("UPDATE businesses SET invoice_counter = invoice_counter "
                        "WHERE id = :id"), {"id": business_id})
    return db.scalar(_for_update(
        select(Business).where(Business.id == business_id), db))


def lock_batches(db, business_id, product_ids):
    """Lock all batch rows for the products (stable id order = no deadlock
    between concurrent invoices) and refresh quantities after waiting."""
    if not product_ids:
        return []
    return list(db.scalars(_for_update(
        select(Batch).where(Batch.business_id == business_id,
                            Batch.product_id.in_(sorted(set(product_ids))))
        .order_by(Batch.id), db)))


def money(v):
    return float(Decimal(v or 0).quantize(Decimal("0.01")))


def expiry_days(business):
    try:
        days = sorted({int(x) for x in str(business.expiry_alert_days).split(",") if x.strip()},
                      reverse=True)
    except ValueError:
        days = []
    return days or [90, 30, 7, 1]


def business_out(b):
    return {"id": b.id, "name": b.name, "phone": b.phone, "address": b.address,
            "city": b.city, "gst": b.gst, "timezone": b.timezone,
            "expiry_alert_days": expiry_days(b)}


def user_out(user):
    return {"id": user.id, "name": user.name, "email": user.email, "role": user.role,
            "business": business_out(user.business),
            "permissions": sorted(p for p, roles in PERMISSIONS.items() if user.role in roles)}


# ---------- tenant-scoped lookups ----------
def get_product(db, user, pid, include_archived=True):
    p = db.scalar(select(Product).where(Product.id == pid,
                                        Product.business_id == user.business_id))
    if not p or (p.archived and not include_archived):
        raise _Http(404, "not_found", "Product not found")
    return p


def get_batch(db, user, bid):
    b = db.scalar(select(Batch).where(Batch.id == bid, Batch.business_id == user.business_id))
    if not b:
        raise _Http(404, "not_found", "Batch not found")
    return b


def get_buyer(db, user, bid):
    b = db.scalar(select(Buyer).where(Buyer.id == bid, Buyer.business_id == user.business_id))
    if not b:
        raise _Http(404, "not_found", "Buyer not found")
    return b


def get_invoice(db, user, iid):
    inv = db.scalar(select(Invoice).where(Invoice.id == iid,
                                          Invoice.business_id == user.business_id))
    if not inv:
        raise _Http(404, "not_found", "Invoice not found")
    return inv


def product_batches(db, user, product_id):
    return list(db.scalars(select(Batch).where(
        Batch.business_id == user.business_id, Batch.product_id == product_id)))


def is_expired(batch, today=None):
    return bool(batch.expiry_date and batch.expiry_date < (today or today_local()))


def fefo_batches(db, user, product_id, today=None):
    """Non-expired batches with stock, earliest expiry first (FEFO)."""
    today = today or today_local()
    batches = [b for b in product_batches(db, user, product_id)
               if b.qty_total > 0 and not is_expired(b, today)]
    batches.sort(key=lambda b: (b.expiry_date is None, b.expiry_date or dt.date.max, b.id))
    return batches


def available_pieces(db, user, product_id, today=None):
    return sum(b.qty_total for b in fefo_batches(db, user, product_id, today))


def to_pieces(product, qty, unit_type):
    if unit_type not in ("pieces", "boxes"):
        raise _Http(422, "invalid_unit", "unit_type must be pieces or boxes")
    pieces = Decimal(qty) * (product.pieces_per_box if unit_type == "boxes" else 1)
    if pieces != int(pieces) or pieces <= 0:
        raise _Http(422, "invalid_qty", "Quantity must convert to whole pieces")
    if pieces > MAX_PIECES:
        raise _Http(422, "invalid_qty", "Quantity bahut zyada hai — sahi number likhein")
    return int(pieces)


def move(db, user, product_id, batch_id, kind, location, delta, reason="", ref=""):
    db.add(StockMovement(business_id=user.business_id, product_id=product_id,
                         batch_id=batch_id, kind=kind, location=location,
                         qty_delta=delta, reason=reason, ref=ref, created_by=user.id))


def deduct_fefo(db, user, product, pieces, kind="sale", ref="", today=None):
    """Deduct pieces FEFO (shop first, then godown, per batch).
    Returns purchase cost of the deducted stock. Caller checks availability."""
    today = today or today_local()
    remaining, cost = pieces, Decimal("0")
    for batch in fefo_batches(db, user, product.id, today):
        if remaining <= 0:
            break
        for location in ("shop", "godown"):
            if remaining <= 0:
                break
            have = getattr(batch, f"qty_{location}")
            take = min(have, remaining)
            if take:
                setattr(batch, f"qty_{location}", have - take)
                move(db, user, product.id, batch.id, kind, location, -take, ref=ref)
                cost += Decimal(take) * Decimal(batch.purchase_price or 0)
                remaining -= take
    if remaining > 0:  # should not happen after availability check
        raise _Http(422, "insufficient_stock", f"Not enough stock for {product.name}")
    return cost


# ---------- serializers ----------
def batch_out(b, today=None):
    today = today or today_local()
    days = (b.expiry_date - today).days if b.expiry_date else None
    return {"id": b.id, "product_id": b.product_id,
            "product_name": b.product.name if b.product else "",
            "sku": b.product.sku if b.product else "",
            "company": b.product.company if b.product else "",
            "batch_number": b.batch_number,
            "mfg_date": b.mfg_date.isoformat() if b.mfg_date else None,
            "expiry_date": b.expiry_date.isoformat() if b.expiry_date else None,
            "days_to_expiry": days, "expired": bool(days is not None and days < 0),
            "qty_godown": b.qty_godown, "qty_shop": b.qty_shop, "qty_total": b.qty_total,
            "purchase_price": money(b.purchase_price),
            "stock_value": money(Decimal(b.qty_total) * Decimal(b.purchase_price or 0))}


def product_out(db, user, p):
    batches = product_batches(db, user, p.id)
    godown = sum(b.qty_godown for b in batches)
    shop = sum(b.qty_shop for b in batches)
    total = godown + shop
    value = sum(Decimal(b.qty_total) * Decimal(b.purchase_price or 0) for b in batches)
    nearest = min((b.expiry_date for b in batches if b.qty_total > 0 and b.expiry_date),
                  default=None)
    return {"id": p.id, "name": p.name, "sku": p.sku, "category": p.category,
            "company": p.company, "barcode": p.barcode, "unit": p.unit,
            "pieces_per_box": p.pieces_per_box,
            "purchase_price": money(p.purchase_price), "selling_price": money(p.selling_price),
            "low_stock_threshold": p.low_stock_threshold, "supplier": p.supplier,
            "archived": p.archived, "qty_godown": godown, "qty_shop": shop,
            "qty_total": total, "stock_value": money(value),
            "low_stock": sum(b.qty_total for b in batches
                             if not is_expired(b)) <= p.low_stock_threshold,
            "nearest_expiry": nearest.isoformat() if nearest else None,
            "batches": [batch_out(b) for b in sorted(
                batches, key=lambda x: (x.expiry_date is None, x.expiry_date or dt.date.max))]}


def invoice_received(db, invoice_id):
    return Decimal(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.invoice_id == invoice_id)) or 0)


def invoice_status(total, received, due_date, today=None):
    today = today or today_local()
    if Decimal(total) - Decimal(received) <= 0:
        return "Paid"
    if due_date and due_date < today:
        return "Overdue"
    if Decimal(received) > 0:
        return "Partial"
    return "Pending"


def invoice_out(db, inv, detail=False):
    received = invoice_received(db, inv.id)
    balance = Decimal(inv.total) - received
    out = {"id": inv.id, "number": inv.number, "buyer_id": inv.buyer_id,
           "buyer_name": inv.buyer.name if inv.buyer else "",
           "shop_name": inv.buyer.shop_name if inv.buyer else "",
           "invoice_date": inv.invoice_date.isoformat(),
           "due_date": inv.due_date.isoformat(),
           "total": money(inv.total), "received": money(received),
           "balance": money(balance),
           "status": invoice_status(inv.total, received, inv.due_date),
           "is_overdue": bool(balance > 0 and inv.due_date < today_local()),
           "note": inv.note}
    if detail:
        out["items"] = [{"id": i.id, "product_id": i.product_id,
                         "product_name": i.product.name if i.product else "",
                         "sku": i.product.sku if i.product else "",
                         "qty_pieces": i.qty_pieces, "qty_input": money(i.qty_input),
                         "unit_type": i.unit_type, "rate": money(i.rate),
                         "amount": money(i.amount)} for i in inv.items]
        out["payments"] = [payment_out(p) for p in sorted(
            inv.payments, key=lambda x: (x.payment_date, x.id))]
    return out


def payment_out(p):
    return {"id": p.id, "invoice_id": p.invoice_id,
            "invoice_number": p.invoice.number if p.invoice else "",
            "buyer_id": p.buyer_id,
            "amount": money(p.amount), "payment_date": p.payment_date.isoformat(),
            "method": p.method, "note": p.note}


def buyer_totals(db, user, buyer_id):
    supplied = Decimal(db.scalar(select(func.coalesce(func.sum(Invoice.total), 0)).where(
        Invoice.business_id == user.business_id, Invoice.buyer_id == buyer_id)) or 0)
    received = Decimal(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.business_id == user.business_id, Payment.buyer_id == buyer_id)) or 0)
    return supplied, received, supplied - received


def buyer_out(db, user, b):
    supplied, received, outstanding = buyer_totals(db, user, b.id)
    return {"id": b.id, "name": b.name, "shop_name": b.shop_name, "mobile": b.mobile,
            "whatsapp": b.whatsapp, "email": b.email, "address": b.address,
            "city": b.city, "gst": b.gst, "payment_terms_days": b.payment_terms_days,
            "archived": b.archived, "total_supplied": money(supplied),
            "total_received": money(received), "outstanding": money(outstanding)}


# ---------- auth / profile / team / settings ----------
@app.get("/api/health")
def health():
    return {"ok": True, "app": "stocksaathi"}


@app.get("/zxing.min.js")
def zxing_js():
    # Free barcode library (ZXing, Apache-2.0), vendored so no CDN/paisa.
    return FileResponse(WEB.parent / "zxing.min.js",
                        media_type="application/javascript")


GLB_MODELS = ("warehouse", "analytics", "barcode", "expiry", "assistant", "cloud")
_ASSET_CACHE = {"Cache-Control": "public, max-age=31536000, immutable"}


@app.api_route("/glb3d.min.js", methods=["GET", "HEAD"])
def glb3d_js():
    # Three.js r187 + GLTFLoader + GSAP bundle, vendored locally (no CDN).
    # Lazy-loaded by the landing page only; versioned URL (?v=) busts cache.
    return FileResponse(WEB.parent / "glb3d.min.js",
                        media_type="application/javascript",
                        headers=_ASSET_CACHE)


@app.api_route("/models/{name}.glb", methods=["GET", "HEAD"])
def glb_model(name: str):
    # Original low-poly GLB models (scripts/build_glb.py), whitelist only.
    if name not in GLB_MODELS:
        return err(404, "not_found", "Model nahi mila")
    path = WEB.parent / "models" / f"{name}.glb"
    if path.exists():
        return FileResponse(path, media_type="model/gltf-binary",
                            headers=_ASSET_CACHE)
    # Live fallback: binary .glb cannot go through the GitHub connector,
    # so generate identical bytes from app/glb_models.py (source of truth).
    from .glb_models import model_bytes
    return Response(model_bytes(name), media_type="model/gltf-binary",
                    headers=_ASSET_CACHE)


@app.get("/")
def index():
    return FileResponse(WEB, media_type="text/html")


@app.post("/api/auth/register")
def register(data: RegisterIn, request: Request, db: DBSession = Depends(get_db)):
    email = data.email.strip().lower()
    if rate_limited(db, f"register:{client_ip(request)}", 60, 3600) or \
            rate_limited(db, f"register-email:{email}", 10, 3600):
        return err(429, "rate_limited", "Too many registrations, try again later")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return err(422, "invalid_email", "Enter a valid email address")
    if data.confirm_password is not None and data.confirm_password != data.password:
        return err(422, "password_mismatch", "Dono password ek jaise nahi hain — dobara check karein")
    if db.scalar(select(User).where(User.email == email)):
        return err(409, "email_taken", "This email is already registered")
    biz = Business(name=data.business_name.strip(), phone=data.phone.strip())
    db.add(biz); db.flush()
    user = User(business_id=biz.id, name=data.name.strip(), email=email,
                password_hash=hash_password(data.password), role="Admin")
    db.add(user); db.flush()
    audit(db, user, "register", "business", biz.id, biz.name)
    db.commit(); db.refresh(user)
    return start_session(db, user)


@app.post("/api/auth/login")
def login(data: LoginIn, request: Request, db: DBSession = Depends(get_db)):
    email_key = data.email.strip().lower()
    if rate_check(db, f"login:{client_ip(request)}", 60, 300) or \
            rate_check(db, f"login-email:{email_key}", 10, 300):
        return err(429, "rate_limited", "Too many login attempts, wait 5 minutes")
    user = db.scalar(select(User).where(User.email == email_key))
    if not user or user.is_active is False or not verify_password(data.password, user.password_hash):
        rate_record(db, f"login:{client_ip(request)}")
        rate_record(db, f"login-email:{email_key}")
        return err(401, "bad_credentials", "Email or password is wrong")
    return start_session(db, user)


@app.post("/api/auth/logout")
def logout(request: Request, db: DBSession = Depends(get_db), user=Depends(require_user)):
    token = request.cookies.get(COOKIE)
    sess = db.scalar(select(Session).where(Session.token_hash == token_hash(token or "")))
    if sess:
        db.delete(sess); db.commit()
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/", httponly=True, samesite="lax", secure=cookie_secure())
    return resp


@app.get("/api/me")
def me(user=Depends(require_user)):
    out = user_out(user)
    out["csrf_token"] = getattr(user, "_csrf", "")
    return out


@app.patch("/api/profile")
@app.patch("/api/settings")
def update_profile(data: ProfileIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "settings")
    try:
        ZoneInfo(data.timezone)
    except Exception:
        return err(422, "invalid_timezone", "Timezone sahi nahi hai")
    b = user.business
    b.name, b.phone, b.address = data.name.strip(), data.phone.strip(), data.address.strip()
    b.city, b.gst, b.timezone = data.city.strip(), data.gst.strip(), data.timezone
    if data.expiry_alert_days is not None:
        days = sorted({d for d in data.expiry_alert_days if 0 <= d <= 3650}, reverse=True)
        if not days:
            return err(422, "invalid_days", "Give at least one expiry alert day, e.g. 90,30,7,1")
        b.expiry_alert_days = ",".join(str(d) for d in days)
    audit(db, user, "settings_update", "business", b.id, b.name)
    db.commit()
    return user_out(user)


@app.get("/api/team")
def list_team(db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "team")
    users = db.scalars(select(User).where(User.business_id == user.business_id)
                       .order_by(User.id))
    return {"items": [{"id": u.id, "name": u.name, "email": u.email, "role": u.role,
                       "is_active": u.is_active} for u in users]}


@app.post("/api/team")
def add_team(data: TeamMemberIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "team")
    if data.role not in ROLES:
        return err(422, "invalid_role", f"Role must be one of {ROLES}")
    email = data.email.strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return err(422, "invalid_email", "Enter a valid email address")
    if db.scalar(select(User).where(User.email == email)):
        return err(409, "email_taken", "This email is already registered")
    member = User(business_id=user.business_id, name=data.name.strip(), email=email,
                  password_hash=hash_password(data.password), role=data.role)
    db.add(member); db.flush()
    audit(db, user, "team_add", "user", member.id, f"{email} as {data.role}")
    db.commit()
    return {"id": member.id, "name": member.name, "email": member.email,
            "role": member.role, "is_active": True}


@app.patch("/api/team/{member_id}")
def patch_team(member_id: int, data: TeamPatchIn, db: DBSession = Depends(get_db),
               user=Depends(require_user)):
    require_perm(user, "team")
    member = db.scalar(select(User).where(User.id == member_id,
                                          User.business_id == user.business_id))
    if not member:
        raise _Http(404, "not_found", "Team member not found")
    if data.role is not None:
        if data.role not in ROLES:
            return err(422, "invalid_role", f"Role must be one of {ROLES}")
        if member.id == user.id and data.role != "Admin":
            return err(422, "self_demote", "You cannot remove your own Admin role")
        member.role = data.role
    if data.is_active is not None:
        if member.id == user.id and not data.is_active:
            return err(422, "self_deactivate", "You cannot deactivate yourself")
        member.is_active = data.is_active
    if data.name is not None:
        if len(data.name.strip()) < 2:
            return err(422, "invalid_name", "Name must be at least 2 characters")
        member.name = data.name.strip()
    audit(db, user, "team_update", "user", member.id,
          f"role={member.role} active={member.is_active}")
    db.commit()
    return {"id": member.id, "name": member.name, "email": member.email,
            "role": member.role, "is_active": member.is_active}


@app.get("/api/audit")
def list_audit(limit: int = 100, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "audit")
    rows = db.scalars(select(AuditLog).where(AuditLog.business_id == user.business_id)
                      .order_by(AuditLog.id.desc()).limit(min(500, max(1, limit))))
    return {"items": [{"id": r.id, "user_name": r.user_name, "action": r.action,
                       "entity": r.entity, "entity_id": r.entity_id,
                       "details": r.details, "created_at": r.created_at.isoformat()}
                      for r in rows]}


# ---------- backup export & password reset ----------
def _row_out(row):
    out = {}
    for col in row.__table__.columns:
        if col.name in ("password_hash", "token_hash", "csrf_token"):
            continue
        v = getattr(row, col.name)
        out[col.name] = v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else \
            (str(v) if isinstance(v, Decimal) else v)
    return out


@app.get("/api/backup/export.json")
def backup_export(db: DBSession = Depends(get_db), user=Depends(require_user)):
    """Admin-only full JSON backup of THIS business (no passwords/tokens)."""
    require_perm(user, "backup")
    bid = user.business_id
    def rows(model):
        return [_row_out(r) for r in db.scalars(
            select(model).where(model.business_id == bid).order_by(model.id))]
    payload = {
        "app": "stocksaathi", "version": 1,
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "business": _row_out(user.business),
        "users": rows(User), "products": rows(Product), "batches": rows(Batch),
        "stock_movements": rows(StockMovement), "scheme_records": rows(SchemeRecord),
        "damage_claims": rows(DamageClaim), "buyers": rows(Buyer),
        "invoices": rows(Invoice), "invoice_items": rows(InvoiceItem),
        "payments": rows(Payment), "reminder_logs": rows(ReminderLog),
        "audit_logs": rows(AuditLog),
    }
    audit(db, user, "backup_export", "business", bid, "JSON backup downloaded")
    db.commit()
    stamp = today_local().isoformat()
    return Response(json.dumps(payload, ensure_ascii=False, indent=1),
                    media_type="application/json",
                    headers={"Content-Disposition":
                             f'attachment; filename="stocksaathi-backup-{stamp}.json"'})


def _make_reset_token(db, target):
    # Invalidate older unused tokens, issue a fresh 1-hour single-use one.
    for old in db.scalars(select(PasswordResetToken).where(
            PasswordResetToken.user_id == target.id,
            PasswordResetToken.used_at.is_(None))):
        old.used_at = dt.datetime.now(dt.timezone.utc)
    token = new_token()
    db.add(PasswordResetToken(
        user_id=target.id, token_hash=token_hash(token),
        expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)))
    return token


@app.post("/api/auth/password-reset/request")
def password_reset_request(data: PasswordResetRequestIn, request: Request,
                           db: DBSession = Depends(get_db)):
    """No email service is configured, so we never claim an email was sent.
    A token is created; delivery is via the business Admin (who can generate
    and hand over the link), or a future email provider. Response is the
    same whether or not the email exists (no account enumeration)."""
    email = data.email.strip().lower()
    if rate_limited(db, f"reset:{client_ip(request)}", 10, 3600) or \
            rate_limited(db, f"reset-email:{email}", 5, 3600):
        return err(429, "rate_limited", "Too many reset requests, try again later")
    target = db.scalar(select(User).where(User.email == email))
    if target and target.is_active is not False:
        _make_reset_token(db, target)
        db.commit()
    return {"ok": True, "message": "If this email is registered, ask your "
            "business Admin for the reset link (no email is sent by the app)."}


@app.post("/api/team/{member_id}/password-reset-link")
def admin_reset_link(member_id: int, db: DBSession = Depends(get_db),
                     user=Depends(require_user)):
    """Admin generates a one-time reset link to hand to the team member."""
    require_perm(user, "team")
    member = db.scalar(select(User).where(User.id == member_id,
                                          User.business_id == user.business_id))
    if not member:
        raise _Http(404, "not_found", "Team member not found")
    token = _make_reset_token(db, member)
    audit(db, user, "password_reset_link", "user", member.id, member.email)
    db.commit()
    return {"reset_token": token, "expires_in_minutes": 60,
            "reset_path": f"/?reset_token={token}",
            "note": "Give this link to the member yourself; the app sends no email."}


@app.post("/api/team/{member_id}/password")
def admin_set_password(member_id: int, data: AdminPasswordResetIn,
                       db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "team")
    member = db.scalar(select(User).where(User.id == member_id,
                                          User.business_id == user.business_id))
    if not member:
        raise _Http(404, "not_found", "Team member not found")
    member.password_hash = hash_password(data.password)
    db.execute(delete(Session).where(Session.user_id == member.id))
    audit(db, user, "password_reset_admin", "user", member.id, member.email)
    db.commit()
    return {"ok": True}


@app.post("/api/auth/password-reset/confirm")
def password_reset_confirm(data: PasswordResetConfirmIn, request: Request,
                           db: DBSession = Depends(get_db)):
    if rate_limited(db, f"reset-confirm:{client_ip(request)}", 20, 3600):
        return err(429, "rate_limited", "Too many attempts, try again later")
    if data.confirm_password is not None and data.confirm_password != data.password:
        return err(422, "password_mismatch", "Dono password ek jaise nahi hain")
    row = db.scalar(select(PasswordResetToken).where(
        PasswordResetToken.token_hash == token_hash(data.token)))
    now = dt.datetime.now(dt.timezone.utc)
    if not row or row.used_at is not None:
        return err(422, "invalid_token", "Reset link is invalid or already used")
    exp = row.expires_at if row.expires_at.tzinfo else \
        row.expires_at.replace(tzinfo=dt.timezone.utc)
    if exp < now:
        return err(422, "expired_token", "Reset link has expired, ask Admin for a new one")
    target = db.get(User, row.user_id)
    if not target or target.is_active is False:
        return err(422, "invalid_token", "Reset link is invalid or already used")
    target.password_hash = hash_password(data.password)
    row.used_at = now
    db.execute(delete(Session).where(Session.user_id == target.id))  # revoke old sessions
    audit(db, target, "password_reset", "user", target.id, target.email)
    db.commit()
    return {"ok": True, "message": "Password changed. Please log in again."}


# ---------- dashboard ----------
@app.get("/api/dashboard")
def dashboard(db: DBSession = Depends(get_db), user=Depends(require_user)):
    today = today_local()
    all_products = list(db.scalars(select(Product).where(
        Product.business_id == user.business_id)))
    products = [p for p in all_products if not p.archived]
    _active_ids = {p.id for p in products}
    batches = [b for b in db.scalars(select(Batch).where(
        Batch.business_id == user.business_id)) if b.product_id in _active_ids]
    total_units = sum(b.qty_total for b in batches)
    stock_value = sum(Decimal(b.qty_total) * Decimal(b.purchase_price or 0) for b in batches)
    expiry_soon = [b for b in batches if b.qty_total > 0 and b.expiry_date
                   and today <= b.expiry_date <= today + dt.timedelta(days=30)]
    expired = [b for b in batches if b.qty_total > 0 and is_expired(b, today)]
    invoices = list(db.scalars(select(Invoice).where(
        Invoice.business_id == user.business_id)))
    pending_total, pending_count, due_soon, overdue = Decimal("0"), 0, [], []
    for inv in invoices:
        balance = Decimal(inv.total) - invoice_received(db, inv.id)
        if balance > 0:
            pending_total += balance; pending_count += 1
            if inv.due_date < today:
                overdue.append((inv, balance))
            elif inv.due_date <= today + dt.timedelta(days=7):
                due_soon.append((inv, balance))
    today_collection = Decimal(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.business_id == user.business_id, Payment.payment_date == today)) or 0)
    qty_by_product = defaultdict(int)
    for b in batches:
        if not is_expired(b, today):  # expired stock bik nahi sakta, low-stock me na gine
            qty_by_product[b.product_id] += b.qty_total
    low_stock = [p for p in products if qty_by_product[p.id] <= p.low_stock_threshold]
    recent = list(db.scalars(select(StockMovement).where(
        StockMovement.business_id == user.business_id)
        .order_by(StockMovement.id.desc()).limit(15)))
    names = {p.id: p.name for p in all_products}  # archived ka naam bhi history me dikhe
    # ---- chart data (real DB) ----
    today_sales = sum((Decimal(i.total) for i in invoices if i.invoice_date == today), Decimal("0"))
    payments = list(db.scalars(select(Payment).where(Payment.business_id == user.business_id)))
    sales_7d = []
    for back in range(6, -1, -1):
        day = today - dt.timedelta(days=back)
        sales_7d.append({
            "date": day.isoformat(), "label": day.strftime("%a %d"),
            "sales": money(sum((Decimal(i.total) for i in invoices if i.invoice_date == day), Decimal("0"))),
            "collection": money(sum((Decimal(p.amount) for p in payments if p.payment_date == day), Decimal("0"))),
        })
    prod_by_id = {p.id: p for p in all_products}
    company_map = defaultdict(lambda: {"units": 0, "value": Decimal("0")})
    godown_units = sum(b.qty_godown or 0 for b in batches)
    shop_units = sum(b.qty_shop or 0 for b in batches)
    for b in batches:
        comp = (prod_by_id.get(b.product_id).company if prod_by_id.get(b.product_id) else "") or "Other"
        company_map[comp]["units"] += b.qty_total
        company_map[comp]["value"] += Decimal(b.qty_total) * Decimal(b.purchase_price or 0)
    company_stock = sorted(
        [{"company": k, "units": v["units"], "value": money(v["value"])} for k, v in company_map.items() if v["units"] > 0],
        key=lambda x: -float(x["value"]))[:6]
    items = list(db.scalars(select(InvoiceItem).where(InvoiceItem.business_id == user.business_id)))
    prod_sales = defaultdict(lambda: {"qty": 0, "sales": Decimal("0")})
    for it in items:
        prod_sales[it.product_id]["qty"] += it.qty_pieces
        prod_sales[it.product_id]["sales"] += Decimal(it.amount)
    top_products = sorted(
        [{"name": names.get(pid, ""), "qty_pieces": v["qty"], "sales": money(v["sales"])}
         for pid, v in prod_sales.items()],
        key=lambda x: -float(x["sales"]))[:5]
    buyers = {b.id: b for b in db.scalars(select(Buyer).where(Buyer.business_id == user.business_id))}
    buyer_out = defaultdict(Decimal)
    for inv in invoices:
        bal = Decimal(inv.total) - invoice_received(db, inv.id)
        if bal > 0:
            buyer_out[inv.buyer_id] += bal
    top_buyers = sorted(
        [{"name": buyers[bid].name if bid in buyers else "",
          "shop_name": buyers[bid].shop_name if bid in buyers else "",
          "outstanding": money(v)} for bid, v in buyer_out.items()],
        key=lambda x: -float(x["outstanding"]))[:5]
    expiry_alerts = sorted(expiry_soon + expired, key=lambda b: b.expiry_date or today)[:8]
    return {
        "today_sales": money(today_sales),
        "sales_7d": sales_7d,
        "company_stock": company_stock,
        "godown_units": godown_units, "shop_units": shop_units,
        "top_products": top_products, "top_buyers": top_buyers,
        "expiry_alerts": [{"product_name": names.get(b.product_id, ""),
                           "batch_number": b.batch_number,
                           "expiry_date": b.expiry_date.isoformat() if b.expiry_date else "",
                           "days_to_expiry": (b.expiry_date - today).days if b.expiry_date else None,
                           "qty_total": b.qty_total} for b in expiry_alerts],
        "overdue_invoices": [{"number": inv.number,
                              "buyer_name": buyers[inv.buyer_id].name if inv.buyer_id in buyers else "",
                              "due_date": inv.due_date.isoformat(), "balance": money(bal)}
                             for inv, bal in sorted(overdue, key=lambda x: x[0].due_date)[:8]],
        "total_products": len(products), "total_stock_units": total_units,
        "stock_value": money(stock_value),
        "expiry_soon_count": len(expiry_soon),
        "expiry_soon_units": sum(b.qty_total for b in expiry_soon),
        "expired_count": len(expired), "expired_units": sum(b.qty_total for b in expired),
        "pending_payments_total": money(pending_total),
        "pending_payments_count": pending_count,
        "today_collection": money(today_collection),
        "due_soon_count": len(due_soon),
        "due_soon_total": money(sum(b for _, b in due_soon)),
        "overdue_count": len(overdue),
        "overdue_total": money(sum(b for _, b in overdue)),
        "low_stock_count": len(low_stock),
        "low_stock": [{"id": p.id, "name": p.name, "sku": p.sku,
                       "qty_total": qty_by_product[p.id],
                       "low_stock_threshold": p.low_stock_threshold} for p in low_stock],
        "recent_transactions": [movement_out(db, user, m, names) for m in recent],
    }


def movement_out(db, user, m, names=None):
    name = (names or {}).get(m.product_id)
    if name is None:
        p = db.get(Product, m.product_id)
        name = p.name if p else ""
    batch = db.get(Batch, m.batch_id) if m.batch_id else None
    return {"id": m.id, "product_id": m.product_id, "product_name": name,
            "batch_id": m.batch_id, "batch_number": batch.batch_number if batch else "",
            "kind": m.kind, "location": m.location, "qty_delta": m.qty_delta,
            "reason": m.reason, "ref": m.ref,
            "created_at": m.created_at.isoformat()}


# ---------- products & batches ----------
def validate_sku_free(db, user, sku, exclude_id=None):
    q = select(Product).where(Product.business_id == user.business_id,
                              func.lower(Product.sku) == sku.strip().lower())
    if exclude_id:
        q = q.where(Product.id != exclude_id)
    if db.scalar(q):
        raise _Http(409, "sku_taken", "SKU already used in this business")


@app.get("/api/products")
def list_products(q: str = "", category: str = "", company: str = "",
                  archived: bool = False, low_stock: bool = False,
                  db: DBSession = Depends(get_db), user=Depends(require_user)):
    query = select(Product).where(Product.business_id == user.business_id,
                                  Product.archived.is_(archived))
    if q:
        like = "%" + q[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(or_(Product.name.ilike(like, escape="\\"), Product.sku.ilike(like, escape="\\"),
                                Product.barcode.ilike(like, escape="\\"),
                                Product.company.ilike(like, escape="\\")))
    if category:
        query = query.where(Product.category == category)
    if company:
        query = query.where(Product.company == company)
    items = [product_out(db, user, p) for p in db.scalars(query.order_by(Product.name))]
    if low_stock:
        items = [i for i in items if i["low_stock"]]
    return {"total": len(items), "items": items}


def validate_barcode_free(db, user, barcode, exclude_id=None):
    barcode = (barcode or "").strip()
    if not barcode:
        return
    q = select(Product).where(Product.business_id == user.business_id,
                              Product.barcode == barcode)
    if exclude_id:
        q = q.where(Product.id != exclude_id)
    if db.scalar(q):
        raise _Http(409, "barcode_taken",
                    "Yeh barcode pehle se kisi product par hai — dobara add mat karein")


@app.post("/api/products")
def create_product(data: ProductIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "products_write")
    if data.unit.strip().lower() not in UNITS:
        return err(422, "invalid_unit", f"Unit must be one of {', '.join(UNITS)}")
    data.unit = data.unit.strip().lower()
    validate_sku_free(db, user, data.sku)
    validate_barcode_free(db, user, data.barcode)
    p = Product(business_id=user.business_id, **{**data.model_dump(),
                "name": data.name.strip(), "sku": data.sku.strip()})
    db.add(p); db.flush()
    audit(db, user, "product_create", "product", p.id, f"{p.sku} {p.name}")
    db.commit()
    return product_out(db, user, p)


@app.get("/api/products/{product_id}")
def get_product_detail(product_id: int, db: DBSession = Depends(get_db),
                       user=Depends(require_user)):
    return product_out(db, user, get_product(db, user, product_id))


@app.patch("/api/products/{product_id}")
def update_product(product_id: int, data: ProductPatchIn, db: DBSession = Depends(get_db),
                   user=Depends(require_user)):
    require_perm(user, "products_write")
    p = get_product(db, user, product_id)
    changes = data.model_dump(exclude_unset=True)
    if "unit" in changes:
        if (changes["unit"] or "").strip().lower() not in UNITS:
            return err(422, "invalid_unit", f"Unit must be one of {', '.join(UNITS)}")
        changes["unit"] = changes["unit"].strip().lower()
    if "sku" in changes:
        validate_sku_free(db, user, changes["sku"], exclude_id=p.id)
    if "barcode" in changes:
        validate_barcode_free(db, user, changes["barcode"], exclude_id=p.id)
    for key, value in changes.items():
        setattr(p, key, value.strip() if isinstance(value, str) else value)
    audit(db, user, "product_update", "product", p.id, f"{p.sku} {p.name}")
    db.commit()
    return product_out(db, user, p)


@app.post("/api/products/{product_id}/archive")
def archive_product(product_id: int, db: DBSession = Depends(get_db),
                    user=Depends(require_user)):
    require_perm(user, "delete")
    p = get_product(db, user, product_id)
    p.archived = True
    audit(db, user, "product_archive", "product", p.id, p.sku)
    db.commit()
    return product_out(db, user, p)


@app.post("/api/products/{product_id}/unarchive")
def unarchive_product(product_id: int, db: DBSession = Depends(get_db),
                      user=Depends(require_user)):
    require_perm(user, "delete")
    p = get_product(db, user, product_id)
    p.archived = False
    audit(db, user, "product_unarchive", "product", p.id, p.sku)
    db.commit()
    return product_out(db, user, p)


@app.delete("/api/products/{product_id}")
def delete_product(product_id: int, db: DBSession = Depends(get_db),
                   user=Depends(require_user)):
    # Delete = archive, so stock/sales history stays intact.
    return archive_product(product_id, db, user)


@app.get("/api/batches")
def list_batches(expiring_days: int | None = None, expired_only: bool = False,
                 db: DBSession = Depends(get_db), user=Depends(require_user)):
    today = today_local()
    batches = list(db.scalars(select(Batch).where(Batch.business_id == user.business_id)))
    batches = [b for b in batches if b.qty_total > 0]
    if expired_only:
        batches = [b for b in batches if is_expired(b, today)]
    if expiring_days is not None:
        days = max(0, min(3650, expiring_days))
        batches = [b for b in batches if b.expiry_date
                   and today <= b.expiry_date <= today + dt.timedelta(days=days)]
    batches.sort(key=lambda b: (b.expiry_date is None, b.expiry_date or dt.date.max, b.id))
    return {"total": len(batches), "items": [batch_out(b, today) for b in batches]}


# ---------- stock operations ----------
@app.post("/api/stock/add")
@app.post("/api/batches")
def add_stock(data: StockAddIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "stock_write")
    if data.location not in LOCATIONS:
        return err(422, "invalid_location", "Location must be godown or shop")
    if data.mfg_date and data.expiry_date and data.mfg_date > data.expiry_date:
        return err(422, "invalid_dates", "Mfg date expiry date se pehle honi chahiye")
    if data.mfg_date and data.mfg_date > today_local():
        return err(422, "invalid_dates", "Mfg date aaj se aage ki nahi ho sakti")
    product = get_product(db, user, data.product_id, include_archived=False)
    pieces = to_pieces(product, data.qty, data.unit_type)
    _bq = select(Batch).where(
        Batch.business_id == user.business_id, Batch.product_id == product.id,
        Batch.batch_number == data.batch_number.strip())
    _bq = _bq.where(Batch.expiry_date.is_(None) if data.expiry_date is None
                    else Batch.expiry_date == data.expiry_date)
    batch = db.scalar(_bq)
    if batch is None:
        batch = Batch(business_id=user.business_id, product_id=product.id,
                      batch_number=data.batch_number.strip(), mfg_date=data.mfg_date,
                      expiry_date=data.expiry_date,
                      purchase_price=data.purchase_price if data.purchase_price is not None
                      else product.purchase_price)
        db.add(batch); db.flush()
    else:
        if data.mfg_date:
            batch.mfg_date = data.mfg_date
        if data.purchase_price is not None:
            batch.purchase_price = data.purchase_price
    setattr(batch, f"qty_{data.location}", getattr(batch, f"qty_{data.location}") + pieces)
    move(db, user, product.id, batch.id, "purchase", data.location, pieces,
         reason=data.note)
    audit(db, user, "stock_add", "batch", batch.id,
          f"{product.sku} batch {batch.batch_number} +{pieces} at {data.location}")
    db.commit()
    return {"batch": batch_out(batch), "product": product_out(db, user, product)}


@app.post("/api/stock/transfer")
def transfer_stock(data: TransferIn, db: DBSession = Depends(get_db),
                   user=Depends(require_user)):
    require_perm(user, "stock_write")
    if data.from_location not in LOCATIONS or data.to_location not in LOCATIONS:
        return err(422, "invalid_location", "Location must be godown or shop")
    if data.from_location == data.to_location:
        return err(422, "same_location", "From and to location must differ")
    product = get_product(db, user, data.product_id, include_archived=False)
    lock_batches(db, user.business_id, [product.id])
    if data.batch_id:
        batches = [get_batch(db, user, data.batch_id)]
        if batches[0].product_id != product.id:
            return err(422, "batch_product_mismatch", "Batch belongs to another product")
        if data.to_location == "shop" and is_expired(batches[0]):
            return err(422, "expired_stock",
                       "Expired batch dukaan par nahi bhejna — adjustment/claim karein")
    else:
        batches = [b for b in product_batches(db, user, product.id)
                   if getattr(b, f"qty_{data.from_location}") > 0
                   and not (data.to_location == "shop" and is_expired(b))]
        batches.sort(key=lambda b: (b.expiry_date is None, b.expiry_date or dt.date.max, b.id))
    available = sum(getattr(b, f"qty_{data.from_location}") for b in batches)
    if available < data.qty:
        return err(422, "insufficient_stock",
                   f"Only {available} pieces at {data.from_location} for {product.name}")
    remaining = data.qty
    for batch in batches:
        if remaining <= 0:
            break
        take = min(getattr(batch, f"qty_{data.from_location}"), remaining)
        if take:
            setattr(batch, f"qty_{data.from_location}",
                    getattr(batch, f"qty_{data.from_location}") - take)
            setattr(batch, f"qty_{data.to_location}",
                    getattr(batch, f"qty_{data.to_location}") + take)
            move(db, user, product.id, batch.id, "transfer_out", data.from_location,
                 -take, reason=data.note)
            move(db, user, product.id, batch.id, "transfer_in", data.to_location,
                 take, reason=data.note)
            remaining -= take
    audit(db, user, "stock_transfer", "product", product.id,
          f"{data.qty} {data.from_location}->{data.to_location}")
    db.commit()
    return {"ok": True, "product": product_out(db, user, product)}


@app.post("/api/stock/adjust")
def adjust_stock(data: AdjustmentIn, db: DBSession = Depends(get_db),
                 user=Depends(require_user)):
    require_perm(user, "stock_write")
    if data.location not in LOCATIONS:
        return err(422, "invalid_location", "Location must be godown or shop")
    if data.kind not in ("damaged", "expired", "other"):
        return err(422, "invalid_kind", "Kind must be damaged, expired or other")
    if not data.reason.strip():
        return err(422, "reason_required", "Reason is mandatory for adjustment")
    _b0 = get_batch(db, user, data.batch_id)
    lock_batches(db, user.business_id, [_b0.product_id])
    batch = get_batch(db, user, data.batch_id)
    have = getattr(batch, f"qty_{data.location}")
    if have < data.qty:
        return err(422, "insufficient_stock",
                   f"Only {have} pieces at {data.location} in this batch")
    setattr(batch, f"qty_{data.location}", have - data.qty)
    move(db, user, batch.product_id, batch.id, "adjustment", data.location, -data.qty,
         reason=f"{data.kind}: {data.reason.strip()}")
    audit(db, user, "stock_adjust", "batch", batch.id,
          f"-{data.qty} {data.kind}: {data.reason.strip()}")
    db.commit()
    return {"ok": True, "batch": batch_out(batch)}


@app.post("/api/stock/scheme")
def scheme_stock(data: SchemeIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "stock_write")
    if data.direction not in ("in", "out"):
        return err(422, "invalid_direction", "Direction must be in or out")
    if data.location not in LOCATIONS:
        return err(422, "invalid_location", "Location must be godown or shop")
    product = get_product(db, user, data.product_id, include_archived=False)
    batch = None
    if data.direction == "in":
        if data.expiry_date and data.expiry_date < today_local():
            return err(422, "expired_stock", "Expired free goods stock me mat jodein")
        if data.batch_id:
            batch = get_batch(db, user, data.batch_id)
            if batch.product_id != product.id:
                return err(422, "batch_product_mismatch",
                           "Batch kisi aur product ka hai")
        else:
            batch = Batch(business_id=user.business_id, product_id=product.id,
                          batch_number=f"SCHEME-{today_local():%Y%m%d}",
                          expiry_date=data.expiry_date, purchase_price=Decimal("0"))
            db.add(batch); db.flush()
        setattr(batch, f"qty_{data.location}",
                getattr(batch, f"qty_{data.location}") + data.qty)
        move(db, user, product.id, batch.id, "scheme_in", data.location, data.qty,
             reason=data.note)
    else:
        lock_batches(db, user.business_id, [product.id])
        if available_pieces(db, user, product.id) < data.qty:
            return err(422, "insufficient_stock",
                       f"Not enough non-expired stock for {product.name}")
        deduct_fefo(db, user, product, data.qty, kind="scheme_out")
        # scheme_out ledger rows get the scheme note
        for m in db.scalars(select(StockMovement).where(
                StockMovement.business_id == user.business_id,
                StockMovement.kind == "scheme_out", StockMovement.reason == "")):
            m.reason = data.note
    record = SchemeRecord(business_id=user.business_id, product_id=product.id,
                          batch_id=batch.id if batch else data.batch_id,
                          direction=data.direction, qty=data.qty,
                          location=data.location, note=data.note.strip(),
                          created_by=user.id)
    db.add(record); db.flush()
    audit(db, user, "scheme_" + data.direction, "product", product.id,
          f"{data.qty} free pieces: {data.note.strip()}")
    db.commit()
    return {"id": record.id, "product": product_out(db, user, product)}


@app.get("/api/stock/schemes")
def list_schemes(db: DBSession = Depends(get_db), user=Depends(require_user)):
    rows = db.scalars(select(SchemeRecord).where(
        SchemeRecord.business_id == user.business_id).order_by(SchemeRecord.id.desc()))
    out = []
    for r in rows:
        p = db.get(Product, r.product_id)
        out.append({"id": r.id, "product_id": r.product_id,
                    "product_name": p.name if p else "", "direction": r.direction,
                    "qty": r.qty, "location": r.location, "note": r.note,
                    "created_at": r.created_at.isoformat()})
    return {"items": out}


@app.get("/api/stock/history")
@app.get("/api/stock/movements")
def stock_history(product_id: int | None = None, kind: str = "", limit: int = 200,
                  db: DBSession = Depends(get_db), user=Depends(require_user)):
    query = select(StockMovement).where(StockMovement.business_id == user.business_id)
    if product_id:
        query = query.where(StockMovement.product_id == product_id)
    if kind:
        query = query.where(StockMovement.kind == kind)
    rows = list(db.scalars(query.order_by(StockMovement.id.desc())
                           .limit(min(1000, max(1, limit)))))
    return {"total": len(rows), "items": [movement_out(db, user, m) for m in rows]}


@app.get("/api/stock/low")
def low_stock_list(db: DBSession = Depends(get_db), user=Depends(require_user)):
    items = [product_out(db, user, p) for p in db.scalars(select(Product).where(
        Product.business_id == user.business_id, Product.archived.is_(False)))]
    low = [i for i in items if i["low_stock"]]
    return {"total": len(low), "items": low}


# ---------- damage claims ----------
def claim_out(db, c):
    p = db.get(Product, c.product_id) if c.product_id else None
    return {"id": c.id, "company": c.company, "product_id": c.product_id,
            "product_name": p.name if p else "", "batch_id": c.batch_id,
            "batch_number": c.batch_number, "qty": c.qty, "amount": money(c.amount),
            "status": c.status, "note": c.note, "created_at": c.created_at.isoformat()}


@app.get("/api/claims")
def list_claims(db: DBSession = Depends(get_db), user=Depends(require_user)):
    rows = db.scalars(select(DamageClaim).where(
        DamageClaim.business_id == user.business_id).order_by(DamageClaim.id.desc()))
    return {"items": [claim_out(db, c) for c in rows]}


@app.post("/api/claims")
def create_claim(data: ClaimIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "claims_write")
    if data.status not in ("Pending", "Approved", "Rejected", "Paid"):
        return err(422, "invalid_status", "Status must be Pending/Approved/Rejected/Paid")
    batch_number = data.batch_number
    if data.product_id:
        get_product(db, user, data.product_id)
    if data.qty == 0 and data.amount == 0:
        return err(422, "empty_claim", "Claim me qty ya amount kuch to likhein")
    if data.batch_id:
        batch = get_batch(db, user, data.batch_id)
        if data.product_id and batch.product_id != data.product_id:
            return err(422, "batch_product_mismatch", "Batch kisi aur product ka hai")
        batch_number = batch_number or batch.batch_number
    claim = DamageClaim(business_id=user.business_id, created_by=user.id,
                        **{**data.model_dump(), "batch_number": batch_number})
    db.add(claim); db.flush()
    audit(db, user, "claim_create", "damage_claim", claim.id,
          f"{data.company} qty {data.qty} amount {data.amount}")
    db.commit()
    return claim_out(db, claim)


@app.patch("/api/claims/{claim_id}")
def patch_claim(claim_id: int, data: ClaimPatchIn, db: DBSession = Depends(get_db),
                user=Depends(require_user)):
    require_perm(user, "claims_write")
    claim = db.scalar(select(DamageClaim).where(
        DamageClaim.id == claim_id, DamageClaim.business_id == user.business_id))
    if not claim:
        raise _Http(404, "not_found", "Claim not found")
    if data.status is not None:
        if data.status not in ("Pending", "Approved", "Rejected", "Paid"):
            return err(422, "invalid_status", "Status must be Pending/Approved/Rejected/Paid")
        claim.status = data.status
    if data.amount is not None:
        claim.amount = data.amount
    if data.note is not None:
        claim.note = data.note
    audit(db, user, "claim_update", "damage_claim", claim.id, claim.status)
    db.commit()
    return claim_out(db, claim)


# ---------- expiry alerts ----------
@app.get("/api/expiry/alerts")
def expiry_alerts(db: DBSession = Depends(get_db), user=Depends(require_user)):
    today = today_local()
    thresholds = expiry_days(user.business)  # e.g. [90, 30, 7, 1]
    batches = [b for b in db.scalars(select(Batch).where(
        Batch.business_id == user.business_id)) if b.qty_total > 0 and b.expiry_date]
    expired = [batch_out(b, today) for b in batches if is_expired(b, today)]
    groups = []
    ascending = sorted(thresholds)
    for idx, days in enumerate(ascending):
        low = 0 if idx == 0 else ascending[idx - 1] + 1
        items = [batch_out(b, today) for b in batches
                 if low <= (b.expiry_date - today).days <= days]
        items.sort(key=lambda x: x["days_to_expiry"])
        groups.append({"days": days, "label": f"Expiring in {days} days or less"
                       if idx == 0 else f"Expiring in {low}-{days} days",
                       "count": len(items), "items": items})
    return {"thresholds": thresholds, "expired": expired,
            "expired_count": len(expired), "groups": groups}


@app.get("/api/expiry")
def expiry_list(days: int = 90, db: DBSession = Depends(get_db), user=Depends(require_user)):
    today = today_local()
    days = max(0, min(3650, days))
    batches = [b for b in db.scalars(select(Batch).where(
        Batch.business_id == user.business_id))
        if b.qty_total > 0 and b.expiry_date
        and today <= b.expiry_date <= today + dt.timedelta(days=days)]
    batches.sort(key=lambda b: b.expiry_date)
    return {"days": days, "total": len(batches),
            "items": [batch_out(b, today) for b in batches]}


# ---------- buyers ----------
@app.get("/api/buyers")
def list_buyers(q: str = "", archived: bool = False,
                db: DBSession = Depends(get_db), user=Depends(require_user)):
    query = select(Buyer).where(Buyer.business_id == user.business_id,
                                Buyer.archived.is_(archived))
    if q:
        like = "%" + q[:100].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(or_(Buyer.name.ilike(like, escape="\\"),
                                Buyer.shop_name.ilike(like, escape="\\"),
                                Buyer.mobile.ilike(like, escape="\\"),
                                Buyer.city.ilike(like, escape="\\")))
    items = [buyer_out(db, user, b) for b in db.scalars(query.order_by(Buyer.name))]
    return {"total": len(items), "items": items}


def validate_buyer_fields(data):
    email = (getattr(data, "email", "") or "").strip()
    if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        return err(422, "invalid_email", "Buyer ka email sahi likhein ya khali chhodein")
    for field in ("mobile", "whatsapp"):
        v = (getattr(data, field, "") or "").strip()
        if v and not (7 <= len(re.sub(r"\D", "", v)) <= 15):
            return err(422, "invalid_phone",
                       f"{field.title()} number sahi likhein (7-15 digit) ya khali chhodein")
    return None


@app.post("/api/buyers")
def create_buyer(data: BuyerIn, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "buyers_write")
    bad = validate_buyer_fields(data)
    if bad:
        return bad
    b = Buyer(business_id=user.business_id,
              **{k: (v.strip() if isinstance(v, str) else v)
                 for k, v in data.model_dump().items()})
    db.add(b); db.flush()
    audit(db, user, "buyer_create", "buyer", b.id, b.name)
    db.commit()
    return buyer_out(db, user, b)


@app.get("/api/buyers/{buyer_id}")
def get_buyer_detail(buyer_id: int, db: DBSession = Depends(get_db),
                     user=Depends(require_user)):
    return buyer_out(db, user, get_buyer(db, user, buyer_id))


@app.patch("/api/buyers/{buyer_id}")
def update_buyer(buyer_id: int, data: BuyerPatchIn, db: DBSession = Depends(get_db),
                 user=Depends(require_user)):
    require_perm(user, "buyers_write")
    bad = validate_buyer_fields(data)
    if bad:
        return bad
    b = get_buyer(db, user, buyer_id)
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(b, key, value.strip() if isinstance(value, str) else value)
    audit(db, user, "buyer_update", "buyer", b.id, b.name)
    db.commit()
    return buyer_out(db, user, b)


@app.post("/api/buyers/{buyer_id}/archive")
def archive_buyer(buyer_id: int, db: DBSession = Depends(get_db),
                  user=Depends(require_user)):
    require_perm(user, "delete")
    b = get_buyer(db, user, buyer_id)
    b.archived = True
    audit(db, user, "buyer_archive", "buyer", b.id, b.name)
    db.commit()
    return buyer_out(db, user, b)


@app.post("/api/buyers/{buyer_id}/unarchive")
def unarchive_buyer(buyer_id: int, db: DBSession = Depends(get_db),
                    user=Depends(require_user)):
    require_perm(user, "delete")
    b = get_buyer(db, user, buyer_id)
    b.archived = False
    audit(db, user, "buyer_unarchive", "buyer", b.id, b.name)
    db.commit()
    return buyer_out(db, user, b)


@app.delete("/api/buyers/{buyer_id}")
def delete_buyer(buyer_id: int, db: DBSession = Depends(get_db),
                 user=Depends(require_user)):
    return archive_buyer(buyer_id, db, user)


@app.get("/api/buyers/{buyer_id}/history")
@app.get("/api/buyers/{buyer_id}/transactions")
def buyer_history(buyer_id: int, db: DBSession = Depends(get_db),
                  user=Depends(require_user)):
    buyer = get_buyer(db, user, buyer_id)
    invoices = list(db.scalars(select(Invoice).where(
        Invoice.business_id == user.business_id, Invoice.buyer_id == buyer.id)
        .order_by(Invoice.invoice_date.desc(), Invoice.id.desc())))
    payments = list(db.scalars(select(Payment).where(
        Payment.business_id == user.business_id, Payment.buyer_id == buyer.id)
        .order_by(Payment.payment_date.desc(), Payment.id.desc())))
    transactions = (
        [{"type": "invoice", "date": i.invoice_date.isoformat(), "ref": i.number,
          "amount": money(i.total)} for i in invoices] +
        [{"type": "payment", "date": p.payment_date.isoformat(),
          "ref": p.invoice.number if p.invoice else "", "amount": money(p.amount),
          "method": p.method} for p in payments])
    transactions.sort(key=lambda t: t["date"], reverse=True)
    return {"buyer": buyer_out(db, user, buyer),
            "invoices": [invoice_out(db, i, detail=True) for i in invoices],
            "payments": [payment_out(p) for p in payments],
            "transactions": transactions}


# ---------- sales / delivery invoices ----------
@app.post("/api/invoices")
@app.post("/api/sales")
def create_invoice(data: InvoiceIn, db: DBSession = Depends(get_db),
                   user=Depends(require_user)):
    require_perm(user, "sales_write")
    buyer = get_buyer(db, user, data.buyer_id)
    if buyer.archived:
        return err(422, "buyer_archived", "Buyer is archived")
    if data.payment_method not in PAYMENT_METHODS:
        return err(422, "invalid_method",
                   f"Payment method {', '.join(PAYMENT_METHODS)} me se chunein")
    invoice_date = data.invoice_date or today_local()
    due_date = data.due_date or (invoice_date + dt.timedelta(days=buyer.payment_terms_days))
    if due_date < invoice_date:
        return err(422, "invalid_dates", "Due date invoice date se pehle nahi ho sakti")
    # Resolve lines and aggregate demand per product before touching stock.
    lines, demand = [], defaultdict(int)
    for item in data.items:
        product = get_product(db, user, item.product_id, include_archived=False)
        pieces = to_pieces(product, item.qty, item.unit_type)
        rate = item.rate if item.rate is not None else (
            Decimal(product.selling_price or 0) *
            (product.pieces_per_box if item.unit_type == "boxes" else 1))
        lines.append((product, item, pieces, Decimal(rate),
                      (Decimal(item.qty) * Decimal(rate)).quantize(Decimal("0.01"))))
        demand[product.id] += pieces
    # Atomic sale: lock business (invoice counter) + batch rows first, then
    # re-check availability on the locked/refreshed rows. Concurrent invoices
    # serialize here; invoice + stock deduction commit in ONE transaction,
    # and any error below rolls the whole thing back (no partial sale).
    lock_business(db, user.business_id)
    lock_batches(db, user.business_id, list(demand))
    for product_id, pieces in demand.items():
        product = get_product(db, user, product_id)
        available = available_pieces(db, user, product_id)
        if available < pieces:
            total_with_expired = sum(b.qty_total for b in product_batches(db, user, product_id))
            if total_with_expired >= pieces and available < total_with_expired:
                return err(422, "expired_stock",
                           f"{product.name}: only {available} non-expired pieces; "
                           f"expired stock cannot be sold (need {pieces})")
            return err(422, "insufficient_stock",
                       f"{product.name}: only {available} pieces available, need {pieces}")
    total = sum(line[4] for line in lines)
    if total <= 0:
        return err(422, "zero_total",
                   "Invoice total 0 hai — rate/selling price check karein (free goods scheme me jodein)")
    if data.received > total:
        return err(422, "overpayment", "Received amount is more than invoice total")
    business = lock_business(db, user.business_id) or user.business
    business.invoice_counter = (business.invoice_counter or 1000) + 1
    number = f"INV-{business.invoice_counter}"
    invoice = Invoice(business_id=user.business_id, buyer_id=buyer.id, number=number,
                      invoice_date=invoice_date, due_date=due_date, total=total,
                      note=data.note, created_by=user.id)
    db.add(invoice); db.flush()
    for product, item, pieces, rate, amount in lines:
        cost = deduct_fefo(db, user, product, pieces, kind="sale", ref=number)
        db.add(InvoiceItem(business_id=user.business_id, invoice_id=invoice.id,
                           product_id=product.id, qty_pieces=pieces,
                           qty_input=Decimal(item.qty), unit_type=item.unit_type,
                           rate=rate, amount=amount, cost_total=cost))
    if data.received > 0:
        db.add(Payment(business_id=user.business_id, invoice_id=invoice.id,
                       buyer_id=buyer.id, amount=data.received,
                       payment_date=invoice_date, method=data.payment_method,
                       note="Received at delivery", created_by=user.id))
    audit(db, user, "invoice_create", "invoice", invoice.id,
          f"{number} buyer {buyer.name} total {total} received {data.received}")
    db.commit()
    db.refresh(invoice)
    return invoice_out(db, invoice, detail=True)


@app.get("/api/invoices")
@app.get("/api/sales")
def list_invoices(status: str = "", buyer_id: int | None = None,
                  db: DBSession = Depends(get_db), user=Depends(require_user)):
    query = select(Invoice).where(Invoice.business_id == user.business_id)
    if buyer_id:
        query = query.where(Invoice.buyer_id == buyer_id)
    items = [invoice_out(db, i) for i in db.scalars(
        query.order_by(Invoice.invoice_date.desc(), Invoice.id.desc()))]
    if status:
        items = [i for i in items if i["status"].lower() == status.lower()]
    return {"total": len(items), "items": items}


@app.get("/api/invoices/{invoice_id}")
def get_invoice_detail(invoice_id: int, db: DBSession = Depends(get_db),
                       user=Depends(require_user)):
    return invoice_out(db, get_invoice(db, user, invoice_id), detail=True)


@app.get("/api/invoices/{invoice_id}/print")
def print_invoice(invoice_id: int, db: DBSession = Depends(get_db),
                  user=Depends(require_user)):
    inv = get_invoice(db, user, invoice_id)
    out = invoice_out(db, inv, detail=True)
    b, buyer = user.business, inv.buyer
    esc = html_lib.escape
    rows = "".join(
        f"<tr><td>{esc(i['product_name'])}<br><small>{esc(i['sku'])}</small></td>"
        f"<td class='r'>{i['qty_input']:g} {esc(i['unit_type'])} ({i['qty_pieces']} pcs)</td>"
        f"<td class='r'>₹{i['rate']:,.2f}</td><td class='r'>₹{i['amount']:,.2f}</td></tr>"
        for i in out["items"])
    pays = "".join(
        f"<tr><td>{esc(p['payment_date'])}</td><td>{esc(p['method'])}</td>"
        f"<td class='r'>₹{p['amount']:,.2f}</td></tr>" for p in out["payments"])
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>{esc(inv.number)} — {esc(b.name)}</title>
<style>body{{font-family:system-ui,sans-serif;color:#111;margin:32px;max-width:760px}}
table{{width:100%;border-collapse:collapse;margin:16px 0}}th,td{{border-bottom:1px solid #ccc;
padding:8px;text-align:left}}.r{{text-align:right;font-variant-numeric:tabular-nums}}
h1{{margin:0}}.muted{{color:#555}}@media print{{button{{display:none}}}}</style></head>
<body><button onclick="window.print()">Print / PDF save karein</button>
<h1>{esc(b.name)}</h1><p class="muted">{esc(b.address)} {esc(b.city)}<br>
{esc(b.phone)}{' · GST ' + esc(b.gst) if b.gst else ''}</p>
<h2>Invoice / Challan {esc(inv.number)}</h2>
<p>Buyer: <b>{esc(buyer.name)}</b>{' (' + esc(buyer.shop_name) + ')' if buyer.shop_name else ''}<br>
{esc(buyer.address)} {esc(buyer.city)} · {esc(buyer.mobile)}
{'<br>GST ' + esc(buyer.gst) if buyer.gst else ''}<br>
Date: {esc(out['invoice_date'])} · Due date: {esc(out['due_date'])} · Status: {esc(out['status'])}</p>
<table><thead><tr><th>Product</th><th class="r">Qty</th><th class="r">Rate</th>
<th class="r">Amount</th></tr></thead><tbody>{rows}</tbody></table>
<p class="r">Total: <b>₹{out['total']:,.2f}</b><br>Received: ₹{out['received']:,.2f}<br>
Balance due: <b>₹{out['balance']:,.2f}</b></p>
{'<h3>Payments</h3><table><tbody>' + pays + '</tbody></table>' if pays else ''}
<p class="muted">{esc(inv.note)}</p></body></html>"""
    return HTMLResponse(html)


# ---------- payments & reminders ----------
@app.post("/api/payments")
def record_payment(data: PaymentIn, db: DBSession = Depends(get_db),
                   user=Depends(require_user)):
    require_perm(user, "payments_write")
    if data.method not in PAYMENT_METHODS:
        return err(422, "invalid_method",
                   f"Payment method {', '.join(PAYMENT_METHODS)} me se chunein")
    invoice = get_invoice(db, user, data.invoice_id)
    balance = Decimal(invoice.total) - invoice_received(db, invoice.id)
    if balance <= 0:
        return err(422, "already_paid", f"{invoice.number} is already fully paid")
    if data.amount > balance:
        return err(422, "overpayment",
                   f"Amount is more than balance ₹{balance} on {invoice.number}")
    payment = Payment(business_id=user.business_id, invoice_id=invoice.id,
                      buyer_id=invoice.buyer_id, amount=data.amount,
                      payment_date=data.payment_date or today_local(),
                      method=data.method, note=data.note, created_by=user.id)
    db.add(payment); db.flush()
    audit(db, user, "payment_record", "invoice", invoice.id,
          f"{invoice.number} +₹{data.amount} via {data.method}")
    db.commit()
    return {"payment": payment_out(payment), "invoice": invoice_out(db, invoice, detail=True)}


@app.get("/api/payments")
def list_payments(buyer_id: int | None = None, db: DBSession = Depends(get_db),
                  user=Depends(require_user)):
    query = select(Payment).where(Payment.business_id == user.business_id)
    if buyer_id:
        query = query.where(Payment.buyer_id == buyer_id)
    rows = list(db.scalars(query.order_by(Payment.payment_date.desc(), Payment.id.desc())))
    return {"total": len(rows), "items": [payment_out(p) for p in rows]}


def whatsapp_number(phone):
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if len(digits) >= 11:
        return digits
    return None


def reminder_message(business, buyer, invoice, balance, kind):
    when = {"due-7": "7 din me due hai", "due-1": "kal due hai",
            "due": "aaj due hai", "overdue": "due date nikal gayi hai"}.get(kind, "due hai")
    return (f"Namaste {buyer.name} ji, {business.name} ki taraf se payment reminder. "
            f"Invoice {invoice.number} ka ₹{money(balance):,.2f} baaki hai, "
            f"due date {invoice.due_date.isoformat()} ({when}). "
            f"Kripya payment kar dein. Dhanyavaad! "
            f"(Reminder: ₹{money(balance):,.2f} pending for invoice {invoice.number}, "
            f"due {invoice.due_date.isoformat()}.)")


REMINDER_SCHEDULE = (("due-7", -7), ("due-1", -1), ("due", 0), ("overdue", 1))


@app.get("/api/reminders")
def reminder_schedule(db: DBSession = Depends(get_db), user=Depends(require_user)):
    """Reminder schedule for unpaid invoices. WhatsApp is manual
    click-to-send only (wa.me link); nothing is sent automatically."""
    today = today_local()
    items = []
    invoices = db.scalars(select(Invoice).where(Invoice.business_id == user.business_id)
                          .order_by(Invoice.due_date))
    for inv in invoices:
        balance = Decimal(inv.total) - invoice_received(db, inv.id)
        if balance <= 0:
            continue  # paid: reminders stop
        buyer = inv.buyer
        number = whatsapp_number(buyer.whatsapp or buyer.mobile)
        sent = {r.kind: r for r in db.scalars(select(ReminderLog).where(
            ReminderLog.business_id == user.business_id,
            ReminderLog.invoice_id == inv.id).order_by(ReminderLog.id))}
        for kind, offset in REMINDER_SCHEDULE:
            remind_on = inv.due_date + dt.timedelta(days=offset)
            message = reminder_message(user.business, buyer, inv, balance, kind)
            items.append({
                "invoice_id": inv.id, "invoice_number": inv.number,
                "buyer_id": buyer.id, "buyer_name": buyer.name,
                "shop_name": buyer.shop_name, "kind": kind,
                "remind_on": remind_on.isoformat(), "due_date": inv.due_date.isoformat(),
                "balance": money(balance),
                "state": "today" if remind_on == today else
                         ("past" if remind_on < today else "upcoming"),
                "is_overdue": inv.due_date < today,
                "message": message,
                "whatsapp_url": (f"https://wa.me/{number}?text={quote(message)}"
                                 if number else None),
                "last_sent_at": sent[kind].created_at.isoformat() if kind in sent else None,
            })
    return {"total": len(items), "items": items,
            "note": "Manual click-to-send only. Open the WhatsApp link, check the "
                    "message, press send yourself, then mark it sent here."}


@app.post("/api/reminders/{invoice_id}/sent")
def mark_reminder_sent(invoice_id: int, data: ReminderSentIn,
                       db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "payments_write")
    if data.kind not in dict(REMINDER_SCHEDULE):
        return err(422, "invalid_kind", "Kind must be due-7, due-1, due or overdue")
    invoice = get_invoice(db, user, invoice_id)
    balance = Decimal(invoice.total) - invoice_received(db, invoice.id)
    if balance <= 0:
        return err(422, "already_paid", "Invoice is paid; reminders have stopped")
    log = ReminderLog(business_id=user.business_id, invoice_id=invoice.id,
                      buyer_id=invoice.buyer_id, kind=data.kind, channel="whatsapp",
                      message=reminder_message(user.business, invoice.buyer, invoice,
                                               balance, data.kind),
                      created_by=user.id)
    db.add(log); db.flush()
    audit(db, user, "reminder_sent", "invoice", invoice.id,
          f"{invoice.number} {data.kind}")
    db.commit()
    return {"id": log.id, "invoice_id": invoice.id, "kind": data.kind,
            "created_at": log.created_at.isoformat()}


@app.get("/api/reminders/history")
def reminder_history(db: DBSession = Depends(get_db), user=Depends(require_user)):
    rows = db.scalars(select(ReminderLog).where(
        ReminderLog.business_id == user.business_id).order_by(ReminderLog.id.desc()))
    out = []
    for r in rows:
        inv = db.get(Invoice, r.invoice_id)
        buyer = db.get(Buyer, r.buyer_id)
        out.append({"id": r.id, "invoice_id": r.invoice_id,
                    "invoice_number": inv.number if inv else "",
                    "buyer_name": buyer.name if buyer else "", "kind": r.kind,
                    "channel": r.channel, "message": r.message,
                    "created_at": r.created_at.isoformat()})
    return {"items": out}


# ---------- reports & CSV export ----------
def report_range(period, date_from, date_to):
    today = today_local()
    if date_from or date_to:
        return date_from or dt.date.min, date_to or today
    if period == "daily":
        return today, today
    if period == "weekly":
        return today - dt.timedelta(days=today.weekday()), today
    if period == "monthly":
        return today.replace(day=1), today
    return dt.date.min, today  # all


# ---------- smart insights: reorder, expiry intelligence, assistant ----------
# Rule-based, real DB data only. No external AI, no fake predictions:
# every number below is computed from this business's own records and the
# basis (days of sales, stock on hand) is returned with the suggestion.
class AssistantIn(BaseModel):
    question: str = Field(min_length=1, max_length=300)

    @field_validator("question", mode="before")
    @classmethod
    def _strip_q(cls, v):
        return _strip_required(v)


def _insights(db, user):
    today = today_local()
    products = [p for p in db.scalars(select(Product).where(
        Product.business_id == user.business_id)) if not p.archived]
    active_ids = {p.id for p in products}
    batches = [b for b in db.scalars(select(Batch).where(
        Batch.business_id == user.business_id)) if b.product_id in active_ids]
    stock = defaultdict(int)
    for b in batches:
        if not is_expired(b, today):
            stock[b.product_id] += b.qty_total
    # Sales velocity: pieces sold in last 30 days (invoice items, real data)
    since = today - dt.timedelta(days=29)
    sold30 = defaultdict(int)
    sold_all = defaultdict(int)
    for it, inv_date in db.execute(
            select(InvoiceItem, Invoice.invoice_date)
            .join(Invoice, Invoice.id == InvoiceItem.invoice_id)
            .where(InvoiceItem.business_id == user.business_id)):
        sold_all[it.product_id] += it.qty_pieces
        if inv_date >= since:
            sold30[it.product_id] += it.qty_pieces
    reorder = []
    for p in products:
        on_hand = stock[p.id]
        per_day = sold30[p.id] / 30.0
        days_left = round(on_hand / per_day, 1) if per_day > 0 else None
        # Suggest when below threshold, or stock covers < 14 days of sales.
        if on_hand <= p.low_stock_threshold or (days_left is not None and days_left < 14):
            target_days = 30
            suggest = max(0, int(round(per_day * target_days)) - on_hand)
            if suggest == 0 and on_hand <= p.low_stock_threshold:
                suggest = max(p.low_stock_threshold * 2 - on_hand, 1)
            confidence = ("high" if sold30[p.id] >= 30 else
                          "medium" if sold30[p.id] >= 5 else "low")
            reorder.append({
                "product_id": p.id, "name": p.name, "sku": p.sku,
                "supplier": p.supplier, "stock_pieces": on_hand,
                "low_stock_threshold": p.low_stock_threshold,
                "sold_last_30d_pieces": sold30[p.id],
                "avg_per_day": round(per_day, 2),
                "days_of_stock_left": days_left,
                "suggested_order_pieces": suggest,
                "suggested_order_boxes": (
                    -(-suggest // p.pieces_per_box) if p.pieces_per_box > 1 else None),
                "confidence": confidence,
                "basis": (f"Pichhle 30 din me {sold30[p.id]} pcs bika "
                          f"(roz ~{round(per_day, 2)}), abhi {on_hand} pcs hai"
                          + (f", lagbhag {days_left} din chalega" if days_left is not None
                             else ", bikri ka data kam hai isliye threshold se andaaz")),
            })
    reorder.sort(key=lambda r: (r["days_of_stock_left"] is None,
                                r["days_of_stock_left"] or 9999))
    names = {p.id: p.name for p in products}
    expiry = []
    for b in batches:
        if b.qty_total <= 0 or not b.expiry_date:
            continue
        days = (b.expiry_date - today).days
        if days > 90:
            continue
        value = Decimal(b.qty_total) * Decimal(b.purchase_price or 0)
        # Can it sell before expiry at current velocity? Real sales basis.
        per_day = sold30[b.product_id] / 30.0
        sellable = int(per_day * max(days, 0)) if per_day > 0 else None
        risk = ("expired" if days < 0 else
                "high" if days <= 7 or (sellable is not None and sellable < b.qty_total) else
                "medium" if days <= 30 else "low")
        expiry.append({
            "product_id": b.product_id, "product_name": names.get(b.product_id, ""),
            "batch_number": b.batch_number, "expiry_date": b.expiry_date.isoformat(),
            "days_to_expiry": days, "qty_total": b.qty_total,
            "stock_value": money(value), "risk": risk,
            "expected_sellable_before_expiry": sellable,
            "basis": (f"Roz ~{round(per_day, 2)} pcs bikta hai; expiry tak "
                      f"lagbhag {sellable} pcs bik sakta hai, batch me {b.qty_total} hai"
                      if sellable is not None else
                      "Pichhle 30 din ki bikri nahi hai — bikri ka andaaz nahi lag sakta"),
            "action": ("Expired hai — bechna band, adjustment/claim karein" if days < 0 else
                       "Pehle yehi batch bechein (FEFO), scheme/discount soch sakte hain"
                       if risk == "high" else "FEFO se pehle nikalein, nazar rakhein"),
        })
    expiry.sort(key=lambda e: e["days_to_expiry"])
    # Forecast: sirf asli bikri se andaaz. Kam data ho to saaf mana.
    inv_days = {}
    for inv in db.scalars(select(Invoice).where(Invoice.business_id == user.business_id)):
        if inv.invoice_date >= since:
            inv_days[inv.invoice_date] = inv_days.get(inv.invoice_date, Decimal("0")) + Decimal(inv.total)
    days_with_sales = len(inv_days)
    total30 = sum(inv_days.values(), Decimal("0"))
    if days_with_sales >= 7:
        avg_day = total30 / Decimal(30)
        forecast = {"available": True, "basis_days": 30,
                    "days_with_sales": days_with_sales,
                    "avg_daily_sales": money(avg_day),
                    "next_7d_estimate": money(avg_day * 7),
                    "next_30d_estimate": money(avg_day * 30),
                    "confidence": "medium" if days_with_sales >= 20 else "low",
                    "basis": f"Pichhle 30 din me {days_with_sales} din bikri hui, kul ₹{money(total30)}; "
                             "roz ke average se andaaz hai, tyohar/season se badal sakta hai."}
    else:
        forecast = {"available": False, "days_with_sales": days_with_sales,
                    "basis": "Andaaz ke liye data kam hai — kam se kam 7 din ki bikri chahiye, "
                             f"abhi {days_with_sales} din ka data hai."}
    return {"generated_for_date": today.isoformat(), "forecast": forecast,
            "data_basis": "Aapke apne stock, batch aur pichhle 30 din ki bikri se hisaab. "
                          "Yeh andaaz hai, pakki bhavishyavani nahi.",
            "reorder": reorder[:20], "expiry_intelligence": expiry[:20],
            "expiry_value_at_risk_30d": money(sum(
                Decimal(e["stock_value"]) for e in expiry if 0 <= e["days_to_expiry"] <= 30))}


@app.get("/api/insights")
def insights(db: DBSession = Depends(get_db), user=Depends(require_user)):
    return _insights(db, user)


@app.post("/api/assistant")
def assistant(data: AssistantIn, db: DBSession = Depends(get_db),
              user=Depends(require_user)):
    """Read-only data assistant. Keyword intent matching over the business's
    own records; never creates/edits/deletes anything, no external AI."""
    q = data.question.lower()
    today = today_local()
    ins = _insights(db, user)
    dash = dashboard(db=db, user=user)
    def has(*words):
        return any(w in q for w in words)
    intent, answer, items = "help", "", []
    if has("expiry", "expire", "kharab", "date nikal", "batch"):
        intent = "expiry"
        items = ins["expiry_intelligence"][:8]
        answer = (f"Agle 90 din me {len(ins['expiry_intelligence'])} batch expiry ke paas hain; "
                  f"30 din ke andar wale stock ki keemat ₹{ins['expiry_value_at_risk_30d']} hai. "
                  "Pehle expiry wala batch pehle bechein (FEFO).") if items else \
            "Agle 90 din me koi batch expiry ke paas nahi hai."
    elif has("order", "reorder", "mangana", "mangwana", "kharid", "purchase", "kam stock", "low stock", "stock kam", "khatm"):
        intent = "reorder"
        items = ins["reorder"][:8]
        answer = (f"{len(ins['reorder'])} product order karne layak hain — neeche har ek ka "
                  "hisaab (30 din ki bikri, bacha stock, kitne din chalega) diya hai.") if items else \
            "Abhi koi product order karne ki haalat me nahi hai — stock theek hai."
    elif has("udhaar", "outstanding", "lena", "baki", "pending payment", "due", "overdue", "paisa aana"):
        intent = "outstanding"
        items = dash["top_buyers"]
        answer = (f"Kul udhaar ₹{dash['pending_payments_total']} hai, "
                  f"{dash['pending_payments_count']} invoice pending hain. "
                  f"Overdue {dash['overdue_count']} invoice, ₹{dash['overdue_total']}.")
    elif has("forecast", "andaaz", "agle", "future", "bhavishya", "prediction"):
        intent = "forecast"
        f = ins["forecast"]
        answer = (f"Agle 7 din ki bikri ka andaaz ₹{f['next_7d_estimate']} aur 30 din ka "
                  f"₹{f['next_30d_estimate']} hai. {f['basis']}") if f["available"] else f["basis"]
    elif has("aaj", "today", "bikri", "sales", "collection", "kitna bika"):
        intent = "today"
        items = dash["top_products"]
        answer = (f"Aaj ({today.isoformat()}) bikri ₹{dash['today_sales']} aur "
                  f"collection ₹{dash['today_collection']} hai.")
    elif has("top", "sabse zyada bik", "best", "zyada bikne"):
        intent = "top_products"
        items = dash["top_products"]
        answer = "Sabse zyada bikne wale product neeche hain (kul bikri ke hisaab se)."
    elif has("stock value", "stock ki keemat", "godown", "dukaan me kitna", "kul stock"):
        intent = "stock"
        answer = (f"Stock ki keemat ₹{dash['stock_value']} hai, kul "
                  f"{dash['total_stock_units']} pieces — godown {dash['godown_units']}, "
                  f"dukaan {dash['shop_units']}.")
    else:
        answer = ("Main aapke asli data se jawab deta hoon. Aise poochh sakte hain: "
                  "'kaun sa stock kam hai?', 'expiry kab hai?', 'kitna udhaar baki hai?', "
                  "'aaj kitni bikri hui?', 'kya order karna chahiye?'")
    return {"intent": intent, "answer": answer, "items": items,
            "read_only": True,
            "basis": "Jawab aapke business ke asli record se hai; main kuch badalta nahi hoon."}


@app.get("/api/reports/summary")
@app.get("/api/reports")
def reports_summary(period: str = "monthly", date_from: dt.date | None = None,
                    date_to: dt.date | None = None,
                    db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "reports")
    if period not in ("daily", "weekly", "monthly", "all"):
        return err(422, "invalid_period", "Period daily/weekly/monthly/all me se chunein")
    if date_from and date_to and date_from > date_to:
        return err(422, "invalid_dates", "date_from date_to se pehle hona chahiye")
    start, end = report_range(period, date_from, date_to)
    today = today_local()
    invoices = [i for i in db.scalars(select(Invoice).where(
        Invoice.business_id == user.business_id))
        if start <= i.invoice_date <= end]
    # Daily / weekly / monthly sales totals over the selected range.
    def bucket(d, kind):
        if kind == "daily":
            return d.isoformat()
        if kind == "weekly":
            return (d - dt.timedelta(days=d.weekday())).isoformat()
        return d.strftime("%Y-%m")
    grouped = {}
    for kind in ("daily", "weekly", "monthly"):
        totals = defaultdict(lambda: {"sales": Decimal("0"), "invoices": 0})
        for inv in invoices:
            key = bucket(inv.invoice_date, kind)
            totals[key]["sales"] += Decimal(inv.total)
            totals[key]["invoices"] += 1
        grouped[kind] = [{"period": k, "sales": money(v["sales"]),
                          "invoices": v["invoices"]}
                         for k, v in sorted(totals.items())]
    product_wise, buyer_wise = {}, {}
    profit = Decimal("0")
    for inv in invoices:
        bw = buyer_wise.setdefault(inv.buyer_id, {
            "buyer_id": inv.buyer_id, "buyer_name": inv.buyer.name if inv.buyer else "",
            "sales": Decimal("0"), "invoices": 0})
        bw["sales"] += Decimal(inv.total); bw["invoices"] += 1
        for item in inv.items:
            pw = product_wise.setdefault(item.product_id, {
                "product_id": item.product_id,
                "product_name": item.product.name if item.product else "",
                "qty_pieces": 0, "sales": Decimal("0"), "cost": Decimal("0")})
            pw["qty_pieces"] += item.qty_pieces
            pw["sales"] += Decimal(item.amount)
            pw["cost"] += Decimal(item.cost_total or 0)
            profit += Decimal(item.amount) - Decimal(item.cost_total or 0)
    all_invoices = list(db.scalars(select(Invoice).where(
        Invoice.business_id == user.business_id)))
    outstanding, overdue = [], []
    for inv in all_invoices:
        balance = Decimal(inv.total) - invoice_received(db, inv.id)
        if balance > 0:
            entry = invoice_out(db, inv)
            outstanding.append(entry)
            if inv.due_date < today:
                overdue.append(entry)
    batches = [b for b in db.scalars(select(Batch).where(
        Batch.business_id == user.business_id)) if b.qty_total > 0 and b.expiry_date]
    expiring = [batch_out(b, today) for b in batches
                if today <= b.expiry_date <= today + dt.timedelta(days=90)]
    expired = [batch_out(b, today) for b in batches if is_expired(b, today)]
    movements = [m for m in db.scalars(select(StockMovement).where(
        StockMovement.business_id == user.business_id))
        if start <= m.created_at.date() <= end]
    stock_in = sum(m.qty_delta for m in movements if m.qty_delta > 0)
    stock_out = -sum(m.qty_delta for m in movements if m.qty_delta < 0)
    by_kind = defaultdict(int)
    for m in movements:
        by_kind[m.kind] += m.qty_delta
    collections = Decimal(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.business_id == user.business_id,
        Payment.payment_date >= start, Payment.payment_date <= end)) or 0)
    return {
        "period": period, "date_from": start.isoformat(), "date_to": end.isoformat(),
        "sales_total": money(sum(Decimal(i.total) for i in invoices)),
        "invoice_count": len(invoices), "collections_total": money(collections),
        "profit": money(profit),
        "sales_daily": grouped["daily"], "sales_weekly": grouped["weekly"],
        "sales_monthly": grouped["monthly"],
        "product_wise": [{**v, "sales": money(v["sales"]), "cost": money(v["cost"]),
                          "profit": money(v["sales"] - v["cost"])}
                         for v in sorted(product_wise.values(),
                                         key=lambda x: -x["sales"])],
        "buyer_wise": [{**v, "sales": money(v["sales"])}
                       for v in sorted(buyer_wise.values(), key=lambda x: -x["sales"])],
        "outstanding": outstanding,
        "outstanding_total": money(sum(Decimal(o["balance"]) for o in outstanding)),
        "overdue": overdue,
        "overdue_total": money(sum(Decimal(o["balance"]) for o in overdue)),
        "expiring": sorted(expiring, key=lambda x: x["days_to_expiry"]),
        "expired": expired,
        "stock_in": stock_in, "stock_out": stock_out,
        "stock_by_kind": dict(by_kind),
    }


def csv_response(filename, header, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for row in rows:
        writer.writerow([
            ("'" + v) if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r")
            else v for v in row])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/reports/export/{kind}.csv")
def export_csv(kind: str, db: DBSession = Depends(get_db), user=Depends(require_user)):
    require_perm(user, "reports")
    today = today_local()
    if kind == "products":
        rows = []
        for p in db.scalars(select(Product).where(
                Product.business_id == user.business_id).order_by(Product.name)):
            o = product_out(db, user, p)
            rows.append([p.sku, p.name, p.category, p.company, p.barcode, p.unit,
                         p.pieces_per_box, money(p.purchase_price),
                         money(p.selling_price), o["qty_godown"], o["qty_shop"],
                         o["qty_total"], o["stock_value"], p.supplier, p.archived])
        return csv_response("products.csv",
                            ["sku", "name", "category", "company", "barcode", "unit",
                             "pieces_per_box", "purchase_price", "selling_price",
                             "qty_godown", "qty_shop", "qty_total", "stock_value",
                             "supplier", "archived"], rows)
    if kind in ("buyers", "buyers-outstanding", "outstanding"):
        rows = []
        for b in db.scalars(select(Buyer).where(
                Buyer.business_id == user.business_id).order_by(Buyer.name)):
            o = buyer_out(db, user, b)
            rows.append([b.name, b.shop_name, b.mobile, b.whatsapp, b.city, b.gst,
                         b.payment_terms_days, o["total_supplied"],
                         o["total_received"], o["outstanding"], b.archived])
        return csv_response("buyers-outstanding.csv",
                            ["name", "shop_name", "mobile", "whatsapp", "city", "gst",
                             "payment_terms_days", "total_supplied", "total_received",
                             "outstanding", "archived"], rows)
    if kind == "sales":
        rows = []
        for inv in db.scalars(select(Invoice).where(
                Invoice.business_id == user.business_id)
                .order_by(Invoice.invoice_date, Invoice.id)):
            o = invoice_out(db, inv)
            rows.append([inv.number, inv.invoice_date.isoformat(),
                         inv.buyer.name if inv.buyer else "",
                         inv.buyer.shop_name if inv.buyer else "",
                         inv.due_date.isoformat(), o["total"], o["received"],
                         o["balance"], o["status"]])
        return csv_response("sales.csv",
                            ["invoice", "date", "buyer", "shop", "due_date", "total",
                             "received", "balance", "status"], rows)
    if kind == "expiry":
        rows = []
        for b in db.scalars(select(Batch).where(Batch.business_id == user.business_id)):
            if b.qty_total <= 0:
                continue
            o = batch_out(b, today)
            rows.append([o["sku"], o["product_name"], o["company"], b.batch_number,
                         o["mfg_date"] or "", o["expiry_date"] or "",
                         o["days_to_expiry"] if o["days_to_expiry"] is not None else "",
                         o["expired"], b.qty_godown, b.qty_shop, b.qty_total,
                         o["stock_value"]])
        rows.sort(key=lambda r: (r[6] == "", r[6] if r[6] != "" else 0))
        return csv_response("expiry.csv",
                            ["sku", "product", "company", "batch", "mfg_date",
                             "expiry_date", "days_to_expiry", "expired", "qty_godown",
                             "qty_shop", "qty_total", "stock_value"], rows)
    raise _Http(404, "not_found", "Export kind must be products, buyers, sales or expiry")
