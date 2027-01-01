# ERP - POS + Inventory

Flask + SQLite (or hosted Turso/libsql) point of sale for one shop. No build step:
Jinja templates, one stylesheet, a little inline JS. Design notes, tokens and how the
POS front end fits together: `docs/REDESIGN.md`.

## Run locally

```bash
git clone https://github.com/retr0ky/ERP-TEST.git
cd ERP-TEST
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py       # http://127.0.0.1:5000
```

The first boot creates one **admin** account. Its password comes from
`ERP_ADMIN_PASSWORD`, else the legacy `ERP_PASSWORD`, else a generated one that is
printed once in the log. Log in, then add cashiers under **Accounts**.

## Trial

A **new** shop (an empty database) works for 14 days, then shows only the unlock page until the
master password is typed in. Nothing is deleted, and it never locks in the middle of a day. The
days left are shown at the top of every page; clicking them lets you unlock early. Any logged-in
user can type the password, and one unlock covers every device of that shop.

- The date is in the shop's own database: `meta.trial_until` (`2027-01-15`, or `unlocked`). A shop
  that was running before trials existed has no such row and is never locked.
- To give someone more time, change that row: `UPDATE meta SET value = '2027-02-01' WHERE key = 'trial_until'`.
- The master password is the same for every shop, and only its hash is in the code (`MASTER_HASH` in
  `app.py`, with the command that makes a new one). `TRIAL_DAYS` is next to it.
- Moving a shop to another database with `sync_to_turso.py` starts a new trial there: unlock it again.

## Accounts and roles

| | admin | cashier |
| --- | --- | --- |
| sell, hold carts, take payments | yes | yes |
| add new products, stock **in** | yes | yes |
| edit / delete / restore / purge products | yes | manager PIN |
| stock **out** (damage, loss, counts) | yes | manager PIN |
| sets, category rename/delete, void sales | yes | manager PIN |
| Accounts, Logs | yes | manager PIN |

The **manager PIN** (`ERP_MANAGER_PIN`) unlocks the admin tier for a cashier's session
for `ERP_ADMIN_WINDOW` seconds (15 min). The audit log records those actions as
`name+PIN`. Wrong PINs are throttled per account. While `ERP_MANAGER_PIN` is unset,
`ERP_ADMIN_PASSWORD` still works as the PIN (with a warning in the log). Set a separate
PIN so the cashier's PIN is not also the admin's password.

## Pages

- `/`, `/pos`: point of sale. Type or scan into the search box (Enter adds the highlighted
  product; typing anywhere on the page lands there), or tap products, sets and category
  chips. Split payment across methods (Leasing needs a note), optional VAT, Complete sale.
- `/inventory`: products (live filter, sort, low-stock), sets, categories, deleted products,
  stock in/out with a reason.
- `/sales`: sales, newest first, 100 per page, searchable by ref, phone, note, item name or
  payment note. `/sales/<id>` is the printable receipt.
- `/logs` (admin): every stock move, with who did it, how much, why, and when.
- `/accounts` (admin): create users, change role, reset passwords, enable/disable.
- `/loans`: internal loans (дотоод зээл) to the shop's own stalls - open / closed tabs and
  what is still owed. `/loans/<id>` records repayments (amount, method, date) and returns, and
  prints a hand-over slip. `/loans/stalls` lists stalls (admins add and edit them).
- `/inventory/export.xlsx`: the products tab as an Excel file (Inventory → Export to Excel),
  with the on-screen filters, the qty out on loan, and stock value at cost.

## How the money and stock rules work

- **Checkout** is one transaction. A stock guard aborts the whole sale if any line can't be
  covered, so two tills can never sell the last unit twice.
- **Voids** keep the sale, marked `VOIDED` with who and when, and leave it out of the takings
  total. The stock returned is exactly what the sale took out, read from the audit log, so
  editing a set afterwards doesn't change what comes back. Sale numbers are never reused.
- **Surcharge** payment methods (`commission_mode = 'SURCHARGE'`) add their fee on top of
  that payment line: the total and the amount paid both include it. **Absorbed** fees are
  recorded but the shop pays them.
- **Every stock change is logged**: sales, voids, stock in/out, opening stock of a new
  product, and quantities typed on the edit form.
- Amounts are whole tögrög (INTEGER columns), printed like `1,900,000₮`. The currency symbol is `CURRENCY` at the top of `app.py`.
- Timestamps are shop-local (`ERP_TZ`, default `Asia/Ulaanbaatar`), not the server's clock.
  Vercel and Turso run on UTC. Rows written before this change keep whatever zone they had.
