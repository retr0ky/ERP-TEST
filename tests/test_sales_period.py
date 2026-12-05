"""Sales by day / date range, the month calendar's daily totals, and the sales Excel export.

Run: python3 tests/test_sales_period.py
"""
import io
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_sales_period.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

DB = pathlib.Path(os.environ["ERP_DB"])
if DB.exists():
    DB.unlink()

import app as A                                    # noqa: E402
from openpyxl import load_workbook                 # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:300]) if extra else ""))
    if not cond:
        fails.append(label)


def run(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def q1(sql, args=()):
    c = sqlite3.connect(str(DB))
    try:
        return c.execute(sql, args).fetchone()
    finally:
        c.close()


with A.app.app_context():
    A.init_db()
run("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
ADMIN = q1("SELECT id FROM users WHERE username='admin'")[0]
CASH = q1("SELECT id FROM users WHERE username='cash'")[0]


def sale(sid, when, total, pays, voided=None, refunded=0, discount=0, note=None, items=(("Mug", 1),)):
    run("INSERT INTO sales (id, ref, total, paid, item_count, created_at, voided_at, refunded, discount, customer_note,"
        " n_search) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sid, f"SALE-{sid:05d}", total, total, sum(q for _, q in items), when, voided, refunded, discount, note,
         f"sale-{sid:05d}"))
    for method, amount in pays:
        run("INSERT INTO payments (sale_id, method, amount) VALUES (?, ?, ?)", (sid, method, amount))
    left = total
    for i, (name, qty) in enumerate(items):
        lt = left if i == len(items) - 1 else total // len(items)
        left -= lt
        run("INSERT INTO sale_items (sale_id, name, price, qty, line_total, discount, n_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sid, name, lt // qty, qty, lt, discount if i == 0 else 0, name.lower()))


sale(1, "2026-11-30 18:00:00", 5000, [("cash", 5000)])
sale(2, "2026-12-01 09:15:00", 10000, [("cash", 4000), ("card", 6000)], items=(("Mug", 1), ("Tea", 2)))
sale(3, "2026-12-01 23:59:59", 20000, [("card", 20000)], discount=2000, note="=HYPERLINK(\"x\")")
sale(4, "2026-12-01 12:00:00", 7000, [("cash", 7000)], voided="2026-12-01 12:05:00")
sale(5, "2026-12-03 10:00:00", 8000, [("bank", 8000)], refunded=3000)
sale(6, "2026-12-05 08:00:00", 9000, [("cash", 9000)])
sale(7, "2026-12-04 11:00:00", 12000, [("card", 3000), ("cash", 10000)])
run("UPDATE sales SET paid = 13000, change = 1000 WHERE id = 7")     # 1,000 handed back in cash


def client(admin=False):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN if admin else CASH)
    return c


def j(url, admin=True):
    return client(admin).get(url).get_json()


# ---------------------------------------------------------------- one day
d = j("/sales?format=json&from=2026-12-01&to=2026-12-01")
ids = sorted(r["id"] for r in d["rows"])
chk(ids == [2, 3, 4], "one day: every sale of 1 Dec, from 00:00 to 23:59:59 (voided listed too)", ids)
chk(d["total"] == 30000 and d["count"] == 3, "the day's total leaves the voided sale out", (d["total"], d["count"]))
per = d.get("period") or {}
methods = {m["key"]: m["amount"] for m in per.get("methods", [])}
chk(methods == {"cash": 4000, "card": 26000}, "the day's money split by payment type (voided not counted)", per)
chk(per.get("sales") == 2, "the day counts 2 real sales", per)

# ------------------------------------------------------------------ a range
d = j("/sales?format=json&from=2026-12-01&to=2026-12-03")
chk(sorted(r["id"] for r in d["rows"]) == [2, 3, 4, 5], "a range covers both end days")
chk(d["total"] == 35000, "range total is after refunds", d["total"])
chk((d.get("period") or {}).get("refunded") == 3000, "the range shows what was refunded", d.get("period"))
d2 = j("/sales?format=json&from=2026-12-03&to=2026-12-01")
chk(sorted(r["id"] for r in d2["rows"]) == [2, 3, 4, 5], "a range typed backwards still works")
d = j("/sales?format=json&from=2026-13-45")
chk(len(d["rows"]) == 7 and not d.get("period"), "a broken date is ignored, not an error", len(d["rows"]))
d = j("/sales?format=json")
chk(len(d["rows"]) == 7 and not d.get("period"), "no dates: all sales, as before")
d = j("/sales?format=json&from=2026-12-04&to=2026-12-04")
methods = {m["key"]: m["amount"] for m in d["period"]["methods"]}
chk(methods == {"card": 3000, "cash": 9000}, "change handed back comes off cash, so the split adds up to the takings",
    methods)

# --------------------------------------------- dates combine with search and Discounted
d = j("/sales?format=json&from=2026-12-01&to=2026-12-01&disc=1")
chk([r["id"] for r in d["rows"]] == [3], "Discounted inside a day")
d = j("/sales?format=json&from=2026-12-01&to=2026-12-01&q=tea")
chk([r["id"] for r in d["rows"]] == [2], "search inside a day")

html = client(True).get("/sales?from=2026-12-01&to=2026-12-01").get_data(as_text=True)
chk('id="sales-period"' in html and "period-chips" in html, "the page has the period buttons and summary")
chk("from=2026-12-01" in html and "export.xlsx" in html, "admin sees the Excel link carrying the dates")
html = client(False).get("/sales").get_data(as_text=True)
chk('id="sales-xlsx"' not in html, "cashier does not see the Excel button")
chk("period-chips" in html, "cashier still has the calendar and day buttons")

# ------------------------------------------------------------- the calendar's month
d = j("/sales/days?month=2026-12", admin=False)
days = d.get("days", {})
chk(days.get("2026-12-01") == {"n": 2, "t": 30000}, "calendar: 1 Dec = 2 sales, 30,000 (voided left out)", days)
chk(days.get("2026-12-03") == {"n": 1, "t": 5000}, "calendar: 3 Dec net of the refund", days.get("2026-12-03"))
chk("2026-11-30" not in days and "2026-12-02" not in days, "calendar: only that month, only days with sales")
chk(client().get("/sales/days?month=junk").status_code == 400, "calendar: a broken month is refused")

# ------------------------------------------------------------------- Excel
r = client(False).get("/sales/export.xlsx")
chk(r.status_code != 200 or "spreadsheet" not in (r.mimetype or ""), "cashier cannot download sales", r.status_code)
c = client(False)
with c.session_transaction() as s:
    s["admin_until"] = time.time() + 600
r = c.get("/sales/export.xlsx?from=2026-12-01&to=2026-12-03")
chk(r.status_code == 200 and "spreadsheet" in r.mimetype, "admin (or a PIN-unlocked cashier) downloads it", r.status_code)
chk("sales-2026-12-01_2026-12-03.xlsx" in r.headers.get("Content-Disposition", ""), "file name shows the period",
    r.headers.get("Content-Disposition"))
wb = load_workbook(io.BytesIO(r.data))
chk(len(wb.sheetnames) == 2, "two sheets: sales and items", wb.sheetnames)
ws = wb.worksheets[0]
head = [c.value for c in ws[1]]
rows = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
body = [r for r in rows if r[0] and str(r[0]).startswith("SALE-")]
chk(sorted(r[0] for r in body) == ["SALE-00002", "SALE-00003", "SALE-00004", "SALE-00005"],
    "sales sheet: one row per sale in the period", [r[0] for r in body])
col = {h: i for i, h in enumerate(head)}
for h in ("Date", "Time", "Total", "Refunded", "Net", "Discount", "Cash", "Credit card", "Bank transfer", "Status"):
    chk(h in col, f"sales sheet has a {h} column", head)
by = {r[0]: r for r in body}
chk(by["SALE-00002"][col["Cash"]] == 4000 and by["SALE-00002"][col["Credit card"]] == 6000,
    "split payment lands in its method columns")
chk(by["SALE-00004"][col["Status"]] == "Voided" and by["SALE-00004"][col["Net"]] == 0, "voided sale marked, net 0")
chk(by["SALE-00005"][col["Net"]] == 5000 and by["SALE-00005"][col["Status"]] == "Part refund", "refund shown")
tot = rows[-1]
chk(tot[col["Net"]] == 35000, "totals row: net takings of the period", tot)
note_cell = ws.cell(row=2 + [r[0] for r in rows].index("SALE-00003"), column=len(head))
chk(any(isinstance(v, str) and v.startswith("=HYPERLINK") for v in by["SALE-00003"]), "customer note kept")
chk(all(c.data_type != "f" for row in ws.iter_rows() for c in row), "nothing typed by staff runs as a formula")
r = c.get("/sales/export.xlsx?from=2026-12-04&to=2026-12-04")
w7 = load_workbook(io.BytesIO(r.data)).worksheets[0]
h7 = [c.value for c in w7[1]]
r7 = [c.value for c in w7[2]]
chk(r7[h7.index("Cash")] == 9000 and r7[h7.index("Credit card")] == 3000, "Excel: cash is net of the change too", r7)
c = client(False)
r = c.get("/sales/export.xlsx?from=2026-12-01&to=2026-12-01")
page = r.get_data(as_text=True)
chk(r.status_code == 401 and 'action="/sales/export.xlsx?from=2026-12-01&amp;to=2026-12-01"' in page,
    "the PIN prompt sends the PIN back to the same file, dates kept", page[page.find("<form"):page.find("<form") + 120])
r = c.post("/sales/export.xlsx?from=2026-12-01&to=2026-12-01", data={"csrf": "tok", "admin_pin": "pinpass"})
chk(r.status_code in (302, 303) and "from=2026-12-01" in r.headers.get("Location", ""),
    "after the PIN it goes on to the download, dates kept", (r.status_code, r.headers.get("Location")))
items = [[c.value for c in row] for row in wb.worksheets[1].iter_rows(min_row=2)]
chk(len(items) == 5 and {r[0] for r in items} == {"SALE-00002", "SALE-00003", "SALE-00004", "SALE-00005"},
    "items sheet: one row per line sold", items)

if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
