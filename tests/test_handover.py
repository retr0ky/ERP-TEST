"""Found while getting the app ready to hand to other shops (2027-01-01): the cart a late answer
could wipe, free sales, crash pages, huge stock lists, and how many database trips things cost.

Run: python3 tests/test_handover.py
"""
import io
import os
import pathlib
import re
import sqlite3
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = os.environ["TURSO_DATABASE_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_handover.db")
os.environ["ERP_ADMIN_PASSWORD"] = "adminpass"
os.environ["ERP_MANAGER_PIN"] = "4321pin"
sys.path.insert(0, str(HERE.parent))
DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

import app as A                                     # noqa: E402

A.app.config["PROPAGATE_EXCEPTIONS"] = False        # as on a real server: an error is a page, not a traceback
fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:200]) if extra != "" else ""))
    if not cond:
        fails.append(label)


def q(sql, args=(), many=False):
    c = sqlite3.connect(str(DB))
    try:
        rows = (c.executemany if many else c.execute)(sql, args).fetchall()
        c.commit()
        return rows
    finally:
        c.close()


class Counted:
    """A connection that counts trips the way Turso makes them: one per statement, and one
    per row of an executemany."""
    trips = 0

    def __init__(self, raw):
        self._raw = raw

    def execute(self, *a):
        Counted.trips += 1
        return self._raw.execute(*a)

    def executemany(self, sql, seq):
        Counted.trips += len(seq)
        return self._raw.executemany(sql, seq)

    def __getattr__(self, name):
        return getattr(self._raw, name)


plain_connect = A.connect


def counted_connect():
    conn = plain_connect()
    conn._c = Counted(conn._c)
    return conn


A.connect = counted_connect


def trips(fn):
    Counted.trips = 0
    r = fn()
    return Counted.trips, r


c = A.app.test_client()
c.get("/login")
with c.session_transaction() as s:
    tok = s["csrf"]
c.post("/login", data={"username": "admin", "password": "adminpass", "csrf": tok})


def sess():
    with c.session_transaction() as s:
        return dict(s)


H = {"X-CSRF-Token": sess()["csrf"]}
FX = {**H, "X-FX": "1"}
XHR = {**H, "X-Requested-With": "xhr"}

q("INSERT INTO products (name, price, cost, qty, active, n_search, sku, n_sku, low_stock_at) VALUES (?, ?, 500, ?, 1, ?, ?, ?, 5)",
  [(f"Part {i:04d}", 1000 + i, 3 if i <= 30 else 50, f"part {i:04d}", f"S{i}", f"s{i}") for i in range(1, 451)], many=True)

# ------------------------------------------------- an answer must not bring an old cart back
old = c.get_cookie("session").value
c.post("/pos/add/100", headers=FX)
late = A.app.test_client()
late.set_cookie("session", old)                     # sent before the tap was answered
for url in ("/pos/search?q=part", "/inventory/search?q=part", "/sales?format=json", "/sales/days?month=2026-12", "/pos", "/inventory"):
    chk(not late.get(url).headers.getlist("Set-Cookie"), f"reading never rewrites the cart cookie: {url}")

# ------------------------------------------------- styles and fonts are kept by the browser
r = c.get("/static/style.css?v=" + str(A.asset_v("style.css")))
cc = r.headers.get("Cache-Control", "")
chk("immutable" in cc and "max-age=31536000" in cc and "s-maxage=31536000" in cc, "versioned styles are cached for good", cc)
chk("Cookie" not in r.headers.get("Vary", "") and not r.headers.getlist("Set-Cookie"), "styles do not depend on the cookie")
chk(not A.app.test_client().get("/static/style.css").headers.getlist("Set-Cookie"), "nor hand out one")
chk("no-cache" in c.get("/static/style.css").headers.get("Cache-Control", ""), "without a version they are checked each time")
chk("immutable" in c.get("/static/fonts/onest-400-800-latin.woff2").headers.get("Cache-Control", ""), "fonts are cached for good")
css = HERE.parent / "static" / "style.css"
was, stat = A.asset_v("style.css"), css.stat()
os.utime(css, (1540000000, 1540000000))             # Vercel gives every file this same date
same = A.asset_v("style.css")
os.utime(css, (stat.st_atime, stat.st_mtime))
chk(was == same and str(was) != str(int(stat.st_mtime)), "the version follows the content, not the file date", (was, same))

