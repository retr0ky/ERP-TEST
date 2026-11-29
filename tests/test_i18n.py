"""Mongolian translation, and the fixes from the 2026-11-30 review.

Run: python3 tests/test_i18n.py
"""
import glob
import json
import os
import pathlib
import re
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_i18n.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

import app as A                                    # noqa: E402
from translations import MN, MN_PATTERNS          # noqa: E402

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


# ------------------------------------------------------------ dictionary health
ph = lambda s: sorted(re.findall(r"\{(\w+)\}", s))
bad = [k for k, v in MN_PATTERNS.items() if ph(k) != ph(v)]
chk(not bad, "every pattern keeps the same {placeholders} in Mongolian", bad)
chk(not [k for k, v in MN.items() if not v.strip()], "no empty translations")
shadowed = []
for k, v in MN_PATTERNS.items():
    sample = {name: f"V{i}" for i, name in enumerate(ph(k))}
    if A.to_mn(k.format(**sample)) != v.format(**sample):
        shadowed.append(k)
chk(not shadowed, "each pattern resolves to its own translation (none shadowed by another)", shadowed)

literals = set()
for f in glob.glob(str(HERE.parent / "templates" / "*.html")):
    src = open(f).read()
    for m in re.finditer(r"""\b[_c]\(\s*(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")""", src):
        literals.add(m.group(1) if m.group(1) is not None else m.group(2))
src = open(HERE.parent / "app.py").read()
for m in re.finditer(r"""\btr\(\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')""", src):
    literals.add(m.group(1) or m.group(2))
literals -= {"ERP"}
missing = sorted(t for t in literals if t not in MN and t not in MN_PATTERNS)
chk(not missing, f"all {len(literals)} wrapped strings have a Mongolian entry", missing)

# ------------------------------------------------------------ fixtures
conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO categories (name) VALUES ('Fans')")
conn.execute("INSERT INTO products (name, price, qty, active, category_id) VALUES ('Fan', 15000, 5, 1, 1)")
conn.execute("INSERT INTO products (name, price, qty, active) VALUES ('Cable', 5000, 5, 1)")
conn.commit()
ADMIN = conn.execute("SELECT id FROM users WHERE username='admin'").fetchone()[0]
FAN = conn.execute("SELECT id FROM products WHERE name='Fan'").fetchone()[0]
CABLE = conn.execute("SELECT id FROM products WHERE name='Cable'").fetchone()[0]
conn.close()


def client(lang=None, **sess):
    c = A.app.test_client()
    if lang:
        c.set_cookie(A.LANG_COOKIE, lang)
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN, cart={}, sets={}, payments=[],
                 admin_until=time.time() + 600)
        s.update(sess)
    return c


def post(c, url, data=None, **kw):
    return c.post(url, data=data or {}, headers={"X-CSRF-Token": "tok", **kw.pop("headers", {})}, **kw)


# ------------------------------------------------------------ switching
c = A.app.test_client()
r = c.get("/lang/mn?next=/login")
chk(r.status_code == 302 and r.headers["Location"].endswith("/login"), "/lang/mn works logged out")
chk("erp-lang=mn" in r.headers.get("Set-Cookie", ""), "language is kept in a cookie")
r = c.get("/lang/mn?next=https://evil.example")
chk("evil" not in r.headers["Location"], "/lang never redirects off-site")
html = c.get("/login").get_data(as_text=True)
chk("Касст нэвтрэх" in html and 'lang="mn"' in html, "login page in Mongolian")
c.get("/lang/xx")
chk("Касст нэвтрэх" in c.get("/login").get_data(as_text=True), "an unknown code keeps the current language")

# ------------------------------------------------------------ pages in Mongolian
mn = client("mn")
for url, must in [("/pos", ["Ангилал", "Бараа хайх", "Борлуулах", "Монгол"]),
                  ("/pos?cat=1", ["үлдсэн"]),
                  ("/inventory", ["Агуулах", "Бараа нэмэх"]),
                  ("/inventory?tab=sets", ["Багц"]),
                  ("/inventory?tab=categories", ["Ангилал нэмэх"]),
                  ("/sales", ["Борлуулалт"]),
                  ("/logs", ["Үлдэгдлийн түүх"]),
                  ("/accounts", ["Хэрэглэгчид", "админ"]),
                  ("/inventory/new", ["Шинэ бараа"]),
                  ("/inventory/sets/new", ["Багц үүсгэх"])]:
    r = mn.get(url)
    text = r.get_data(as_text=True)
    chk(r.status_code == 200 and all(m in text for m in must), f"{url} renders in Mongolian",
        (r.status_code, [m for m in must if m not in text]))
