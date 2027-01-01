"""The 14-day trial: a new shop gets one, the master password ends it for good, and a shop
that was already running before trials existed never gets locked.

Run: python3 tests/test_trial.py
"""
import os
import pathlib
import re
import sqlite3
import sys

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = os.environ["TURSO_DATABASE_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_trial.db")
os.environ["ERP_ADMIN_PASSWORD"] = "adminpass"
os.environ["ERP_MANAGER_PIN"] = "4321pin"
sys.path.insert(0, str(HERE.parent))
DB = pathlib.Path(os.environ["ERP_DB"])
for f in (DB, HERE / "test_trial_old.db", HERE / "test_trial_target.db"):
    if f.exists():
        f.unlink()

from datetime import date, timedelta                # noqa: E402
from werkzeug.security import generate_password_hash  # noqa: E402

import app as A                                     # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:200]) if extra != "" else ""))
    if not cond:
        fails.append(label)


def q(sql, args=(), db=DB):
    c = sqlite3.connect(str(db))
    try:
        rows = c.execute(sql, args).fetchall()
        c.commit()
        return rows
    finally:
        c.close()


real_hash = getattr(A, "MASTER_HASH", "")
A.MASTER_HASH = generate_password_hash("test-master-key")        # the real one is never written down here
START = date.fromisoformat(A.now_local()[:10])
clock = [0]                                                      # days since the install
A.now_local = lambda: f"{START + timedelta(days=clock[0])} 12:00:00"


def login(name="admin", password="adminpass"):
    c = A.app.test_client()
    c.get("/login")
    with c.session_transaction() as s:
        tok = s["csrf"]
    c.post("/login", data={"username": name, "password": password, "csrf": tok})
    with c.session_transaction() as s:
        c.h = {"X-CSRF-Token": s["csrf"]}
    return c


def text(c, url, **kw):
    return c.get(url, **kw).get_data(as_text=True)


# ------------------------------------------------------------ a new shop
chk(real_hash.startswith("scrypt:"), "the master password is kept as a hash only", real_hash[:12])
until = q("SELECT value FROM meta WHERE key = 'trial_until'")
chk(until == [(str(START + timedelta(days=14)),)], "a new shop starts a 14-day trial", until)
q("INSERT INTO products (name, price, qty, active, n_search) VALUES ('Fan', 1000, 10, 1, 'fan')")
c = login()
page = text(c, "/pos")
chk("Trial: 14 days left" in page and "/unlock" in page, "the top bar counts the days and links to unlocking")
c.set_cookie("erp-lang", "mn")
chk("Туршилт: 14 хоног үлдлээ" in text(c, "/pos"), "the countdown is in Mongolian too")
c.set_cookie("erp-lang", "en")
c.post("/accounts/new", data={"username": "bat", "password": "secret1", "role": "cashier"}, headers=c.h)
clock[0] = 13
chk("Trial: 1 day left" in text(c, "/pos"), "one day left reads right")
clock[0] = 14
page = c.get("/pos")
chk(page.status_code == 200 and "Trial: last day" in page.get_data(as_text=True), "the 14th day still works all day")
c.post("/pos/add/1", headers=c.h)

# ------------------------------------------------------------ it ran out
clock[0] = 15
for url in ("/pos", "/inventory", "/sales", "/loans", "/logs", "/accounts", "/settings", "/inventory/export.xlsx",
            "/sales/export.xlsx", "/sales/1", "/"):
    r = c.get(url)
    chk(r.status_code == 302 and r.headers["Location"].endswith("/unlock"), f"locked: {url}", r.headers.get("Location"))
r = c.post("/pos/add/1", headers={**c.h, "X-FX": "1"})
chk(r.status_code == 402 and "trial has ended" in r.get_json()["error"], "a tap on an open till says why", r.get_json())
r = c.post("/pos/checkout", headers=c.h)
chk(r.status_code == 302 and "/unlock" in r.headers["Location"] and q("SELECT COUNT(*) FROM sales") == [(0,)],
    "nothing can be sold while locked")
page = text(c, "/unlock")
chk("The trial has ended" in page and 'id="drawer"' not in page and 'lang="mn">' in page, "the lock page says so and offers no menu")
c.set_cookie("erp-lang", "mn")
chk("Туршилтын хугацаа дууслаа" in text(c, "/unlock"), "the lock page is in Mongolian too")
c.set_cookie("erp-lang", "en")
chk(c.get("/static/style.css").status_code == 200 and c.get("/lang/en").status_code == 302, "styles and language still work")
chk("/login" in A.app.test_client().get("/unlock").headers.get("Location", ""), "the lock page needs a login first")

