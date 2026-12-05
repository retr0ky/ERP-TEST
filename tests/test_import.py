"""Importing products from the shop's own Excel file, through the app (read -> check -> apply).

Run: python3 tests/test_import.py
"""
import io
import json
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_import.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

import app as A                                    # noqa: E402
from openpyxl import Workbook, load_workbook       # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:300]) if extra else ""))
    if not cond:
        fails.append(label)


def q(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        return c.execute(sql, args).fetchall()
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
run("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
run("INSERT INTO categories (name) VALUES ('CPU')")
run("INSERT INTO products (name, sku, price, cost, qty, active, n_search, n_sku, category_id)"
    " VALUES ('Intel i5 13400', 'CPU-1', 560000, 500000, 4, 1, 'intel i5 13400 cpu-1', 'cpu-1', 1)")
ADMIN = q("SELECT id FROM users WHERE username='admin'")[0][0]
CASH = q("SELECT id FROM users WHERE username='cash'")[0][0]


def client(admin=True):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN if admin else CASH)
    return c


def xlsx(rows):
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


H = {"X-CSRF-Token": "tok", "X-Requested-With": "xhr"}
FILE = [
    ["Үлдэгдлийн тайлан"],
    ["№", "Код", "Барааны нэр", "Ангилал", "Авсан үнэ", "Зарах үнэ", "Үлдэгдэл"],
    [1, "cpu-1", "Intel Core i5 13400", "CPU", "500,000", "580,000₮", 6],
    [2, None, "RTX 5060", "Видео карт", 1700000, 1900000, "3ш"],
    [3, None, "Монитор 27", "дэлгэц", None, "650 000", 2],
    [4, None, "Broken", None, None, "abc", 1],
    ["", "Нийт", None, None, None, None, 12],
]

# ------------------------------------------------------------------ page + admin only
chk(client(False).get("/inventory/import").status_code == 401, "cashier gets the PIN prompt for the import page")
r = client(False).post("/inventory/import/read", data={"file": (io.BytesIO(xlsx(FILE)), "a.xlsx")}, headers=H)
chk(r.status_code == 401, "cashier cannot send a file")
html = client().get("/inventory/import").get_data(as_text=True)
chk('id="imp-file"' in html, "admin sees the import page")
chk("/inventory/import" in client().get("/inventory").get_data(as_text=True), "inventory has an import button")
t = client().get("/inventory/import/template.xlsx")
ws = load_workbook(io.BytesIO(t.data)).active
chk(t.status_code == 200 and [c.value for c in ws[1]][:3] == ["Name", "SKU", "Barcode"], "a blank template can be downloaded",
    [c.value for c in ws[1]])

# ------------------------------------------------------------------ read
r = client().post("/inventory/import/read", data={"file": (io.BytesIO(xlsx(FILE)), "shop.xlsx")}, headers=H)
d = r.get_json()
chk(r.status_code == 200 and d["ok"], "the file is read", d)
sh = d["sheets"][0]
chk(sh["header"] == 1, "header row found under the title", sh["header"])
want = {"1": "sku", "2": "name", "3": "category", "4": "cost", "5": "price", "6": "qty"}
chk(sh["mapping"] == want, "columns guessed", sh["mapping"])
r = client().post("/inventory/import/read", data={"file": (io.BytesIO(b"%PDF"), "x.pdf")}, headers=H)
chk(r.status_code == 400 and "Excel" in r.get_json()["error"], "a PDF is refused with a clear message", r.get_json())


def body(**kw):
    b = {"rows": sh["rows"], "header": sh["header"], "mapping": want, "update_existing": True, "qty_mode": "set",
         "filename": "shop.xlsx"}
    b.update(kw)
    return json.dumps(b)


# ------------------------------------------------------------------ check (nothing written)
r = client().post("/inventory/import/check", data=body(), headers=dict(H, **{"Content-Type": "application/json"}))
d = r.get_json()
chk(d["summary"]["new"] == 2 and d["summary"]["update"] == 1 and d["summary"]["error"] == 1,
    "check: 2 new, 1 update, 1 error", d["summary"])
chk(q("SELECT COUNT(*) FROM products")[0][0] == 1, "check writes nothing")

# ------------------------------------------------------------------ apply
r = client().post("/inventory/import/apply", data=body(), headers=dict(H, **{"Content-Type": "application/json"}))
d = r.get_json()
chk(r.status_code == 200 and d["ok"], "apply ok", d)
rows = {n: (sku, price, cost, qty, cat, act) for n, sku, price, cost, qty, cat, act in q(
    "SELECT p.name, p.sku, p.price, p.cost, p.qty, c.name, p.active FROM products p"
    " LEFT JOIN categories c ON c.id = p.category_id")}
chk(rows.get("Intel Core i5 13400") == ("CPU-1", 580000, 500000, 6, "CPU", 1), "existing product updated by code",
    rows.get("Intel Core i5 13400"))
chk(rows.get("RTX 5060") == (None, 1900000, 1700000, 3, "Видео карт", 1), "new product with a new category", rows.get("RTX 5060"))
chk(rows.get("Монитор 27") and rows["Монитор 27"][4] == "дэлгэц" and rows["Монитор 27"][2] == 0, "no cost -> 0")
chk("Broken" not in rows and "Нийт" not in rows, "the error row and the total line are not imported")
chk(q("SELECT COUNT(*) FROM categories WHERE name = 'CPU'")[0][0] == 1, "an existing category is reused, not doubled")
logs = q("SELECT p.name, l.old_qty, l.new_qty, l.delta, l.reason FROM inventory_logs l JOIN products p ON p.id = l.product_id ORDER BY l.id")
chk(("Intel Core i5 13400", 4, 6, 2, "imported from Excel") in logs and ("RTX 5060", 0, 3, 3, "imported from Excel") in logs,
    "every stock change is in the stock log", logs)
n_search = q("SELECT n_search FROM products WHERE name = 'RTX 5060'")[0][0]
chk("rtx 5060" in n_search, "new products can be found by the till's search", n_search)

# ------------------------------------------------------------------ running it again changes nothing
r = client().post("/inventory/import/check", data=body(), headers=dict(H, **{"Content-Type": "application/json"}))
chk(r.get_json()["summary"]["same"] == 3, "importing the same file again: everything already matches", r.get_json()["summary"])

# ------------------------------------------------------------------ a delivery adds to stock
r = client().post("/inventory/import/apply", data=body(qty_mode="add"), headers=dict(H, **{"Content-Type": "application/json"}))
chk(q("SELECT qty FROM products WHERE name='RTX 5060'")[0][0] == 6, "'delivery' mode adds the file's quantities", r.get_json())

# ------------------------------------------------------------------ the columns are remembered
odd = [["Бараа нэр", "Ширхэг", "X үнэ"], ["Test", 1, 100]]
r = client().post("/inventory/import/read", data={"file": (io.BytesIO(xlsx(odd)), "o.xlsx")}, headers=H)
s0 = r.get_json()["sheets"][0]
mine = {"0": "name", "1": "qty", "2": "cost"}                # the user says "X үнэ" is the cost
b = json.dumps({"rows": s0["rows"], "header": s0["header"], "mapping": mine, "update_existing": True,
                "qty_mode": "set", "filename": "o.xlsx"})
client().post("/inventory/import/apply", data=b, headers=dict(H, **{"Content-Type": "application/json"}))
r = client().post("/inventory/import/read", data={"file": (io.BytesIO(xlsx(odd)), "o2.xlsx")}, headers=H)
s1 = r.get_json()["sheets"][0]
chk(s1["mapping"] == mine and s1.get("remembered"), "next time the same layout comes back with the user's choices", s1)

# ------------------------------------------------------------------ bad input
for bad, label in ((body(mapping={"1": "name", "2": "name"}), "the same field on two columns"),
                   (body(header=999), "a header row that is not there"),
                   (body(mapping={"9": "nonsense"}), "an unknown field"),
                   ("not json", "a body that is not JSON")):
    r = client().post("/inventory/import/check", data=bad, headers=dict(H, **{"Content-Type": "application/json"}))
    chk(r.status_code == 400, f"refused: {label}", r.status_code)
r = client().post("/inventory/import/apply", data=body(mapping={"4": "cost"}),
                  headers=dict(H, **{"Content-Type": "application/json"}))
chk(r.status_code == 400 and "name" in r.get_json()["error"].lower(), "a name column is required", r.get_json())

# ------------------------------------------------------------------ a big file: every group keeps rows in the preview
big = [["Нэр", "Үнэ", "Тоо"]] + [[f"Bulk item {i}", 1000 + i, 1] for i in range(400)] + [["RTX 5060", 2500000, 1]]
r = client().post("/inventory/import/check", data=json.dumps({"rows": big, "header": 0,
                  "mapping": {"0": "name", "1": "price", "2": "qty"}, "update_existing": True, "qty_mode": "set"}),
                  headers=dict(H, **{"Content-Type": "application/json"}))
d = r.get_json()
groups = {}
for row in d["rows"]:
    groups[row["status"]] = groups.get(row["status"], 0) + 1
chk(d["summary"]["new"] == 400 and groups.get("new") == 300 and groups.get("update") == 1,
    "a big file still shows the update row after 300 new ones", (d["summary"], groups))

# ------------------------------------------------------------------ low-stock notice on the inventory page
n_low = q("SELECT COUNT(*) FROM products WHERE active = 1 AND qty <= low_stock_at")[0][0]
html = client().get("/inventory?q=zzzz-nothing").get_data(as_text=True)
chk(n_low > 0 and 'id="low-alert"' in html and f"<b>{n_low}</b>" in html,
    "the inventory page says how many products are running low, whatever is searched", n_low)
html = client().get("/inventory?low=1").get_data(as_text=True)
chk('id="low-alert"' not in html, "no notice while the low-stock list is already shown")
run("UPDATE products SET qty = 100")
chk('id="low-alert"' not in client().get("/inventory").get_data(as_text=True), "no notice when nothing is low")

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