en = client("en")
chk("Search or scan a product" in en.get("/pos").get_data(as_text=True), "English still default")

# a sale, its flash, the receipt and a refund page in Mongolian
mn = client("mn", cart={str(FAN): 1}, payments=[{"method": "cash", "amount": 20000, "note": ""}])
r = post(mn, "/pos/checkout")
sid = int(r.headers["Location"].rstrip("/").split("/")[-1])
text = mn.get(f"/sales/{sid}").get_data(as_text=True)
chk("борлуулалт бүртгэгдлээ" in text and "Баярлалаа" in text and "Бэлэн мөнгө" in text,
    "sale flash + receipt + payment method translated")
text = mn.get(f"/sales/{sid}/refund").get_data(as_text=True)
chk("Сонгосныг буцаах" in text and "Бүгдийг буцаах" in text, "refund page translated")
r = post(mn, f"/sales/{sid}/refund", {"all": "1", "method": "cash", "restock": "1"})
text = mn.get(f"/sales/{sid}").get_data(as_text=True)
chk("буцаалаа (Бэлэн мөнгө)" in text, "refund flash translated, method name too")
r = post(mn, f"/sales/{sid}/refund", {"method": "cash"})
chk(r.status_code == 302, "refund of a fully refunded sale bounces")

# JSON errors from fetch() calls
r = post(client("mn"), "/pos/api/pay", {"method": "nope", "amount": "5"}, headers={"X-Requested-With": "xhr"})
chk(r.get_json().get("error") == "Төлбөрийн төрлөө сонгоно уу.", "JSON error translated", r.get_json())
r = post(client("en"), "/pos/api/pay", {"method": "nope", "amount": "5"}, headers={"X-Requested-With": "xhr"})
chk(r.get_json().get("error") == "Pick a valid payment method.", "JSON error stays English in English")

# pattern messages with values
with A.app.test_request_context(headers={"Cookie": "erp-lang=mn"}):
    chk(A.tr("Payments cover 5,000₮ of 9,000₮ - 4,000₮ still due.") == "9,000₮-с 5,000₮ төлөгдсөн - 4,000₮ дутуу.",
        "pattern with three values")
    chk(A.tr("Cart is empty. | Wrong PIN.") == "Сагс хоосон байна. | ПИН буруу.", "joined messages translate part by part")
    chk(A.tr("Some brand-new message.") == "Some brand-new message.", "unknown text falls back to English")
    chk(A.tr("{n} left", n=3) == "3 үлдсэн", "tr() fills values after translating")

# ------------------------------------------------------------ review fixes
c = client()
post(c, "/inventory/sets/new", {"name": "Combo", "price": "12.5", "component_id": str(FAN), "component_qty": "1"})
chk(q1("SELECT 1 FROM sets WHERE name='Combo'") is None, "a fractional set price is refused, not dropped")
post(c, "/inventory/sets/new", {"name": "Combo", "price": "19000", "component_id": [str(FAN), str(CABLE)],
                                "component_qty": ["1", "1"]})
set_id = q1("SELECT id FROM sets WHERE name='Combo'")[0]
chk(q1("SELECT price FROM sets WHERE id=?", (set_id,))[0] == 19000, "a whole set price is saved")
text = c.get("/inventory?tab=sets").get_data(as_text=True)
chk("Combo" in text and "19,000" in text, "sets tab renders from the batched catalogue")
post(c, f"/inventory/sets/{set_id}/delete")
row = q1("SELECT active, name FROM sets WHERE id=?", (set_id,))
chk(row is not None and row[0] == 0 and q1("SELECT COUNT(*) FROM set_products WHERE set_id=?", (set_id,))[0] == 2,
    "a deleted set is retired with its parts kept", row)
