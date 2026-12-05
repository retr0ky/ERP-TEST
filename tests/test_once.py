"""A sale or loan is recorded once, even if the same request arrives twice
(network retry, two tabs, a replayed cookie).

Run: python3 tests/test_once.py
"""
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_once.db")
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
run("INSERT INTO stalls (name, created_at) VALUES ('Лангуу 1', '2026-12-04')")
MUG = q1("SELECT id FROM products")[0]
STALL = q1("SELECT id FROM stalls")[0]
ADMIN = q1("SELECT id FROM users WHERE username='admin'")[0]


def client():
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN, cart={}, sets={}, payments=[], admin_until=time.time() + 600)
    return c


def post(c, url, data=None):
    return c.post(url, data=data or {}, headers={"X-CSRF-Token": "tok"})


def snapshot(c):
    with c.session_transaction() as s:
        return dict(s)


def restore(c, saved):
    """Put the cookie back to what it was - exactly what a retried request sends."""
    with c.session_transaction() as s:
        s.clear()
        s.update(saved)


def flashes(c):
    with c.session_transaction() as s:
        return " | ".join(m for _, m in s.get("_flashes", []))


# ------------------------------------------------------------------ checkout, sent twice
c = client()
post(c, f"/pos/add/{MUG}")
with c.session_transaction() as s:
    s["payments"] = [{"method": "cash", "amount": 10000, "note": ""}]
before = snapshot(c)
chk(before.get("once"), "the session carries a one-time token once the cart is in use")
r1 = post(c, "/pos/checkout")
first = r1.headers.get("Location", "")
restore(c, before)
r2 = post(c, "/pos/checkout")
chk(q1("SELECT COUNT(*) FROM sales")[0] == 1, "the same checkout twice records ONE sale",
    q1("SELECT COUNT(*) FROM sales")[0])
chk(q1("SELECT qty FROM products WHERE id=?", (MUG,))[0] == 49, "stock taken once")
chk(r2.status_code == 302 and r2.headers.get("Location") == first, "the repeat lands on the same receipt",
    (r2.status_code, r2.headers.get("Location"), first))
chk("already recorded" in flashes(c), "and says it was already recorded", flashes(c))
with c.session_transaction() as s:
    chk(not s.get("cart"), "the repeat empties the till's cart too")

# a fresh sale afterwards goes through normally
post(c, f"/pos/add/{MUG}")
with c.session_transaction() as s:
    s["payments"] = [{"method": "cash", "amount": 10000, "note": ""}]
post(c, "/pos/checkout")
chk(q1("SELECT COUNT(*) FROM sales")[0] == 2, "the next sale gets a new token and is recorded")

# ------------------------------------------------------------------- lend, sent twice
c = client()
post(c, f"/pos/add/{MUG}")
post(c, f"/pos/add/{MUG}")
before = snapshot(c)
form = {"stall_id": str(STALL), f"price_p{MUG}": "9000"}
r1 = post(c, "/pos/lend", form)
restore(c, before)
r2 = post(c, "/pos/lend", form)
chk(q1("SELECT COUNT(*) FROM loans")[0] == 1, "the same lend twice gives ONE loan", q1("SELECT COUNT(*) FROM loans")[0])
chk(q1("SELECT qty FROM products WHERE id=?", (MUG,))[0] == 46, "loan stock taken once",
    q1("SELECT qty FROM products WHERE id=?", (MUG,))[0])
chk(r2.headers.get("Location") == r1.headers.get("Location"), "the repeat lands on the same loan",
    (r1.headers.get("Location"), r2.headers.get("Location")))

# ------------------------------------- a failed checkout does not burn the token
c = client()
post(c, f"/pos/add/{MUG}")
with c.session_transaction() as s:
    s["payments"] = [{"method": "cash", "amount": 10000, "note": ""}]
run("UPDATE products SET qty = 0 WHERE id = ?", (MUG,))
post(c, "/pos/checkout")
run("UPDATE products SET qty = 5 WHERE id = ?", (MUG,))
post(c, "/pos/checkout")
chk(q1("SELECT COUNT(*) FROM sales")[0] == 3, "after a refused checkout, retrying the same cart works")

# --------------------------------------------- clearing the cart starts a new token
c = client()
post(c, f"/pos/add/{MUG}")
t1 = snapshot(c).get("once")
post(c, "/pos/clear")
chk(snapshot(c).get("once") and snapshot(c).get("once") != t1, "clearing the cart starts a fresh token")

# ---------- a sale's reply was lost, then the same till lends: the loan must still go through
c = client()
post(c, f"/pos/add/{MUG}")
with c.session_transaction() as s:
    s["payments"] = [{"method": "cash", "amount": 10000, "note": ""}]
before = snapshot(c)
post(c, "/pos/checkout")
restore(c, before)                       # the cookie that rotated the token never arrived
with c.session_transaction() as s:
    s["payments"] = []
loans_before = q1("SELECT COUNT(*) FROM loans")[0]
r = post(c, "/pos/lend", {"stall_id": str(STALL), f"price_p{MUG}": "9000"})
chk(q1("SELECT COUNT(*) FROM loans")[0] == loans_before + 1 and "/loans/" in r.headers.get("Location", ""),
    "a lend after a lost sale reply is recorded, not stuck on 'try again'", (r.status_code, r.headers.get("Location")))

# ------------------------- Back / Forward (mouse 4/5) never shows an old copy of a page
r = client().get("/pos")
chk("no-store" in r.headers.get("Cache-Control", ""), "app pages tell the browser not to keep a copy",
    r.headers.get("Cache-Control"))
chk("location.reload" in r.get_data(as_text=True) and "persisted" in r.get_data(as_text=True),
    "a page restored from the back/forward cache reloads itself")
r = client().get("/static/style.css")
chk("no-store" not in (r.headers.get("Cache-Control") or ""), "static files stay cacheable")

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
