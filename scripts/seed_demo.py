"""DEMO seed — fictional FMCG distributor, clearly labelled demo data.
Not auto-loaded. Run: python scripts/seed_demo.py
Demo login: demo@stocksaathi.local / demo12345  (demo only — never use
this password for a real business; change/remove the demo user after
trying the app.)

All names, shops, phone numbers and amounts below are made up. Brand
names are generic sample labels in the style of large FMCG companies so
the demo looks like a real distributor's godown.
"""
import datetime as dt
import sys
from decimal import Decimal

sys.path.insert(0, ".")
from app.db import SessionLocal, init_db
from app.models import (Batch, Business, Buyer, Invoice, InvoiceItem, Payment,
                        Product, StockMovement, User)
from app.security import hash_password
from sqlalchemy import select

init_db()
db = SessionLocal()
today = dt.date.today()
if db.scalar(select(User).where(User.email == "demo@stocksaathi.local")):
    print("Demo already seeded")
    raise SystemExit

biz = Business(name="Demo FMCG Distributors (DEMO)", phone="9000000000",
               address="Demo Godown Road (demo)", city="Jaipur (demo)",
               expiry_alert_days="90,30,7,1", invoice_counter=1002)
db.add(biz)
db.flush()
admin = User(business_id=biz.id, name="Demo Owner (demo)",
             email="demo@stocksaathi.local",
             password_hash=hash_password("demo12345"), role="Admin")
db.add(admin)
db.add(User(business_id=biz.id, name="Demo Staff (demo)",
            email="staff@stocksaathi.local",
            password_hash=hash_password("demo12345"), role="Staff"))
db.flush()

# (name, sku, category, company, pieces/box, purchase, selling, threshold,
#  [(batch, expiry_days_from_today, godown, shop)])
catalog = [
    ("Sample Instant Noodles 70g (demo)", "DEMO-NOODLE-70", "Packaged Food",
     "Sample Foods (demo)", 48, "11", "14", 100,
     [("B-EXP-OLD", -5, 40, 0), ("B-NOOD-1", 12, 480, 96), ("B-NOOD-2", 140, 960, 0)]),
    ("Sample Bath Soap 100g (demo)", "DEMO-SOAP-100", "Personal Care",
     "Sample Care (demo)", 72, "24", "30", 72,
     [("B-SOAP-1", 25, 360, 72), ("B-SOAP-2", 300, 720, 0)]),
    ("Sample Atta 10kg (demo)", "DEMO-ATTA-10", "Staples",
     "Sample Staples (demo)", 1, "360", "410", 20,
     [("B-ATTA-1", 45, 60, 15)]),
    ("Sample Tea 250g (demo)", "DEMO-TEA-250", "Beverages",
     "Sample Beverages (demo)", 24, "95", "120", 48,
     [("B-TEA-1", 6, 24, 12), ("B-TEA-2", 200, 240, 24)]),
    ("Sample Detergent 1kg (demo)", "DEMO-DET-1KG", "Home Care",
     "Sample Home (demo)", 12, "88", "110", 36,
     [("B-DET-1", 80, 120, 36)]),
]
products = {}
for name, sku, cat, company, ppb, purchase, selling, threshold, batches in catalog:
    p = Product(business_id=biz.id, name=name, sku=sku, category=cat,
                company=company, unit="piece", pieces_per_box=ppb,
                purchase_price=Decimal(purchase), selling_price=Decimal(selling),
                low_stock_threshold=threshold, supplier="Demo Supplier (demo)")
    db.add(p)
    db.flush()
    products[sku] = p
    for batch_number, expiry_in, godown, shop in batches:
        batch = Batch(business_id=biz.id, product_id=p.id,
                      batch_number=batch_number,
                      mfg_date=today - dt.timedelta(days=180),
                      expiry_date=today + dt.timedelta(days=expiry_in),
                      qty_godown=godown, qty_shop=shop,
                      purchase_price=Decimal(purchase))
        db.add(batch)
        db.flush()
        for location, qty in (("godown", godown), ("shop", shop)):
            if qty:
                db.add(StockMovement(business_id=biz.id, product_id=p.id,
                                     batch_id=batch.id, kind="purchase",
                                     location=location, qty_delta=qty,
                                     reason="Demo opening stock",
                                     created_by=admin.id))

buyers = []
for name, shop, mobile, terms in [
        ("Ramesh Gupta (demo)", "Gupta General Store (demo)", "9876500011", 15),
        ("Sunita Devi (demo)", "Sunita Kirana (demo)", "9876500012", 30),
        ("Imran Khan (demo)", "City Provision (demo)", "9876500013", 45)]:
    b = Buyer(business_id=biz.id, name=name, shop_name=shop, mobile=mobile,
              whatsapp=mobile, city="Jaipur (demo)", payment_terms_days=terms)
    db.add(b)
    db.flush()
    buyers.append(b)

# INV-1001: overdue, partially paid. INV-1002: pending, due soon.
demo_invoices = [
    (buyers[0], today - dt.timedelta(days=40), today - dt.timedelta(days=25),
     [("DEMO-NOODLE-70", 96, "14"), ("DEMO-SOAP-100", 72, "30")], "1000"),
    (buyers[1], today - dt.timedelta(days=26), today + dt.timedelta(days=4),
     [("DEMO-TEA-250", 48, "120")], "0"),
]
for idx, (buyer, inv_date, due, items, received) in enumerate(demo_invoices, start=1001):
    total = sum(Decimal(qty) * Decimal(rate) for _, qty, rate in items)
    inv = Invoice(business_id=biz.id, buyer_id=buyer.id, number=f"INV-{idx}",
                  invoice_date=inv_date, due_date=due, total=total,
                  note="Demo invoice — fictional", created_by=admin.id)
    db.add(inv)
    db.flush()
    for sku, qty, rate in items:
        p = products[sku]
        db.add(InvoiceItem(business_id=biz.id, invoice_id=inv.id, product_id=p.id,
                           qty_pieces=qty, qty_input=Decimal(qty),
                           unit_type="pieces", rate=Decimal(rate),
                           amount=Decimal(qty) * Decimal(rate),
                           cost_total=Decimal(qty) * Decimal(p.purchase_price)))
    if Decimal(received) > 0:
        db.add(Payment(business_id=biz.id, invoice_id=inv.id, buyer_id=buyer.id,
                       amount=Decimal(received), payment_date=inv_date,
                       method="Cash", note="Demo part payment", created_by=admin.id))

db.commit()
print("Demo seeded (fictional data). Login: demo@stocksaathi.local / demo12345")