post(c, "/inventory/sets/new", {"name": "Combo", "component_id": str(FAN), "component_qty": "1"})
chk(q1("SELECT COUNT(*) FROM sets WHERE name='Combo'")[0] == 1, "the name is free again after a delete")

# held cart: NaN/inf amounts are dropped, and a cart can only be resumed once
blob = json.dumps({"v": A.HELD_SCHEMA, "cart": {str(FAN): 1}, "sets": {},
                   "payments": [{"method": "cash", "amount": "nan"}, {"method": "cash", "amount": "inf"},
                                {"method": "cash", "amount": 500}]})
conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO held_carts (label, data, created_at) VALUES ('t', ?, '')", (blob,))
conn.commit()
hid = conn.execute("SELECT MAX(id) FROM held_carts").fetchone()[0]
conn.close()
c = client()
r = post(c, f"/pos/hold/{hid}/resume")
with c.session_transaction() as s:
    pays = s.get("payments")
chk(r.status_code == 302 and pays == [{"method": "cash", "amount": 500, "note": ""}],
    "NaN / inf held payments are skipped, not a crash", (r.status_code, pays))
c2 = client()
post(c2, f"/pos/hold/{hid}/resume")
with c2.session_transaction() as s:
    chk(not s.get("cart"), "a held cart resumed twice only fills the first till")

# resuming swaps carts: the held one replaces the till, the old till is held, not merged
conn = sqlite3.connect(str(DB))
conn.execute("INSERT INTO held_carts (label, data, created_at) VALUES ('A', ?, '')",
             (json.dumps({"v": A.HELD_SCHEMA, "cart": {str(FAN): 2}, "sets": {}, "payments": []}),))
conn.commit()
ha = conn.execute("SELECT MAX(id) FROM held_carts").fetchone()[0]
conn.close()
c = client("mn", cart={str(CABLE): 1}, payments=[{"method": "cash", "amount": 1000, "note": ""}])
post(c, f"/pos/hold/{ha}/resume")
with c.session_transaction() as s:
    chk(s.get("cart") == {str(FAN): 2} and s.get("payments") == [], "resume replaces the cart instead of adding to it",
        (s.get("cart"), s.get("payments")))
row = q1("SELECT label, data FROM held_carts ORDER BY id DESC LIMIT 1")
chk(row and row[0] == "Өмнөх сагс" and json.loads(row[1])["cart"] == {str(CABLE): 1}
    and json.loads(row[1])["payments"][0]["amount"] == 1000, "the cart that was on the till is held, with its payment", row)
c = client()
post(c, f"/pos/hold/{q1('SELECT MAX(id) FROM held_carts')[0]}/resume")
chk(q1("SELECT COUNT(*) FROM held_carts WHERE label='Previous cart'")[0] == 0, "an empty till holds nothing extra")
conn = sqlite3.connect(str(DB)); conn.execute("DELETE FROM held_carts"); conn.commit(); conn.close()

# today's takings and the "no category" inventory filter
text = client("en").get("/sales").get_data(as_text=True)
m = re.search(r'class="today".*?<b>([^<]+)</b>.*?<span class="muted small">([^<]+)</span>', text, re.S)
chk(m and m.group(1) == "0₮" and m.group(2) == "1 sale",
    "today = net of the refunded sale (0₮), 1 sale counted", m and m.groups())
d = client().get("/inventory/search?cat=0").get_json()
chk(d["count"] == 1 and "Cable" in d["rows"] and "Fan" not in d["rows"], "inventory filter: no category", d["count"])

# landing page does not load the product list
with A.app.test_request_context("/pos"):
    pass
calls = []
real = A.DB.execute


def spy(self, sql, args=()):
    calls.append(sql)
    return real(self, sql, args)


A.DB.execute = spy
client().get("/pos")
A.DB.execute = real
chk(not any("SELECT p.*, c.name AS category" in s for s in calls), "landing page skips the product query")
chk(not any(re.search(r"SELECT id, name FROM products WHERE active = 1 ORDER BY name", s) for s in calls),
    "landing page no longer loads every product for the sets shelf")
print(f"     /pos ran {len(calls)} queries")

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
