"""Undo at the till, and forms that save once.

- taking a line off (or clearing the cart) can be undone once, discount included
- the Undo offer rides on the next cart fragment only
- a stock adjust, a refund, a new product and an import sent twice with the same
  one-time key are saved once

Run: python3 -m pytest -q   (conftest runs this file as a script)
"""
import json
import os
import pathlib
import secrets
import sqlite3
import sys

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_ux_safety.db")
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

import app as A                                    # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:160]) if extra else ""))
    if not cond:
        fails.append(label)


def sql(q, args=()):
    c = sqlite3.connect(str(DB))
    try:
        rows = c.execute(q, args).fetchall()
        c.commit()
        return rows
    finally:
        c.close()


with A.app.app_context():
    A.init_db()
UID = sql("SELECT id FROM users WHERE username='admin'")[0][0]
for sku, name, qty in (("CASE", "Phone case", 10), ("CABLE", "USB cable", 10)):
    sql("INSERT INTO products (sku, name, price, cost, qty, n_search, n_sku, n_barcode, active)"
        " VALUES (?, ?, 40000, 15000, ?, ?, ?, '', 1)", (sku, name, qty, name.lower(), sku.lower()))
TEE = sql("SELECT id FROM products WHERE sku='CASE'")[0][0]
JEAN = sql("SELECT id FROM products WHERE sku='CABLE'")[0][0]

c = A.app.test_client()
with c.session_transaction() as s:
    s.update(csrf="tok", authed=True, uid=UID, role="admin", lang="en")
H = {"X-CSRF-Token": "tok"}
FX = dict(H, **{"X-FX": "1"})


def sess():
    with c.session_transaction() as s:
        return dict(s)


def qty(pid):
    return sql("SELECT qty FROM products WHERE id=?", (pid,))[0][0]


# ------------------------------------------------------------------- undo
with c.session_transaction() as s:
    s["cart"] = {str(TEE): 2, str(JEAN): 1}
    s["disc"] = {f"p{TEE}": {"kind": "pct", "value": 10}}
r = c.post(f"/pos/remove/{TEE}", headers=FX)
html = r.get_data(as_text=True)
chk('data-undo="Removed: Phone case"' in html, "removing a line offers Undo with its name")
chk(str(TEE) not in sess()["cart"], "the line is gone")
r = c.post(f"/pos/add/{JEAN}", headers=FX)
chk("data-undo" not in r.get_data(as_text=True), "the offer rides on one fragment only")
r = c.post("/pos/undo", headers=FX)
s = sess()
chk(s["cart"].get(str(TEE)) == 2 and s["cart"].get(str(JEAN)) == 2, "undo puts the line back next to what was added since", s["cart"])
chk(s["disc"].get(f"p{TEE}") == {"kind": "pct", "value": 10}, "and its discount", s.get("disc"))
c.post("/pos/undo", headers=FX)
chk(sess()["cart"].get(str(TEE)) == 2, "undo works once")

c.post(f"/pos/dec/{JEAN}", headers=FX)
c.post(f"/pos/dec/{JEAN}", headers=FX)
chk(str(JEAN) not in sess()["cart"], "minus to zero takes the line off")
c.post("/pos/undo", headers=FX)
chk(sess()["cart"].get(str(JEAN)) == 1, "and Undo brings back the last one", sess()["cart"])

r = c.post("/pos/clear", headers=FX)
chk('data-undo="Cart cleared"' in r.get_data(as_text=True), "clearing offers Undo")
c.post("/pos/undo", headers=FX)
chk(sess()["cart"] == {str(TEE): 2, str(JEAN): 1}, "undo refills the cleared cart", sess()["cart"])
c.post("/pos/clear", headers=FX)
c.get("/pos")
chk("undo_note" not in sess(), "a full page load drops a stale offer")

# bundles (sets) come back too
sql("INSERT INTO sets (name, price) VALUES ('Starter kit', 70000)")
KIT = sql("SELECT id FROM sets WHERE name='Starter kit'")[0][0]
sql("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, 1)", (KIT, TEE))
with c.session_transaction() as s:
    s["cart"], s["sets"] = {str(JEAN): 1}, {str(KIT): 2}
