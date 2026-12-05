"""Per-line money discounts at the till (any cashier), and how they show afterwards.

Run: python3 tests/test_discounts.py
"""
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_discounts.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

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


def run(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


with A.app.app_context():
    A.init_db()
run("INSERT INTO products (name, price, qty, active, n_search) VALUES ('Mug', 10000, 50, 1, 'mug')")
run("INSERT INTO products (name, price, qty, active, n_search) VALUES ('Tea', 7000, 50, 1, 'tea')")
run("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
run("INSERT INTO stalls (name, created_at) VALUES ('Лангуу 1', '2026-12-04')")
MUG = q1("SELECT id FROM products WHERE name='Mug'")[0]
TEA = q1("SELECT id FROM products WHERE name='Tea'")[0]
ADMIN = q1("SELECT id FROM users WHERE username='admin'")[0]
CASH = q1("SELECT id FROM users WHERE username='cash'")[0]
STALL = q1("SELECT id FROM stalls")[0]


def client(admin=False, **sess):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN if admin else CASH, cart={}, sets={}, payments=[])
        if admin:
            s["admin_until"] = time.time() + 600
        s.update(sess)
    return c


def post(c, url, data=None):
    return c.post(url, data=data or {}, headers={"X-CSRF-Token": "tok"})


def disc_of(c):
    """{line: amount entered} - the session stores [amount, qty when entered]."""
    with c.session_transaction() as s:
        return {k: (v[0] if isinstance(v, list) else v) for k, v in (s.get("disc") or {}).items()}


def checkout(c, amount):
    with c.session_transaction() as s:
        s["payments"] = [{"method": "cash", "amount": amount, "note": ""}]
    r = post(c, "/pos/checkout")
    chk(r.status_code == 302 and "/sales/" in r.headers.get("Location", ""), "checkout ok",
        (r.status_code, r.headers.get("Location")))
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


chk(int(A.SCHEMA_VERSION) >= 12, "schema version 12 or later")
cols = {r[1] for r in sqlite3.connect(str(DB)).execute("PRAGMA table_info(sale_items)")}
chk("discount" in cols, "sale_items has discount")
cols = {r[1] for r in sqlite3.connect(str(DB)).execute("PRAGMA table_info(sales)")}
chk("discount" in cols, "sales has discount")

# ---------------------------------------------------------------- set, refuse, clear
c = client(cart={str(MUG): 3, str(TEA): 1})
r = post(c, f"/pos/disc/p/{MUG}", {"amount": "20,000"})
chk(r.status_code == 302 and disc_of(c) == {f"p{MUG}": 20000}, "cashier sets 20,000 off the Mug line", disc_of(c))
html = c.get("/pos").get_data(as_text=True)
chk("−20,000₮" in html, "cart shows the discount under the line")
chk('id="cart-total">17,000₮' in html, "cart total = 30,000 - 20,000 + 7,000", html.split('id="cart-total">')[1][:20])
for bad in ("30001", "-5", "abc"):
    post(c, f"/pos/disc/p/{MUG}", {"amount": bad})
chk(disc_of(c) == {f"p{MUG}": 20000}, "discount above the line, negative or junk is refused")
post(c, f"/pos/disc/p/{TEA}", {"amount": "7000"})
post(c, f"/pos/disc/p/{TEA}", {"amount": "0"})
chk(f"p{TEA}" not in disc_of(c), "0 clears a line's discount")
post(c, f"/pos/disc/p/9999", {"amount": "100"})
chk("p9999" not in disc_of(c), "cannot discount a line that is not in the cart")

# ------------------------------------------- lowering the quantity shrinks the discount
with c.session_transaction() as s:
    chk(s["disc"][f"p{MUG}"] == [20000, 3], "the session remembers the quantity the discount was given for")
post(c, f"/pos/dec/{MUG}")
post(c, f"/pos/dec/{MUG}")
html = c.get("/pos").get_data(as_text=True)
chk('id="cart-total">10,333₮' in html, "20,000 off 3 mugs, 2 put back -> 6,667 off the one left (not a free mug)",
    html.split('id="cart-total">')[1][:20])
post(c, f"/pos/add/{MUG}")
post(c, f"/pos/add/{MUG}")
post(c, f"/pos/add/{MUG}")
html = c.get("/pos").get_data(as_text=True)
chk('id="cart-total">27,000₮' in html, "raising the quantity never grows the discount past what was entered",
    html.split('id="cart-total">')[1][:20])
c2 = client(cart={str(MUG): 2})
post(c2, f"/pos/disc/p/{MUG}", {"amount": "10000"})
post(c2, f"/pos/dec/{MUG}")
with c2.session_transaction() as s:
    s["payments"] = [{"method": "cash", "amount": 5000, "note": ""}]
r = post(c2, "/pos/checkout")
sid_dec = int(r.headers["Location"].rstrip("/").split("/")[-1])
chk(q1("SELECT line_total, discount FROM sale_items WHERE sale_id=?", (sid_dec,))[:] == (5000, 5000),
    "reviewer case: 10,000 off 2 mugs, one put back -> the mug sells for 5,000, not 0")
post(c, f"/pos/remove/{MUG}")
chk(f"p{MUG}" not in disc_of(c), "removing the line drops its discount")

# ------------------------------------------------------------------- checkout
c = client(cart={str(MUG): 3, str(TEA): 1})
post(c, f"/pos/disc/p/{MUG}", {"amount": "20000"})
sid = checkout(c, 17000)
chk(q1("SELECT total, paid, discount FROM sales WHERE id=?", (sid,))[:] == (17000, 17000, 20000),
    "sale total is after discount; sale remembers the discount")
chk(q1("SELECT price, qty, line_total, discount FROM sale_items WHERE sale_id=? AND product_id=?", (sid, MUG))[:]
    == (10000, 3, 10000, 20000), "line keeps price, qty, net line total and its discount")
chk(disc_of(c) == {}, "discounts cleared after the sale")
html = client(admin=True).get(f"/sales/{sid}").get_data(as_text=True)
chk("−20,000₮" in html, "receipt shows the discount")

# VAT is worked out on the discounted goods
c = client(cart={str(MUG): 2}, vat=True)
post(c, f"/pos/disc/p/{MUG}", {"amount": "5000"})
sid_vat = checkout(c, 16500)
chk(q1("SELECT total, vat_amount FROM sales WHERE id=?", (sid_vat,))[:] == (16500, 1500), "VAT on the discounted goods")

# ------------------------------------------------------------------ refunds
mug_line = q1("SELECT id FROM sale_items WHERE sale_id=? AND product_id=?", (sid, MUG))[0]
post(client(admin=True), f"/sales/{sid}/refund", {f"qty_{mug_line}": "1", "method": "cash", "restock": "1"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0] == 3333, "one of three discounted mugs refunds 10,000/3",
    q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0])
