"""Shop settings, the warranty card and the tap-to-pay payment panel (schema v10).

Run: python3 tests/test_warranty.py
"""
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_warranty.db")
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
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:300]) if extra else ""))
    if not cond:
        fails.append(label)


def q1(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        return c.execute(sql, args).fetchone()
    finally:
        c.close()


# ------------------------------------------------------------------ schema
cols = lambda t: {r[1] for r in sqlite3.connect(str(DB)).execute(f"PRAGMA table_info({t})")}
chk(q1("SELECT value FROM meta WHERE key='schema_version'")[0] == A.SCHEMA_VERSION, "schema version recorded")
chk("warranty_months" in cols("products") and "warranty_months" in cols("categories"), "warranty columns added")
chk({"sale_id", "line_key", "serial", "n_serial", "months"} <= cols("warranty_lines"), "warranty_lines table")
chk({"key", "value"} <= cols("settings"), "settings table")

conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO categories (name, warranty_months) VALUES ('GPU', 12)")
conn.execute("INSERT INTO categories (name) VALUES ('Cables')")
gpu_cat = conn.execute("SELECT id FROM categories WHERE name='GPU'").fetchone()[0]
cab_cat = conn.execute("SELECT id FROM categories WHERE name='Cables'").fetchone()[0]
conn.execute("INSERT INTO products (name, brand, model, price, qty, active, category_id) VALUES ('RTX', 'ASUS', 'Dual 4060', 900000, 10, 1, ?)", (gpu_cat,))
conn.execute("INSERT INTO products (name, price, qty, active, category_id, warranty_months) VALUES ('Fancy GPU', 2000000, 10, 1, ?, 36)", (gpu_cat,))
conn.execute("INSERT INTO products (name, price, qty, active, category_id) VALUES ('HDMI', 15000, 10, 1, ?)", (cab_cat,))
conn.execute("INSERT INTO products (name, price, qty, active) VALUES ('Sticker', 1000, 50, 1)")
conn.execute("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
conn.commit()
ID = {n: conn.execute("SELECT id FROM products WHERE name=?", (n,)).fetchone()[0] for n in ("RTX", "Fancy GPU", "HDMI", "Sticker")}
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


def post(c, url, data=None, xhr=False):
    h = {"X-CSRF-Token": "tok"}
    if xhr:
        h["X-Requested-With"] = "xhr"
    return c.post(url, data=data or {}, headers=h)


def sell(cart, sets=None, pays=None):
    c = client(cart={str(k): v for k, v in cart.items()}, sets={str(k): v for k, v in (sets or {}).items()},
               payments=pays or [{"method": "cash", "amount": 99_000_000, "note": ""}])
    r = post(c, "/pos/checkout")
    loc = r.headers.get("Location", "")
    chk(r.status_code == 302 and "/sales/" in loc, "checkout ok", (r.status_code, loc))
    return int(loc.rstrip("/").split("/")[-1])


# ------------------------------------------------------------------ settings
c = client(admin=False)
r = c.get("/settings")
chk(r.status_code in (302, 303) or "PIN" in r.get_data(as_text=True), "cashier can't open settings without the PIN", r.status_code)
c = client()
chk(c.get("/settings").status_code == 200, "admin opens settings")
r = post(c, "/settings", {"shop_name": "Test Shop", "shop_phone": "7700-1234", "shop_web": "test.mn",
                          "shop_address": "UB", "warranty_default": "3", "warranty_terms": "## Rules\n- Keep the box\nPlain line"})
chk(r.status_code == 302 and q1("SELECT value FROM settings WHERE key='shop_name'")[0] == "Test Shop", "settings saved")
r = post(c, "/settings", {"shop_name": "Broken", "warranty_default": "999"})
chk(q1("SELECT value FROM settings WHERE key='shop_name'")[0] == "Test Shop", "bad default months refused, nothing saved")
chk(A.terms_blocks("## A\n- b\n\nc") == [("h", "A"), ("li", "b"), ("p", "c")], "terms markup parsed")

# ------------------------------------------------------------------ months come from the right place
chk(A.add_months("2026-01-31", 1) == "2026-02-28" and A.add_months("2028-01-31", 1) == "2028-02-29"
    and A.add_months("2026-11-30", 14) == "2028-01-30", "add_months clamps month ends and rolls years")
sid = sell({ID["RTX"]: 1, ID["Fancy GPU"]: 1, ID["HDMI"]: 2, ID["Sticker"]: 1})
with A.app.test_request_context():
    lines = {l["name"]: l for l in A.warranty_card_lines(A.db(), A.db().execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone())}
chk(lines["RTX"]["months"] == 12, "category months used", lines["RTX"]["months"])
chk(lines["Fancy GPU"]["months"] == 36, "product override beats category")
chk(lines["HDMI"]["months"] == 3 and lines["Sticker"]["months"] == 3, "no category value -> shop default")
chk(lines["RTX"]["detail"] == "ASUS Dual 4060" and lines["HDMI"]["qty"] == 2, "brand/model and qty on the line")

text = client().get(f"/sales/{sid}/warranty").get_data(as_text=True)
chk("Баталгаат хуудас" in text and "Test Shop" in text and "Keep the box" in text, "card renders in Mongolian by default with shop + terms")
chk(text.count('name="serial_') == 4 and text.count('class="wc-sheet') == 1 and "@page { size: A4 portrait" in text,
    "four lines on one portrait sheet")
text = client().get(f"/sales/{sid}/warranty?lang=en").get_data(as_text=True)
chk("Warranty card" in text and "Valid until" in text, "card in English on request")
chk("Warranty card" in client().get(f"/sales/{sid}").get_data(as_text=True), "receipt links to the warranty card")

# saving serials and a changed period; search by serial
item = {n: k for k, n in [(r[0], r[1]) for r in sqlite3.connect(str(DB)).execute(
    "SELECT id, name FROM sale_items WHERE sale_id=?", (sid,))]}
rtx_key = f"i{item['RTX']}"
r = post(client(admin=False), f"/sales/{sid}/warranty", {f"serial_{rtx_key}": "SN-ABC-123", f"months_{rtx_key}": "24"})
chk(r.status_code == 302, "cashier can save the card", r.status_code)
row = q1("SELECT serial, months FROM warranty_lines WHERE sale_id=? AND line_key=?", (sid, rtx_key))
chk(row == ("SN-ABC-123", 24), "serial and months saved", row)
text = client().get(f"/sales/{sid}/warranty").get_data(as_text=True)
chk('value="SN-ABC-123"' in text and 'value="24"' in text, "saved values come back on the card")
r = post(client(), f"/sales/{sid}/warranty", {f"months_{rtx_key}": "500"})
chk(q1("SELECT months FROM warranty_lines WHERE sale_id=? AND line_key=?", (sid, rtx_key))[0] == 24, "bad months refused")
r = post(client(), f"/sales/{sid}/warranty", {"serial_i999999": "HACK"})
chk(q1("SELECT COUNT(*) FROM warranty_lines WHERE line_key='i999999'")[0] == 0, "unknown line keys are ignored")
r = post(client(), f"/sales/{sid}/warranty", {f"serial_{rtx_key}": "SN-ABC-123", "print": "1"})
chk("print=1" in r.headers.get("Location", ""), "Save and print reopens with print=1")
d = client().get("/sales?q=abc-123")
chk(f"SALE-{sid:05d}" in d.get_data(as_text=True), "sales search finds the serial number")

# sets split into their parts, refunds drop lines, voided sales have no card
conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO sets (name, price, active) VALUES ('Build', NULL, 1)")
set_id = conn.execute("SELECT id FROM sets WHERE name='Build'").fetchone()[0]
conn.executemany("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, ?)",
                 [(set_id, ID["RTX"], 1), (set_id, ID["HDMI"], 2)])
conn.commit(); conn.close()
sid2 = sell({}, sets={set_id: 2})
with A.app.test_request_context():
    ls = A.warranty_card_lines(A.db(), A.db().execute("SELECT * FROM sales WHERE id=?", (sid2,)).fetchone())
chk([(l["name"], l["qty"], l["months"], l["group"]) for l in ls] == [("RTX", 2, 12, "Build"), ("HDMI", 4, 3, "Build")],
    "a set becomes one line per part, qty multiplied", [(l["name"], l["qty"]) for l in ls])
chk(all("-p" in l["key"] for l in ls), "set part keys are per part")

sid3 = sell({ID["RTX"]: 1, ID["Sticker"]: 2})
sticker_item = q1("SELECT id FROM sale_items WHERE sale_id=? AND product_id=?", (sid3, ID["Sticker"]))[0]
post(client(), f"/sales/{sid3}/refund", {f"qty_{sticker_item}": "2", "method": "cash"})
with A.app.test_request_context():
    names = [l["name"] for l in A.warranty_card_lines(A.db(), A.db().execute("SELECT * FROM sales WHERE id=?", (sid3,)).fetchone())]
chk(names == ["RTX"], "fully refunded lines leave the card", names)
sid4 = sell({ID["Sticker"]: 1})
post(client(), f"/sales/{sid4}/void")
r = client().get(f"/sales/{sid4}/warranty")
chk(r.status_code == 302 and f"/sales/{sid4}" in r.headers["Location"], "voided sale has no card")

# product / category forms validate warranty months
c = client()
post(c, f"/inventory/categories/{cab_cat}/edit", {"name": "Cables", "warranty_months": "abc"})
chk(q1("SELECT warranty_months FROM categories WHERE id=?", (cab_cat,))[0] is None, "bad category months refused")
post(c, f"/inventory/categories/{cab_cat}/edit", {"name": "Cables", "warranty_months": "6"})
chk(q1("SELECT warranty_months FROM categories WHERE id=?", (cab_cat,))[0] == 6, "category months saved")
post(c, f"/inventory/categories/{cab_cat}/edit", {"name": "Cables", "warranty_months": ""})
chk(q1("SELECT warranty_months FROM categories WHERE id=?", (cab_cat,))[0] is None, "empty months = back to default")
post(c, "/inventory/categories/add", {"name": "Mice", "warranty_months": "1"})
chk(q1("SELECT warranty_months FROM categories WHERE name='Mice'")[0] == 1, "new category with months")
base = {"name": "Sticker", "price": "1000", "cost": "0", "qty": "49", "low_stock_at": "5"}
post(c, f"/inventory/{ID['Sticker']}/edit", {**base, "warranty_months": "12"})
chk(q1("SELECT warranty_months FROM products WHERE id=?", (ID["Sticker"],))[0] == 12, "product override saved")
post(c, f"/inventory/{ID['Sticker']}/edit", {**base, "warranty_months": "x"})
chk(q1("SELECT warranty_months FROM products WHERE id=?", (ID["Sticker"],))[0] == 12, "bad product months refused")
post(c, f"/inventory/{ID['Sticker']}/edit", {**base, "warranty_months": ""})
chk(q1("SELECT warranty_months FROM products WHERE id=?", (ID["Sticker"],))[0] is None, "cleared override")

# ------------------------------------------------------------------ tap-to-pay: a blank amount pays the rest
c = client(cart={str(ID["HDMI"]): 2})
d = post(c, "/pos/api/pay", {"method": "card", "amount": "10000"}, xhr=True).get_json()
chk(d["ok"] and d["balance"] == 20000, "typed amount + method = that payment", d.get("balance"))
d = post(c, "/pos/api/pay", {"method": "cash", "amount": ""}, xhr=True).get_json()
chk(d["ok"] and d["balance"] == 0 and d["lines"][-1]["amount"] == 20000 and d["can_complete"],
    "blank amount + method = pays exactly what is left", d.get("lines"))
d = post(c, "/pos/api/pay", {"method": "cash", "amount": ""}, xhr=True).get_json()
chk(not d["ok"], "nothing left -> a blank tap is refused, not a 0 payment")
c = client(cart={str(ID["HDMI"]): 1})
r = post(c, "/pos/pay", {"method": "bank", "amount": ""})
with c.session_transaction() as s:
    chk(s["payments"] == [{"method": "bank", "amount": 15000, "note": ""}], "no-JS form: blank amount pays the rest", s["payments"])
d = post(client(cart={str(ID["HDMI"]): 1}), "/pos/api/pay", {"method": "leasing", "amount": ""}, xhr=True).get_json()
chk(not d["ok"] and "note" in d["error"], "leasing still needs its note")
html = client(cart={str(ID["HDMI"]): 1}).get("/pos").get_data(as_text=True)
chk('class="paysheet"' in html and html.count('class="ps-method"') == 5 and "Add payment" not in html,
    "panel has one button per method and no Add payment button")

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