r = c.post(f"/pos/remove/set/{KIT}", headers=FX)
chk('data-undo="Removed: Starter kit"' in r.get_data(as_text=True), "removing a set offers Undo with its name")
c.post("/pos/undo", headers=FX)
chk(sess()["sets"] == {str(KIT): 2}, "undo puts the set back", sess().get("sets"))
c.post("/pos/clear", headers=FX)
chk(sess()["sets"] == {} and sess()["cart"] == {}, "clear empties products and sets")
c.post("/pos/undo", headers=FX)
chk(sess()["sets"] == {str(KIT): 2} and sess()["cart"] == {str(JEAN): 1}, "undo after clear restores both", sess())
c.post("/pos/clear", headers=FX)
c.get("/pos")

# ------------------------------------------------------- adjust sent twice
key = secrets.token_hex(12)
before = qty(TEE)
for _ in range(2):
    r = c.post(f"/inventory/{TEE}/adjust", data={"direction": "in", "qty": "3", "reason": "delivery", "idem": key}, headers=H)
    chk(r.status_code == 302, "adjust answers with a redirect", r.status_code)
chk(qty(TEE) == before + 3, "the same adjust twice adds stock once", (before, qty(TEE)))
chk(sql("SELECT COUNT(*) FROM inventory_logs WHERE product_id=? AND reason='delivery'", (TEE,))[0][0] == 1, "and logs once")
c.post(f"/inventory/{TEE}/adjust", data={"direction": "in", "qty": "1", "reason": "again", "idem": secrets.token_hex(12)}, headers=H)
chk(qty(TEE) == before + 4, "a new form (new key) still works")
c.post(f"/inventory/{TEE}/adjust", data={"direction": "in", "qty": "1", "reason": "no key"}, headers=H)
chk(qty(TEE) == before + 5, "a form without a key still works")
bad = secrets.token_hex(12)
c.post(f"/inventory/{TEE}/adjust", data={"direction": "out", "qty": "999", "idem": bad}, headers=H)
c.post(f"/inventory/{TEE}/adjust", data={"direction": "in", "qty": "1", "idem": bad}, headers=H)
chk(qty(TEE) == before + 6, "a refused change does not use its key up")

# --------------------------------------------------------- new product twice
key = secrets.token_hex(12)
form = {"sku": "CHARGER", "name": "Wall charger", "price": "55000", "cost": "20000", "qty": "4", "low_stock_at": "1", "idem": key}
for _ in range(2):
    c.post("/inventory/new", data=form, headers=H)
chk(sql("SELECT COUNT(*) FROM products WHERE sku='CHARGER'")[0][0] == 1, "the same new-product form twice adds one product")
form2 = dict(form, idem=secrets.token_hex(12))
r = c.post("/inventory/new", data=form2, headers=H)
chk("That SKU already exists." in r.get_data(as_text=True), "a new form with a taken SKU is still refused as a duplicate SKU")

# ------------------------------------------------------------- refund twice
with c.session_transaction() as s:
    s["cart"] = {str(JEAN): 2}
    s["payments"] = [{"method": "cash", "amount": 80000, "note": ""}]
r = c.post("/pos/checkout", headers=H)
sid = int(r.headers["Location"].rstrip("/").split("/")[-1])
li = sql("SELECT id FROM sale_items WHERE sale_id=?", (sid,))[0][0]
q0 = qty(JEAN)
key = secrets.token_hex(12)
for _ in range(2):
    r = c.post(f"/sales/{sid}/refund", data={f"qty_{li}": "1", "method": "cash", "restock": "1", "idem": key}, headers=H)
chk(sql("SELECT COUNT(*) FROM refunds WHERE sale_id=?", (sid,))[0][0] == 1, "the same refund twice is made once")
chk(qty(JEAN) == q0 + 1, "and restocks once", (q0, qty(JEAN)))

# -------------------------------------------------------------- import twice
key = secrets.token_hex(12)
body = json.dumps({"rows": [["Name", "SKU", "Price", "Qty"], ["Screen guard", "GUARD", "30000", "5"]], "header": 0,
                   "mapping": {"0": "name", "1": "sku", "2": "price", "3": "qty"}, "update_existing": True,
                   "qty_mode": "add", "filename": "guards.xlsx", "idem": key})
for _ in range(2):
    r = c.post("/inventory/import/apply", data=body, headers=dict(H, **{"Content-Type": "application/json"}))
    chk(r.status_code == 200 and r.get_json().get("ok"), "import answers ok", r.get_data(as_text=True)[:160])
chk(sql("SELECT qty FROM products WHERE sku='GUARD'") == [(5,)], "the same import twice adds stock once",
    sql("SELECT qty FROM products WHERE sku='GUARD'"))

DB.unlink(missing_ok=True)
print("\n" + ("ALL OK" if not fails else f"{len(fails)} FAILED: {fails}"))
sys.exit(1 if fails else 0)
