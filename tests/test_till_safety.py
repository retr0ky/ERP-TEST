"""Bugs found in the 2026-12-24 review: held carts, stale product forms, deleted cart lines,
purging, sets after they were sold, the PIN prompt, scanned barcodes in number boxes.

Run: python3 tests/test_till_safety.py
"""
import os
import pathlib
import re
import sqlite3
import sys

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = os.environ["TURSO_DATABASE_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_till_safety.db")
os.environ["ERP_ADMIN_PASSWORD"] = "adminpass"
os.environ["ERP_MANAGER_PIN"] = "4321pin"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

from werkzeug.datastructures import MultiDict       # noqa: E402

import app as A                                     # noqa: E402
import importer                                     # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:200]) if extra != "" else ""))
    if not cond:
        fails.append(label)


def q(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        rows = c.execute(sql, args).fetchall()
        c.commit()
        return rows
    finally:
        c.close()


def add(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        rid = c.execute(sql, args).lastrowid
        c.commit()
        return rid
    finally:
        c.close()


def product(name, price=1000, qty=10):
    return add("INSERT INTO products (name, price, qty, active, n_search) VALUES (?, ?, ?, 1, ?)",
               (name, price, qty, name.casefold()))


def a_set(name, price, parts):
    sid = add("INSERT INTO sets (name, price) VALUES (?, ?)", (name, price))
    for pid, n in parts:
        add("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, ?)", (sid, pid, n))
    return sid


def stock(pid):
    return q("SELECT qty FROM products WHERE id = ?", (pid,))[0][0]


def client(user="admin", password="adminpass"):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "tok"
    c.post("/login", data={"username": user, "password": password, "csrf": "tok"})
    return c


def post(c, url, data=None, **headers):
    with c.session_transaction() as s:
        token = s.get("csrf", "tok")
    return c.post(url, data=MultiDict(list(MultiDict(data or {}).items(multi=True)) + [("csrf", token)]), headers=headers)


def sess(c):
    with c.session_transaction() as s:
        return dict(s)


def sell(c):
    post(c, "/pos/pay", {"method": "cash", "amount": ""})
    r = post(c, "/pos/checkout")
    m = re.search(r"/sales/(\d+)$", r.headers.get("Location") or "")
    return int(m.group(1)) if m else None


add("INSERT INTO users (username, pass_hash, role) VALUES ('bat', ?, 'cashier')", (A.generate_password_hash("batpass"),))

# ------------------------------------------------------------------ several taps in one request
p1, p2 = product("Mouse", 50000), product("Keyboard", 80000)
c = client()
r = post(c, "/pos/add", MultiDict([("pid", p1), ("pid", p2), ("pid", p1), ("pid", "999999"), ("pid", "junk")]), **{"X-FX": "1"})
chk(sess(c)["cart"] == {str(p1): 2, str(p2): 1}, "quick taps sent together are each counted", sess(c)["cart"])
chk("Product not found." in r.get_data(as_text=True), "a tap on a product that is gone is reported, the rest still count")

# ------------------------------------------------------------------ held carts
c = client()
post(c, f"/pos/add/{p1}")
post(c, "/pos/customer", {"customer_phone": "99112233", "customer_note": "Болд"})
post(c, "/pos/vat", {"vat": "1"})
post(c, "/pos/hold", {"label": "Bold"})
post(c, f"/pos/add/{p2}")
sid = sell(c)
chk(q("SELECT total, vat_amount, customer_phone, customer_note FROM sales WHERE id = ?", (sid,))[0] == (80000, 0, None, None),
    "the next customer does not get the held customer's phone, note or VAT")
post(c, "/pos/hold/%d/resume" % q("SELECT MAX(id) FROM held_carts")[0][0])
s = sess(c)
chk(s["customer"] == {"phone": "99112233", "note": "Болд"} and s["vat"] is True and s["cart"] == {str(p1): 1},
    "resuming brings back the customer and VAT with the cart", {k: s.get(k) for k in ("customer", "vat", "cart")})
post(c, "/pos/clear")
chk(not sess(c)["customer"] and not sess(c)["vat"], "Clear leaves no customer or VAT behind")
old = add("INSERT INTO held_carts (label, data) VALUES ('old', ?)", ('{"v": 1, "cart": {"%d": 2}, "sets": {}, "payments": []}' % p1,))
post(c, f"/pos/hold/{old}/resume")
chk(sess(c)["cart"] == {str(p1): 2} and sess(c)["vat"] is False, "a cart held before this change still resumes")

# ------------------------------------------------------------------ product form
p = product("Monitor", 500000, 10)
q("UPDATE products SET low_stock_at = 0 WHERE id = ?", (p,))
c = client()
html = c.get(f"/inventory/{p}/edit").get_data(as_text=True)
form = {k: v for k, v in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', html) if k != "csrf"}
chk(form["low_stock_at"] == "0", "a reorder level of 0 is shown as 0", form["low_stock_at"])
till = client()
for _ in range(3):
    post(till, f"/pos/add/{p}")
sell(till)
post(c, f"/inventory/{p}/edit", dict(form, price="520000"))
chk(stock(p) == 7, "saving a new price does not undo sales made while the form was open", stock(p))
chk(q("SELECT price, low_stock_at FROM products WHERE id = ?", (p,))[0] == (520000, 0), "the edited fields are saved")
post(c, f"/inventory/{p}/edit", dict(form, qty="12"))
chk(stock(p) == 9, "10 changed to 12 on the form adds 2 to the stock as it is now", stock(p))
chk(q("SELECT old_qty, new_qty, delta FROM inventory_logs WHERE product_id = ? ORDER BY id DESC LIMIT 1", (p,))[0] == (7, 9, 2),
    "and is logged as +2")
r = post(c, f"/inventory/{p}/edit", dict(form, qty="0"))
chk(stock(p) == 9 and r.status_code == 200, "an edit that would push stock below zero is refused", stock(p))
r = post(c, f"/inventory/{p}/edit", dict(form, category_id="99999"))
chk("category or supplier was deleted" in r.get_data(as_text=True), "a deleted category is not reported as a duplicate SKU")

# ------------------------------------------------------------------ deleted while in the cart
a, b = product("SSD", 200000), product("Case", 100000)
c = client()
post(c, "/pos/add", MultiDict([("pid", a), ("pid", b)]))
post(c, "/pos/pay", {"method": "bank", "amount": ""})
q("UPDATE products SET active = 0 WHERE id = ?", (a,))
r = post(c, "/pos/checkout", **{"X-FX": "1"})
chk("SSD" in r.get_data(as_text=True) and stock(b) == 10 and sess(c)["cart"] == {str(b): 1},
    "a cart line deleted meanwhile stops the sale once and is named")

# ------------------------------------------------------------------ purge
stall = add("INSERT INTO stalls (name) VALUES ('Stall A')")
A._STALL_CACHE["rows"] = None
p = product("Headset", 90000, 5)
c = client()
post(c, f"/pos/add/{p}")
lid = int(post(c, "/pos/lend", {"stall_id": stall}).headers["Location"].rsplit("/", 1)[1])
post(c, f"/inventory/{p}/delete")
post(c, f"/inventory/{p}/purge")
chk(q("SELECT COUNT(*) FROM products WHERE id = ?", (p,))[0][0] == 1, "a product out on an open loan cannot be purged")
post(c, f"/loans/{lid}/cancel")
post(c, f"/inventory/{p}/purge")
chk(q("SELECT COUNT(*) FROM products WHERE id = ?", (p,))[0][0] == 0, "it can once the loan is settled")
p = product("Fan")
sid = a_set("Never sold", None, [(p, 1)])
post(c, f"/inventory/sets/{sid}/delete")
post(c, f"/inventory/{p}/delete")
post(c, f"/inventory/{p}/purge")
chk(q("SELECT COUNT(*) FROM products WHERE id = ?", (p,))[0][0] == 0, "a deleted set that never sold does not block purging")

# ------------------------------------------------------------------ sets
x, y, z = product("i5", 700000), product("RTX 4060", 1200000), product("RTX 5060", 1500000)
st = a_set("Gaming PC", 1800000, [(x, 1), (y, 1)])
c = client()
post(c, f"/pos/add/set/{st}/items")
chk(sess(c)["sets"] == {str(st): 1} and not sess(c)["cart"], "a set with its own price is one line at that price")
sale = sell(c)
chk(q("SELECT total FROM sales WHERE id = ?", (sale,))[0][0] == 1800000, "and is charged that price")
c2 = client()
post(c2, f"/pos/add/set/{st}/items")
loan = int(post(c2, "/pos/lend", {"stall_id": stall}).headers["Location"].rsplit("/", 1)[1])
new_parts = MultiDict([("name", "Gaming PC"), ("price", "1900000"), ("component_id", x), ("component_qty", 1),
                       ("component_id", z), ("component_qty", 1)])
post(c, f"/inventory/sets/{st}/edit", new_parts)
card = c.get(f"/sales/{sale}/warranty").get_data(as_text=True)
chk("RTX 4060" in card and "RTX 5060" not in card, "changing a set's parts leaves old warranty cards alone")
post(c, f"/sales/{sale}/refund", {"all": "1", "method": "cash", "restock": "1"})
post(c, f"/loans/{loan}/cancel")
chk((stock(x), stock(y), stock(z)) == (10, 10, 10), "a refund and a loan return put back the parts that left", (stock(x), stock(y), stock(z)))
chk(q("SELECT COUNT(*) FROM sets WHERE active = 1 AND name = 'Gaming PC'")[0][0] == 1
    and q("SELECT product_id FROM set_products WHERE set_id = ? ORDER BY product_id", (st,)) == [(x,), (z,)],
    "the set on the shelf keeps its id and has the new parts")
n = q("SELECT COUNT(*) FROM sets")[0][0]
post(c, f"/inventory/sets/{st}/edit", new_parts)
chk(q("SELECT COUNT(*) FROM sets")[0][0] == n, "saving a set without changing its parts makes no copy")

# ------------------------------------------------------------------ PIN prompt
c = client("bat", "batpass")
data = MultiDict([("name", "PC"), ("price", ""), ("component_id", x), ("component_qty", 1), ("component_id", y),
                  ("component_qty", 1), ("component_id", z), ("component_qty", 2)])
html = post(c, "/inventory/sets/new", data).get_data(as_text=True)
hidden = [f for f in re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', html) if f[0] != "csrf"]
post(c, "/inventory/sets/new", MultiDict(hidden + [("admin_pin", "4321pin")]))
chk(q("SELECT product_id, sp.qty FROM set_products sp JOIN sets s ON s.id = sp.set_id WHERE s.name = 'PC' ORDER BY product_id")
    == [(x, 1), (y, 1), (z, 2)], "typing the manager PIN keeps every part of the set being saved")

# ------------------------------------------------------------------ number boxes, log search, logged out
c = client()
post(c, f"/pos/add/{p1}")
r = post(c, "/pos/api/pay", {"method": "cash", "amount": "8801234567890"}).get_json()
chk(not r["ok"] and "barcode" in r["error"], "a barcode scanned into the amount box is refused", r.get("error"))
post(c, f"/inventory/{p1}/adjust", {"direction": "in", "qty": "8801234567890"})
chk(stock(p1) < 1000, "and into the stock box too", stock(p1))
codes = [post(c, "/inventory/new", {"name": "X", "price": "9" * 20}).status_code,
         post(c, "/inventory/categories/add", {"name": "Q", "warranty_months": "²"}).status_code,
         c.post("/pos/clear", data={"csrf": "ж"}).status_code]
chk(max(codes) < 500, "odd input gets a message, not a crash", codes)
p = product("Монитор Samsung")
post(c, f"/inventory/{p}/adjust", {"direction": "in", "qty": "1"})
chk("Монитор Samsung" in c.get("/logs?q=монитор").get_data(as_text=True), "the stock log search ignores case in Cyrillic")
r = A.app.test_client().post(f"/pos/add/{p}", headers={"X-FX": "1"})
chk(r.status_code == 401 and "logged out" in r.get_json()["error"], "a tap after logging out says so")
html = client().get("/pos").get_data(as_text=True)
chk("inTurn(" in html and "pos/add" in html, "the till sends its requests one at a time (see tests/e2e/fast_taps.py)")

# ------------------------------------------------------------------ importer
have = [dict(id=1, name="RTX 5060", sku="A1", barcode=None, qty=4, price=1500000, cost=1, active=1),
        dict(id=2, name="Mouse G102", sku=None, barcode=None, qty=0, price=1, cost=1, active=0),
        dict(id=3, name="Mouse G102", sku=None, barcode=None, qty=9, price=60000, cost=1, active=1)]
plan = lambda rows, m: importer.plan(rows, 0, m, have)["rows"]
out = plan([["SKU", "Name", "Price"], ["A1", "RTX 5060", 1500000], ["B2", "RTX 5060", 1700000]], {0: "sku", 1: "name", 2: "price"})
chk([r["status"] for r in out] == ["same", "new"], "import: the same name under another code is another product", [r["status"] for r in out])
out = plan([["Name", "Qty"], ["Mouse G102", 12]], {0: "name", 1: "qty"})
chk(out[0]["id"] == 3, "import: a live product wins over a deleted one with the same name", out[0]["id"])
out = plan([["Name", "Price"], ["Grandstream GXP1610", 150000], ["Grand total", 150000], ["Нийт дүн", 1]], {0: "name", 1: "price"})
chk([r["status"] for r in out] == ["new", "blank", "blank"], "import: Grandstream phones are not a grand total", [r["status"] for r in out])

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