# ------------------------------------------------- a sale worth 0
c.post("/pos/clear", headers=FX)
c.post("/pos/add/100", headers=FX)
c.post("/pos/disc/p/100", data={"amount": "1100"}, headers=FX)
page = c.get("/pos?open=1").get_data(as_text=True)
btn = re.search(r'id="complete-btn"([^>]*)>', page)
chk(btn and "disabled" not in btn.group(1), "a fully discounted cart can be completed", btn and btn.group(1))
before = q("SELECT qty FROM products WHERE id = 100")[0][0]
r = c.post("/pos/checkout", headers=H)
chk("/sales/" in r.headers.get("Location", ""), "giving something away needs no payment line", r.headers.get("Location"))
sale = q("SELECT id, total, paid, discount FROM sales ORDER BY id DESC LIMIT 1")
chk(sale and sale[0][1:] == (0, 0, 1100) and q("SELECT qty FROM products WHERE id = 100")[0][0] == before - 1,
    "it is recorded at 0 and the stock leaves", sale)
c.post("/pos/add/100", headers=FX)
r = c.post("/pos/checkout", headers=H)
chk("/sales/" not in r.headers.get("Location", ""), "a cart worth something still needs a payment")

# refunding a free line puts it back; voiding afterwards must not put it back twice
if sale:
    sid = sale[0][0]
    c.post(f"/sales/{sid}/refund", data={"all": "1", "method": "cash", "restock": "1"}, headers=H)
    chk(q("SELECT qty FROM products WHERE id = 100")[0][0] == before, "a returned free item goes back on the shelf")
    c.post(f"/sales/{sid}/void", headers=H)
    chk(q("SELECT qty FROM products WHERE id = 100")[0][0] == before, "a refunded sale cannot be voided on top",
        q("SELECT qty FROM products WHERE id = 100"))
    chk("Void sale" not in c.get(f"/sales/{sid}").get_data(as_text=True), "and its receipt does not offer it")

# ------------------------------------------------- no crash pages
HUGE = "99999999999999999999"
for meth, url, data in (("GET", f"/sales/{HUGE}", None), ("GET", f"/inventory?cat={HUGE}", None),
                        ("GET", f"/pos/search?cat={HUGE}", None), ("GET", "/sales?from=9999-12-31", None),
                        ("GET", f"/inventory/{HUGE}/edit", None), ("POST", f"/pos/add/{HUGE}", {}),
                        ("POST", "/inventory/new", {"name": "x", "category_id": HUGE}),
                        ("POST", "/inventory/sets/new", {"name": "s", "component_id": HUGE, "component_qty": "1"}),
                        ("POST", "/pos/lend", {"stall_id": HUGE})):
    r = c.open(url, method=meth, data=data, headers=H)
    chk(r.status_code < 500, f"no crash: {meth} {url[:40]}", r.status_code)
q("DELETE FROM products WHERE name = 'x'")
r = c.post("/inventory/sets/new", data={"name": "Scanned", "component_id": "1", "component_qty": "8801234567890123456789"}, headers=H)
chk("too large" in r.get_data(as_text=True) and not q("SELECT 1 FROM sets WHERE name = 'Scanned'"),
    "a barcode scanned into a part's quantity is refused")
c.set_cookie("erp-lang", "mn")
r = c.get("/no-such-page")
t = r.get_data(as_text=True)
chk(r.status_code == 404 and "олдсонгүй" in t and 'href="/pos"' in t, "a wrong address gets the shop's own page, in Mongolian")
c.set_cookie("erp-lang", "en")
r = c.get("/no-such-page", headers=XHR)
chk(r.status_code == 404 and r.is_json and r.get_json()["ok"] is False, "a script gets JSON instead")


def broken(*a, **k):
    raise RuntimeError("database went away")


keep, A.sales_filter = A.sales_filter, broken
r = c.get("/sales")
A.sales_filter = keep
chk(r.status_code == 500 and 'href="/pos"' in r.get_data(as_text=True), "a server error shows a way back", r.status_code)
A.connect = broken
r = c.get("/sales")
j = c.get("/pos/search?q=a", headers=XHR)
A.connect = counted_connect
chk(r.status_code == 500 and 'href="/pos"' in r.get_data(as_text=True), "even with the database down")
chk(j.status_code == 500 and j.is_json and j.get_json()["error"], "and the till gets a message it can show")

# logged out half way through a sale: logging in must not land on a page that only takes POST
out = A.app.test_client()
out.get("/login")
with out.session_transaction() as s:
    otok = s["csrf"]
r = out.post("/pos/checkout", data={"csrf": otok})
chk(r.status_code == 302 and "checkout" not in r.headers["Location"], "after login you land on the till, not on an error", r.headers["Location"])
chk("inventory" in out.get("/inventory").headers["Location"], "an ordinary page is still returned to")