# ------------------------------------------------------------ guessing
r = c.post("/unlock", data={"master": "adminpass"}, headers=c.h, follow_redirects=True)
chk("Wrong password" in r.get_data(as_text=True) and c.get("/pos").status_code == 302, "a wrong password opens nothing")
c.post("/unlock", data={"master": ""}, headers=c.h)
chk(c.get("/pos").status_code == 302, "an empty password opens nothing")
chk(c.post("/unlock", data={"master": "test-master-key"}).status_code == 400, "unlocking needs the form's token")
for _ in range(5):
    r = c.post("/unlock", data={"master": "nope"}, headers=c.h)
r = c.post("/unlock", data={"master": "test-master-key"}, headers=c.h)
chk(r.status_code == 429 and c.get("/pos").status_code == 302, "guessing is slowed down", r.status_code)
q("DELETE FROM login_throttle")

# ------------------------------------------------------------ unlocked
cashier = login("bat", "secret1")
chk(cashier.get("/pos").headers.get("Location", "").endswith("/unlock"), "a cashier lands on the lock page too")
r = cashier.post("/unlock", data={"master": " test-master-key "}, headers=cashier.h)
chk(r.status_code == 302 and "/unlock" not in r.headers["Location"], "the master password unlocks (stray spaces are fine)")
page = text(c, "/pos")
chk("Fan" in page and "Trial:" not in page, "everyone is back in, the cart is still there, the countdown is gone")
clock[0] = 4000
A.init_db()
chk(c.get("/pos").status_code == 200, "it stays unlocked, years and restarts later")
chk(c.get("/unlock").status_code == 302, "nothing left to unlock")
chk(q("SELECT COUNT(*) FROM meta WHERE value LIKE '%master%'") == [(0,)], "the password is not stored in the database")

# ------------------------------------------------------------ paying early
q("UPDATE meta SET value = ? WHERE key = 'trial_until'", (str(START + timedelta(days=clock[0] + 9)),))
page = text(c, "/unlock")
chk("9 days left" in page and 'id="drawer"' in page, "the unlock page opens during the trial, menu and all")
c.post("/unlock", data={"master": "test-master-key"}, headers=c.h)
chk("Trial:" not in text(c, "/pos"), "it can be unlocked before the trial runs out")

# ------------------------------------------------------------ a shop that was already running
OLD = HERE / "test_trial_old.db"


def boot(path):
    raw = sqlite3.connect(str(path))
    conn = A.DB(raw)
    A.init_db(conn)
    conn.close()


boot(OLD)
q("DELETE FROM meta WHERE key = 'trial_until'", db=OLD)
boot(OLD)
chk(q("SELECT * FROM meta WHERE key = 'trial_until'", db=OLD) == [], "a shop from before trials never gets one")
q("UPDATE meta SET value = '12' WHERE key = 'schema_version'", db=OLD)
boot(OLD)
chk(q("SELECT * FROM meta WHERE key = 'trial_until'", db=OLD) == [], "not even when its tables are upgraded")
q("DELETE FROM meta", db=OLD)
boot(OLD)
chk(q("SELECT * FROM meta WHERE key = 'trial_until'", db=OLD) == [], "nor one so old it has no version mark")

# a first start that died half way: the trial is already counting and keeps its date
OLD.unlink()
schema, A.SCHEMA = A.SCHEMA, "THIS IS NOT SQL;"
try:
    boot(OLD)
except Exception:
    pass
A.SCHEMA = schema
first = q("SELECT value FROM meta WHERE key = 'trial_until'", db=OLD)
clock[0] += 5
boot(OLD)
chk(first and q("SELECT value FROM meta WHERE key = 'trial_until'", db=OLD) == first,
    "a first start that was cut short still has its trial", first)

# ------------------------------------------------------------ moving a shop's data to a new database
import sync_to_turso                                # noqa: E402
sync_to_turso.main(["--source", str(DB), "--target", str(HERE / "test_trial_target.db"), "--yes"])
got = q("SELECT value FROM meta WHERE key = 'trial_until'", db=HERE / "test_trial_target.db")
chk(got and re.fullmatch(r"\d{4}-\d\d-\d\d", got[0][0]), "copying an unlocked shop does not copy the unlock", got)

print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