post(client(admin=True), f"/sales/{sid}/refund", {"all": "1", "method": "cash", "restock": "1"})
chk(q1("SELECT refunded FROM sales WHERE id=?", (sid,))[0] == 17000, "refunds add up to exactly what was paid")

# ------------------------------------------------------------------ sales list
d = client(admin=True).get("/sales?format=json").get_json()
by_id = {row["id"]: row for row in d["rows"]}
chk(by_id[sid]["discount"] == 20000 and by_id[sid_vat]["discount"] == 5000, "sales JSON carries the discount")
plain = checkout(client(cart={str(TEA): 1}), 7000)
html = client(admin=True).get("/sales").get_data(as_text=True)
chk("disc-badge" in html, "sales list marks discounted sales")
d = client(admin=True).get("/sales?format=json&disc=1").get_json()
ids = {row["id"] for row in d["rows"]}
chk(sid in ids and sid_vat in ids and plain not in ids, "sales list can show only discounted sales", ids)
d = client(admin=True).get("/sales?format=json&disc=1&q=tea").get_json()
ids = {row["id"] for row in d["rows"]}
chk(plain not in ids and sid in ids, "the Discounted filter still applies while searching", ids)

# ---------------------------------------------------------- hold / resume keeps it
c = client(cart={str(MUG): 2})
post(c, f"/pos/disc/p/{MUG}", {"amount": "3000"})
post(c, "/pos/hold", {"label": "later"})
chk(disc_of(c) == {}, "holding the cart clears the till's discounts")
hid = q1("SELECT id FROM held_carts WHERE label='later'")[0]
post(c, f"/pos/hold/{hid}/resume")
chk(disc_of(c) == {f"p{MUG}": 3000}, "resuming the held cart brings the discount back", disc_of(c))

# ------------------------------------------------------------- sets take one too
run("INSERT INTO sets (name, price, active) VALUES ('Combo', 15000, 1)")
SET = q1("SELECT id FROM sets WHERE name='Combo'")[0]
run("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, 1), (?, ?, 1)", (SET, MUG, SET, TEA))
c = client(sets={str(SET): 2})
post(c, f"/pos/disc/s/{SET}", {"amount": "4000"})
sid_set = checkout(c, 26000)
chk(q1("SELECT line_total, discount FROM sale_items WHERE sale_id=? AND set_id=?", (sid_set, SET))[:] == (26000, 4000),
    "a set line takes a discount too")

# ------------------------------------------------- lending starts from the net price
c = client(cart={str(MUG): 2})
post(c, f"/pos/disc/p/{MUG}", {"amount": "4000"})
html = c.get("/pos").get_data(as_text=True)
chk(f'name="price_p{MUG}"' in html and 'value="8000"' in html.split(f'name="price_p{MUG}"')[1][:200],
    "lend panel starts from the discounted unit price")
post(c, f"/pos/add/{MUG}")
post(c, f"/pos/disc/p/{MUG}", {"amount": "10000"})
html = c.get("/pos").get_data(as_text=True)
chk('value="6666"' in html.split(f'name="price_p{MUG}"')[1][:200],
    "lend price rounds down: 30,000 - 10,000 over 3 -> 6,666, never more than the cart showed")

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