# ------------------------------------------------- a big stock list comes in pieces
page = c.get("/inventory").get_data(as_text=True)
rows = page.split('id="inv-rows"')[1].split("</tbody>")[0].count("<tr>")
chk(rows == 200 and "450 product(s)" in page and "30 at or under" in page, "the page holds 200 rows and counts them all", rows)
d = c.get("/inventory/search?offset=200", headers=XHR).get_json()
chk(d["rows"].count("<tr>") == 200 and d["more"] is True and d["count"] == 450, "the next piece", (d["count"], d.get("more")))
d2 = c.get("/inventory/search?offset=400", headers=XHR).get_json()
chk(d2["rows"].count("<tr>") == 50 and d2["more"] is False, "the last piece")
names = re.findall(r"Part \d{4}(?=</a>)", page) + re.findall(r"Part \d{4}(?=</a>)", d["rows"] + d2["rows"])
chk(len(set(names)) == 450, "every product shows up exactly once", (len(names), len(set(names))))
d = c.get("/inventory/search?low=1", headers=XHR).get_json()
chk(d["count"] == 30 and d["rows"].count("<tr>") == 30 and not d["more"], "low stock filter still right", d["count"])
from openpyxl import load_workbook                  # noqa: E402
wb = load_workbook(io.BytesIO(c.get("/inventory/export.xlsx").data))
chk(wb.active.max_row == 451, "the Excel file still has everything", wb.active.max_row)

# ------------------------------------------------- database trips (each one is a wait on Turso)
c.post("/pos/clear", headers=FX)
for i in range(101, 111):
    c.post(f"/pos/add/{i}", headers=FX)
n, _ = trips(lambda: c.post("/pos/add", data={"pid": "101"}, headers=FX))
chk(n <= 5, "a tap costs at most 5 trips", n)
n, _ = trips(lambda: c.get("/pos"))
chk(n <= 7, "opening the till costs at most 7", n)
n, _ = trips(lambda: c.get("/inventory"))
chk(n <= 4, "opening the stock list at most 4", n)
c.post("/pos/api/pay", data={"method": "cash"}, headers=XHR)
stock = dict(q("SELECT id, qty FROM products WHERE id BETWEEN 101 AND 110"))
n, r = trips(lambda: c.post("/pos/checkout", headers=H))
chk("/sales/" in r.headers["Location"] and n <= 20, "selling 10 different items costs at most 20", n)
now = dict(q("SELECT id, qty FROM products WHERE id BETWEEN 101 AND 110"))
chk(all(stock[i] - now[i] == (2 if i == 101 else 1) for i in stock), "and takes exactly what was sold", now)
sid = int(r.headers["Location"].rsplit("/", 1)[1])
logs = q("SELECT product_id, old_qty, new_qty, delta, actor, sale_id FROM inventory_logs WHERE sale_id = ? ORDER BY product_id", (sid,))
chk(len(logs) == 10 and all(o == stock[p] and nw == now[p] and dl == nw - o and a == "admin" for p, o, nw, dl, a, _ in logs),
    "with one right log line each", logs[:2])
n, _ = trips(lambda: c.post(f"/sales/{sid}/void", headers=H))
chk(dict(q("SELECT id, qty FROM products WHERE id BETWEEN 101 AND 110")) == stock and n <= 14, "a void puts it all back", n)

head = ["Name", "SKU", "Category", "Cost", "Price", "Qty", "Supplier"]
body = {"header": 0, "mapping": {"0": "name", "1": "sku", "2": "category", "3": "cost", "4": "price", "5": "qty", "6": "supplier"}, "filename": "big.xlsx"}
fresh = [[f"New {i}", f"N{i}", f"Kind {i % 7}", 100, 2000 + i, i % 9, "Bat LLC" if i % 2 else None] for i in range(1000)]
n, r = trips(lambda: c.post("/inventory/import/apply", json={**body, "rows": [head] + fresh}, headers=H))
chk(r.get_json().get("added") == 1000 and n <= 60, "importing 1,000 products costs at most 60 trips", (n, r.get_json()))
got = q("""SELECT p.name, p.sku, c.name, p.cost, p.price, p.qty, s.name, p.n_search FROM products p
           LEFT JOIN categories c ON c.id = p.category_id LEFT JOIN suppliers s ON s.id = p.supplier_id
           WHERE p.sku LIKE 'N%' ORDER BY p.id""")
chk([list(g[:7]) for g in got] == fresh and got[5][7].split() == ["new", "5", "n5"], "every value landed on its own product", got[:1])
chk(q("SELECT COUNT(*), SUM(delta) FROM inventory_logs WHERE reason = 'imported from Excel'")
    == [(sum(1 for f in fresh if f[5]), sum(f[5] for f in fresh))], "opening stock is logged")

