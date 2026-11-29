"""Refunds (partial and full), whole-tögrög money, and the REAL -> INTEGER migration.

Run: python3 tests/test_refunds.py
"""
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_refunds.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
LEGACY = HERE / "test_refunds_legacy.db"
for f in (DB, LEGACY):
    if f.exists():
        f.unlink()

import app as A                                    # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:200]) if extra else ""))
    if not cond:
        fails.append(label)


def q1(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        return c.execute(sql, args).fetchone()
    finally:
        c.close()


conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO products (name, price, qty, active) VALUES ('Mug', 15000, 10, 1)")
conn.execute("INSERT INTO products (name, price, qty, active) VALUES ('Tea', 7000, 10, 1)")
conn.execute("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
conn.commit()
MUG = conn.execute("SELECT id FROM products WHERE name='Mug'").fetchone()[0]
TEA = conn.execute("SELECT id FROM products WHERE name='Tea'").fetchone()[0]
ADMIN = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
CASH = conn.execute("SELECT id FROM users WHERE username='cash'").fetchone()[0]
conn.close()


def client(admin=True, **sess):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN if admin else CASH, cart={}, sets={}, payments=[])
        if admin:
            s["admin_until"] = time.time() + 600
        s.update(sess)
    return c


def post(c, url, data=None):
    return c.post(url, data=data or {}, headers={"X-CSRF-Token": "tok"})


def sell(cart, pays, vat=False):
    c = client(cart={str(k): v for k, v in cart.items()}, payments=pays, vat=vat)
    r = post(c, "/pos/checkout")
    chk(r.status_code == 302 and "/sales/" in r.headers.get("Location", ""), "checkout ok", r.status_code)
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


def lines(sid):
    c = sqlite3.connect(str(DB))
    try:
        return {r[1]: r[0] for r in c.execute("SELECT id, product_id FROM sale_items WHERE sale_id=?", (sid,))}
    finally:
        c.close()


# ------------------------------------------------------- whole-tögrög money
sid = sell({MUG: 2, TEA: 1}, [{"method": "cash", "amount": 40000, "note": ""}])
row = q1("SELECT total, typeof(total), paid, change FROM sales WHERE id=?", (sid,))
chk(tuple(row) == (37000, "integer", 40000, 3000), "sale totals are stored as integers", tuple(row))

# -------------------------------------------------- partial refund + restock
li = lines(sid)
r = post(client(), f"/sales/{sid}/refund", {f"qty_{li[MUG]}": "1", "method": "cash", "restock": "1",
                                            "reason": "chipped"})
chk(r.status_code == 302, "partial refund redirects", r.status_code)
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0] == 15000, "partial refund = one mug")
chk(q1("SELECT qty FROM products WHERE id=?", (MUG,))[0] == 9, "refunded mug is back on the shelf")
chk(q1("SELECT reason FROM inventory_logs WHERE product_id=? ORDER BY id DESC", (MUG,))[0] == "refund",
    "restock is in the stock log")

# ------------------------------------------------------- over-refund refused
r = post(client(), f"/sales/{sid}/refund", {f"qty_{li[MUG]}": "2", "method": "cash", "restock": "1"})
chk(r.status_code == 400 and q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0] == 15000,
    "cannot return more than is left on the line", r.status_code)

# ----------------------------------------------------- void blocked after one
post(client(), f"/sales/{sid}/void")
chk(q1("SELECT voided_at FROM sales WHERE id=?", (sid,))[0] is None, "a refunded sale cannot be voided")

# ----------------------------------------------- full refund, no restock
r = post(client(), f"/sales/{sid}/refund", {"all": "1", "method": "cash"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0] == 37000, "refund everything = the whole sale")
chk(q1("SELECT qty FROM products WHERE id=?", (TEA,))[0] == 9, "no restock when the box is unticked")
r = client().get(f"/sales/{sid}/refund")
chk(r.status_code == 302, "nothing left to refund sends you back")

# ------------------------------------------------------ net sales total
d = client().get("/sales?format=json").get_json()
chk(d["total"] == 0 and d["rows"][0]["fully_refunded"], "sales total is net of refunds", d["total"])

