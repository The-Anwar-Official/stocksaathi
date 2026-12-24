# StockSaathi

Stock, expiry, sales/delivery and payment tracking for an FMCG distributor
or a very large shop. Godown + shop stock, batch-wise expiry, buyer
outstanding, delivery invoices and WhatsApp payment reminders — in one
dark, mobile-first web app. Hinglish-friendly labels, ₹ amounts.

Built with FastAPI + SQLAlchemy. SQLite by default locally, Postgres via
`DATABASE_URL` in production. No CDN, no paid service required.

## What it does

- **Login + team roles** — Admin (everything, incl. team/settings),
  Manager (most things), Staff (stock entries + delivery only; no delete,
  no reports/export, no payments), Accounts (payments/invoices/reports).
  Permissions are enforced on the server, and every business's data is
  isolated from every other business. Important changes go to an audit log.
- **Dashboard** — total products, stock units, stock value, expiry soon
  (30 days), expired, pending payments (total + count), today's
  collection, due in 7 days, overdue, low stock, recent transactions.
- **Products & batches** — name, SKU (unique per business), category,
  company/brand, barcode, unit, pieces-per-box conversion, purchase and
  selling price, low-stock threshold, supplier. Each batch has batch
  number, mfg date, expiry date, purchase price and separate godown/shop
  quantities.
- **Stock** — purchase entry into a batch/location, sale deduction by
  **FEFO** (earliest expiry first; expired batches can never be sold),
  low-stock list, damaged/expired adjustment with a mandatory reason,
  full stock in/out ledger, godown ↔ shop transfer, scheme/free-goods
  record (free qty in/out with scheme note), and damage claims to the
  company (company, batch, qty, amount, status).
- **Expiry alerts** — configurable thresholds (default 90/30/7/1 days in
  Settings), grouped expiring list, expired list.
- **Buyers** — name, shop/company, mobile, WhatsApp, email, address,
  city, GST, payment terms (15/30/45 days or other), total supplied /
  received / outstanding, full transaction history.
- **Sales / delivery** — invoice `INV-1001`, `INV-1002`, … sequential per
  business; multiple items in pieces or boxes (converted automatically);
  amount received at delivery; due date = invoice date + buyer terms
  (editable); status Paid / Partial / Pending / Overdue computed from
  payments and due date; printable invoice/challan page.
- **Payments & reminders** — record payments against an invoice,
  outstanding updates automatically, reminder schedule at due-7, due-1,
  due date and overdue for every unpaid invoice, reminder history when
  you mark one sent, and reminders stop when the invoice is paid.
- **Reports** — daily/weekly/monthly sales, product-wise, buyer-wise,
  outstanding, overdue, expiring, expired, stock in/out, profit
  (selling − purchase on sold qty), and CSV exports (products, buyers
  outstanding, sales, expiry).

## WhatsApp reminders — manual click-to-send (important)

Reminders are **not** sent automatically. The app builds a `wa.me` link
with the reminder message pre-filled (Hindi + English); you tap it,
check the message in WhatsApp, and press send yourself, then mark it
sent in the app. This is deliberate and free:

- The official WhatsApp Business API is a paid, approval-based service
  (per-conversation pricing, pre-approved message templates, a verified
  business number). It is not free and cannot be switched on from this
  app alone.
- Unofficial "auto-send" tools break WhatsApp's terms and get numbers
  banned — the shop's number is too important to risk.
- There is **no Instagram auto-messaging** either: Instagram does not
  offer a free, rules-compliant way to auto-DM customers payment
  reminders, and automation there risks the account.

If the business later buys the official WhatsApp Business API, the
reminder schedule and message text here are already shaped for it.

## Run locally

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload
# open http://127.0.0.1:8000
```

Local data is saved in `stocksaathi.db` (SQLite, git-ignored).

## Demo data (fictional, not auto-loaded)

```bash
.venv/bin/python scripts/seed_demo.py
# login: demo@stocksaathi.local / demo12345   (demo only)
```

Seeds a clearly-labelled fictional FMCG distributor: sample products with
godown + shop batches (including near-expiry and one expired batch),
buyers, one overdue part-paid invoice and one pending invoice. Never use
the demo password for a real business; delete the demo user afterwards.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Covers auth + tenant isolation, product/batch/stock entry, FEFO sale
deduction, expired/insufficient stock blocking, box conversion, transfer,
mandatory adjustment reason, buyer outstanding, partial → paid payments,
reminder schedule + `wa.me` link, expiry alerts, role permission denials,
dashboard numbers, reports/CSV export, and the Vercel entrypoint config.

## Deploy on Vercel (free)

The repo is Vercel-ready: `api/index.py` serves the FastAPI app and
`vercel.json` rewrites all routes to it, bundling `web/**`.

1. Import the project in Vercel (free Hobby plan is enough).
2. Create a free Postgres (e.g. Neon or Supabase) and set these
   environment variables **in the Vercel dashboard** (never in GitHub):
   - `DATABASE_URL` — the Postgres connection string
     (`postgres://…` and `postgresql://…` both work).
   - `COOKIE_SECURE=1` (also accepts `true`/`yes`).
3. Deploy, open the URL, register the business, add the team.

> **Warning:** without `DATABASE_URL`, Vercel falls back to a temporary
> SQLite file in `/tmp`. The app will open, but **all data resets** on
> cold starts and redeploys. Set `DATABASE_URL` before entering any real
> stock, buyer or payment data.

## Security notes

Passwords are hashed with PBKDF2 (600k iterations). Sessions use a random
httpOnly cookie; only its SHA-256 hash is stored. Writes need a CSRF
token (double-submit). Login is rate-limited, requests are capped at
256 KB, and security headers (CSP, `nosniff`, frame denial) are set on
every response. Secrets live only in environment variables —
`.env.example` contains placeholders only.

## Honest limitations

- WhatsApp reminders are manual click-to-send only (see above); no
  Instagram automation, no SMS, no push notifications.
- Payments are **recorded**, not collected — no payment gateway, UPI
  collection or bank reconciliation. Cash/UPI is taken from the buyer
  separately and then entered here.
- No password-reset email yet: if a team member forgets their password,
  an Admin must set a new one for them (recreate/deactivate the member)
  until reset-by-email is built.
- Login rate limiting is in-memory per server instance (fine for one
  shop; not a distributed limiter).
- Quantities are whole pieces; box quantities must convert to whole
  pieces. No GST tax calculation on invoices (GST numbers are stored and
  printed, tax breakup is not computed), no barcode-scanner hardware
  integration (barcode is a stored/searchable field), and no offline mode.
- Profit uses the FEFO batch purchase price of the stock actually sold;
  scheme/free goods and damage claims are recorded but not netted into
  profit automatically.