# the same file again with changes: only what changed moves
again = [list(f) for f in fresh]
again[0][4], again[1][5], again[2][0], again[3][2], again[4][6] = 9999, 77, "Renamed", "Other kind", "Dorj LLC"
q("UPDATE products SET barcode = 'KEEP', brand = 'Br' WHERE sku = 'N0'")
r = c.post("/inventory/import/apply", json={**body, "rows": [head] + again}, headers=H)
chk(r.get_json().get("updated") == 5, "only changed rows are touched", r.get_json())
got = {g[0]: g[1:] for g in q("""SELECT p.sku, p.name, p.price, p.qty, c.name, s.name, p.barcode, p.brand, p.n_search FROM products p
           LEFT JOIN categories c ON c.id = p.category_id LEFT JOIN suppliers s ON s.id = p.supplier_id WHERE p.sku IN ('N0','N1','N2','N3','N4')""")}
chk(got["N0"][1] == 9999 and got["N0"][5:] == ("KEEP", "Br", "new 0 n0 keep br"), "a price change keeps the rest", got["N0"])
chk(got["N1"][2] == 77 and got["N2"][0] == "Renamed" and got["N2"][7].startswith("renamed"), "stock and name changes", got["N2"])
chk(got["N3"][3] == "Other kind" and got["N4"][4] == "Dorj LLC", "category and supplier changes")
chk(q("SELECT old_qty, new_qty, delta FROM inventory_logs ORDER BY id DESC LIMIT 1") == [(1, 77, 76)], "the count change is logged")
add = [list(f) for f in again[:20]]
r = c.post("/inventory/import/apply", json={**body, "rows": [head] + add, "qty_mode": "add"}, headers=H)
chk(q("SELECT qty FROM products WHERE sku = 'N1'") == [(154,)] and q("SELECT old_qty, new_qty, delta FROM inventory_logs WHERE product_id ="
    " (SELECT id FROM products WHERE sku = 'N1') ORDER BY id DESC LIMIT 1") == [(77, 154, 77)], "a delivery is added, not set")

# ------------------------------------------------- pages fetched ahead must not go stale
c = A.app.test_client()
with c.session_transaction() as sess:
    sess.update(authed=True, uid=q("SELECT id FROM users WHERE role = 'admin'")[0][0], csrf="t", admin_until=9e12)
rules = {u: c.get(u).get_data(as_text=True).partition('type="speculationrules">')[2].partition("</script>")[0]
         for u in ("/sales", "/pos", "/inventory/import")}
import json                                         # noqa: E402
chk("drawer-links" in json.dumps(json.loads(rules["/sales"])), "menu pages are fetched ahead", rules["/sales"])
chk("a:not([href='/pos'])" in rules["/pos"] and json.loads(rules["/pos"]), "the till never fetches itself ahead: its cart changes", rules["/pos"])
chk(c.get("/inventory/import").status_code == 200 and not rules["/inventory/import"], "the import page fetches nothing ahead: it changes the stock list")

# ------------------------------------------------- moving a shop to Turso, which calls a "key" column "KEY"
import sync_to_turso                                # noqa: E402
TARGET = HERE / "test_handover_target.db"
if TARGET.exists():
    TARGET.unlink()
t = sqlite3.connect(str(TARGET))
t.execute("CREATE TABLE settings (KEY TEXT PRIMARY KEY, value TEXT NOT NULL)")
t.commit()
t.close()
q("INSERT OR REPLACE INTO settings (key, value) VALUES ('shop_name', 'Vortex')")
sync_to_turso.main(["--source", str(DB), "--target", str(TARGET), "--yes"])
t = sqlite3.connect(str(TARGET))
got = dict(t.execute("SELECT key, value FROM settings").fetchall())
t.close()
chk(got.get("shop_name") == "Vortex" and None not in got, "the shop's settings keep their names on the way", list(got)[:3])

# ------------------------------------------------- a fresh install with few settings
run = "import sys; sys.path.insert(0, %r); import app; print(app.app.secret_key, app.app.config['SESSION_COOKIE_SECURE'])" % str(HERE.parent)


def boot(**env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("ERP_", "TURSO", "VERCEL"))}
    p = subprocess.run([sys.executable, "-c", run], env={**base, **env}, capture_output=True, text=True)
    return p.returncode, p.stdout.strip(), p.stderr


a = boot(ERP_DB=str(DB), TURSO_URL=" \n")
b = boot(ERP_DB=str(DB), TURSO_URL="")
chk(a[0] == 0 and a[1] and a[1] == b[1], "without ERP_SECRET_KEY a restart keeps everyone logged in", a[2][-150:])
p = boot(ERP_DB=str(DB), TURSO_URL="", ERP_PUBLIC="1")
chk(p[0] == 0 and p[1].endswith("True"), "ERP_PUBLIC without a key uses the stored one", p[2][-150:])
p = boot(VERCEL="1", ERP_DB=str(DB))
chk(p[0] != 0 and "TURSO_URL" in p[2].strip().splitlines()[-1], "Vercel without a database says what is missing", p[2][-150:])
pins = (HERE.parent / "requirements.txt").read_text().split()
chk(all("==" in x for x in pins), "library versions are pinned, so a later deploy gets the ones tested", pins)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