# ------------------------------------------------ VAT share + exact remainder
sid2 = sell({TEA: 3}, [{"method": "cash", "amount": 23100, "note": ""}], vat=True)
chk(q1("SELECT total, vat_amount FROM sales WHERE id=?", (sid2,))[:] == (23100, 2100), "VAT sale totals")
li2 = lines(sid2)
post(client(), f"/sales/{sid2}/refund", {f"qty_{li2[TEA]}": "1", "method": "cash", "restock": "1"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid2,))[0] == 7700, "one tea back = price + its VAT share")
post(client(), f"/sales/{sid2}/refund", {"all": "1", "method": "cash", "restock": "1"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid2,))[0] == 23100, "refunds add up to exactly the sale")

# ------------------------------------------------- surcharge is not refunded
c = sqlite3.connect(str(DB))
c.execute("UPDATE payment_methods SET commission_percent=2, commission_mode='SURCHARGE' WHERE key='card'")
c.commit(); c.close()
sid3 = sell({MUG: 1}, [{"method": "card", "amount": 15000, "note": ""}])
chk(q1("SELECT total FROM sales WHERE id=?", (sid3,))[0] == 15300, "card sale carries the 2% surcharge")
post(client(), f"/sales/{sid3}/refund", {"all": "1", "method": "card", "restock": "1"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid3,))[0] == 15000, "the surcharge stays with the shop")

# ------------------------------------------------------ cashier needs the PIN
sid4 = sell({MUG: 1}, [{"method": "cash", "amount": 15000, "note": ""}])
r = post(client(admin=False), f"/sales/{sid4}/refund", {"all": "1", "method": "cash"})
chk(r.status_code == 401 and not q1("SELECT refunded FROM sales WHERE id=?", (sid4,))[0],
    "a cashier cannot refund without the manager PIN", r.status_code)
r = client().get(f"/sales/{sid4}")
chk(b"Refund" in r.data and r.status_code == 200, "receipt offers a refund")

# --------------------------------------------------- REAL -> INTEGER migration
lc = sqlite3.connect(str(LEGACY))
lc.executescript("""
CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, sku TEXT UNIQUE, name TEXT NOT NULL,
  cost REAL NOT NULL DEFAULT 0, price REAL NOT NULL DEFAULT 0, qty INTEGER NOT NULL DEFAULT 0);
CREATE TABLE sales (id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL UNIQUE, total REAL NOT NULL,
  item_count INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT '');
CREATE TABLE payments (id INTEGER PRIMARY KEY AUTOINCREMENT,
  sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE, method TEXT NOT NULL, amount REAL NOT NULL);
CREATE TABLE sale_items (id INTEGER PRIMARY KEY AUTOINCREMENT,
  sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
  product_id INTEGER REFERENCES products(id) ON DELETE SET NULL, name TEXT NOT NULL,
  price REAL NOT NULL, qty INTEGER NOT NULL, line_total REAL NOT NULL);
CREATE TABLE shifts (id INTEGER PRIMARY KEY AUTOINCREMENT, opening_float REAL);
INSERT INTO products (name, price, cost, qty) VALUES ('Old', 1900000.0, 12.5, 3);
INSERT INTO sales (ref, total, item_count) VALUES ('SALE-00001', 1900000.0, 1);
INSERT INTO payments (sale_id, method, amount) VALUES (1, 'cash', 1900000.0);
INSERT INTO sale_items (sale_id, product_id, name, price, qty, line_total) VALUES (1, 1, 'Old', 1900000.0, 1, 1900000.0);
""")
lc.commit(); lc.close()
os.environ["ERP_DB"] = str(LEGACY)
A.DB_PATH = LEGACY
A.init_db()
lc = sqlite3.connect(str(LEGACY))
chk(lc.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 1
    and lc.execute("SELECT COUNT(*) FROM sale_items").fetchone()[0] == 1,
    "migration keeps child rows (no cascade delete)")
chk(lc.execute("SELECT price, typeof(price), cost FROM products").fetchone() == (1900000, "integer", 13),
    "migration turns REAL money into integers (12.5 -> 13)")
chk(lc.execute("SELECT typeof(total) FROM sales").fetchone()[0] == "integer", "sales.total is an integer")
chk(lc.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == A.SCHEMA_VERSION,
    "schema version recorded after migration")
chk(lc.execute("SELECT name FROM sqlite_master WHERE name='shifts'").fetchone() is None,
    "the empty shifts table is gone")
chk(lc.execute("PRAGMA foreign_key_check").fetchall() == [], "foreign keys intact")
lc.close()

for f in (DB, LEGACY):
    if f.exists():
        f.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