- Purging a product keeps its past sale lines (`product_id` becomes NULL, the name stays).
  Purge is refused while the product is a component of a set.

- **Line discounts**: any cashier can take a tögrög amount off one cart line (kept in the
  session as `disc`, capped at the line's value). `sale_items.line_total` is stored after the
  discount and `sale_items.discount` / `sales.discount` record it, so refunds pay back the net
  price. `/sales?disc=1` lists only discounted sales.
- **Internal loans**: the till's *Lend* button hands the cart to a stall instead of selling
  it. The price per line can be lowered. Stock leaves
  at once (logged as `loan`, same stock guard as checkout), but nothing shows in sales. Each
  repayment lowers the balance; returns put goods back in stock (`loan return`) and lower it
  too, but never below what the stall has already paid. When the balance reaches 0 the loan
  becomes one ordinary sale dated that moment, its payments being the repayments, so it
  counts in takings from then on. It can be refunded but not voided (the stall still has
  the goods, so a void would put phantom stock back). An admin can
  cancel a loan nobody has paid on (`loan cancelled` puts everything back).

## Environment variables

See `.env.example`. `.env` is read locally and never committed. On Vercel, set these under
Project Settings → Environment Variables.

| var | what it does |
| --- | --- |
| `TURSO_URL` / `TURSO_TOKEN` | use the hosted libsql database instead of `erp.db`. **Required** on Vercel, which keeps no files |
| `ERP_SECRET_KEY` | signs session cookies. Optional: without it one is made and kept in the database |
| `ERP_PUBLIC=1` | secure cookies, debug forced off. Always on when running on Vercel |
| `ERP_ADMIN_USER` / `ERP_ADMIN_PASSWORD` | the first-run admin account |
| `ERP_MANAGER_PIN` | the manager PIN (falls back to `ERP_ADMIN_PASSWORD`) |
| `ERP_ADMIN_WINDOW` | seconds a PIN unlock lasts (default 900) |
| `ERP_TZ` | shop time zone for timestamps (default `Asia/Ulaanbaatar`) |
| `ERP_LOGIN_MAX_FAILS`, `ERP_LOGIN_WINDOW`, `ERP_LOGIN_LOCK_SECONDS` | login/PIN throttling (5 tries / 300 s, then 30 s doubling, max 1 h) |
| `ERP_TRUST_PROXY=1` | behind your own reverse proxy: take the client IP from the last `X-Forwarded-For` hop. Not needed on Vercel |
| `ERP_DEBUG=1` | Flask debugger for local development only. Never on a reachable host |
| `ERP_DB` | path of the local SQLite file (ignored when `TURSO_URL` is set) |
| `ERP_HOST`, `ERP_PORT` | `python3 app.py` bind address |
| `ERP_SALES_PAGE` | sales per page (default 100) |

## Hosting (Vercel + Turso)

For a new shop: make a Turso database, import the repo in Vercel, set `TURSO_URL`, `TURSO_TOKEN`,
`ERP_ADMIN_PASSWORD` and `ERP_MANAGER_PIN`, deploy. The trial starts on the first visit. Every shop
needs its **own** database; two sites on one database are one shop.

`vercel.json` routes everything to `api/index.py` (`from app import app`). Push to GitHub and
Vercel redeploys. The schema migrates itself on the first request after a deploy (the
`schema_version` row in `meta`).

```
python3 sync_to_turso.py --dry-run   # what would be copied into Turso, changes nothing
python3 sync_to_turso.py      # copy the local erp.db (or --source FILE) into Turso (keeps ids, only adds missing rows)
```

Local production-style run: `gunicorn wsgi:app`.

## Tests

```
python3 -m pytest             # runs every suite
python3 tests/test_fixes.py   # or one suite at a time
```

`tests/e2e/` has an optional headless-browser run of a whole sale (see its README).

Each suite works on its own throwaway database file (`tests/*.db`, gitignored). None of them
touches the real `erp.db` or Turso. `tests/shopdata.py` makes the small sample shop some of them use.

## Files

```
app.py              routes, schema + migrations, DB adapter (SQLite / libsql)
templates/          Jinja templates (_cart_panel / _inv_rows are AJAX partials)
static/style.css    the one stylesheet: tokens (light/dark), components, motion, 80mm print
static/fonts*       self-hosted Onest + IBM Plex Mono (the CSP allows same-origin fonts only)
docs/REDESIGN.md    design plan, tokens, motion, and gotchas for the front end
api/index.py        Vercel entrypoint;  wsgi.py: gunicorn entrypoint
sync_to_turso.py    local -> Turso copy
tests/              script suites + conftest.py (pytest runner)
CHANGELOG.txt       history
```
