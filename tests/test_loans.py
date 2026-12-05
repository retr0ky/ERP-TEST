"""Internal loans (дотоод зээл) to stalls, and the inventory Excel export.

Run: python3 tests/test_loans.py
"""
import io
import os
import pathlib
import sqlite3
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["ERP_DB"] = str(HERE / "test_loans.db")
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


def qa(sql, args=()):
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

run("INSERT INTO products (name, sku, cost, price, qty, active) VALUES ('Mug', 'MUG1', 6000, 10000, 10, 1)")
run("INSERT INTO products (name, sku, cost, price, qty, active) VALUES ('Tea', 'TEA1', 3000, 7000, 10, 1)")
run("INSERT INTO users (username, pass_hash, role) VALUES ('cash', 'x', 'cashier')")
MUG = q1("SELECT id FROM products WHERE name='Mug'")[0]
TEA = q1("SELECT id FROM products WHERE name='Tea'")[0]
ADMIN = q1("SELECT id FROM users WHERE username='admin'")[0]
CASH = q1("SELECT id FROM users WHERE username='cash'")[0]


def client(admin=True, **sess):
    c = A.app.test_client()
    with c.session_transaction() as s:
        s.update(csrf="tok", authed=True, uid=ADMIN if admin else CASH, cart={}, sets={}, payments=[])
        if admin:
            s["admin_until"] = time.time() + 600
        s.update(sess)
    return c


def post(c, url, data=None):
    return c.post(url, data=data or {}, headers={"X-CSRF-Token": "tok"})


def stock(pid):
    return q1("SELECT qty FROM products WHERE id=?", (pid,))[0]


# ================================================================ Task 1: schema + stalls
tables = {r[0] for r in qa("SELECT name FROM sqlite_master WHERE type='table'")}
for t in ("stalls", "loans", "loan_items", "loan_payments", "loan_returns"):
    chk(t in tables, f"table {t} exists")
log_cols = {r[1] for r in qa("PRAGMA table_info(inventory_logs)")}
chk("loan_id" in log_cols, "inventory_logs has loan_id")
item_cols = {r[1] for r in qa("PRAGMA table_info(loan_items)")}
chk({"retail", "price", "returned_qty"} <= item_cols, "loan_items keeps retail, price, returned_qty", item_cols)

r = post(client(), "/loans/stalls/new", {"name": "Лангуу 1", "contact": "99112233"})
chk(r.status_code == 302, "admin adds a stall", r.status_code)
chk(q1("SELECT COUNT(*) FROM stalls WHERE name='Лангуу 1'")[0] == 1, "stall row saved")
post(client(), "/loans/stalls/new", {"name": "Лангуу 1"})
chk(q1("SELECT COUNT(*) FROM stalls")[0] == 1, "duplicate stall name refused")
post(client(), "/loans/stalls/new", {"name": "  "})
chk(q1("SELECT COUNT(*) FROM stalls")[0] == 1, "blank stall name refused")
r = post(client(admin=False), "/loans/stalls/new", {"name": "Cashier stall"})
chk(r.status_code == 401 and q1("SELECT COUNT(*) FROM stalls")[0] == 1, "cashier cannot add stalls",
    r.status_code)
post(client(), "/loans/stalls/new", {"name": "Лангуу 2"})
S1 = q1("SELECT id FROM stalls WHERE name='Лангуу 1'")[0]
S2 = q1("SELECT id FROM stalls WHERE name='Лангуу 2'")[0]
post(client(), f"/loans/stalls/{S2}", {"name": "Лангуу 2", "contact": "", "note": ""})
chk(q1("SELECT active FROM stalls WHERE id=?", (S2,))[0] == 1, "saving a stall's details leaves it in use")
run("UPDATE stalls SET active = 0 WHERE id = ?", (S2,))
with A.app.test_request_context():
    act = [s["id"] for s in A.stall_rows(active_only=True)]
    every = [s["id"] for s in A.stall_rows()]
chk(act == [S1] and set(every) == {S1, S2}, "inactive stalls hidden from active list", (act, every))
r = client(admin=False).get("/loans/stalls")
chk(r.status_code == 200 and "Лангуу 1" in r.get_data(as_text=True), "stall list visible to staff")

# ================================================================ Task 2: lend from the till
def lend(cart, data, admin=False, sets=None):
    c = client(admin=admin, cart={str(k): v for k, v in cart.items()},
               sets={str(k): v for k, v in (sets or {}).items()})
    r = post(c, "/pos/lend", data)
    with c.session_transaction() as s:
        left = dict(s.get("cart") or {})
    return r, left


def loans_n():
    return q1("SELECT COUNT(*) FROM loans")[0]


sales_before = q1("SELECT COUNT(*) FROM sales")[0]
r, left = lend({MUG: 2}, {"stall_id": str(S1), "note": "for weekend"})
chk(r.status_code == 302 and "/loans/" in r.headers.get("Location", ""), "lend redirects to the loan",
    (r.status_code, r.headers.get("Location")))
L1 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
row = q1("SELECT ref, stall_id, total, repaid, status, note FROM loans WHERE id=?", (L1,))
chk(tuple(row) == ("LOAN-00001", S1, 20000, 0, "open", "for weekend"), "loan saved open at retail", row)
chk(stock(MUG) == 8, "lend takes stock off at once", stock(MUG))
log = q1("SELECT delta, reason, loan_id, sale_id FROM inventory_logs WHERE product_id=? ORDER BY id DESC", (MUG,))
chk(tuple(log) == (-2, "loan", L1, None), "lend writes a 'loan' stock log", log)
chk(left == {}, "cart emptied after lending", left)
chk(q1("SELECT COUNT(*) FROM sales")[0] == sales_before, "a loan is not a sale")
it = q1("SELECT product_id, retail, price, qty, line_total FROM loan_items WHERE loan_id=?", (L1,))
chk(tuple(it) == (MUG, 10000, 10000, 2, 20000), "loan line keeps retail and price", it)

# cashier can lend, with a lower agreed price
r, _ = lend({TEA: 3}, {"stall_id": str(S1), f"price_p{TEA}": "6000", "due_date": "2026-12-31"})
L2 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
chk(r.status_code == 302 and L2 != L1, "cashier can lend", r.status_code)
it = q1("SELECT retail, price, line_total FROM loan_items WHERE loan_id=?", (L2,))
chk(tuple(it) == (7000, 6000, 18000), "discounted price is stored next to retail", it)
chk(q1("SELECT total, due_date FROM loans WHERE id=?", (L2,))[:] == (18000, None),
    "loan total uses the agreed price; no due date any more")

# refusals leave everything untouched
n, mug = loans_n(), stock(MUG)
for bad in ("12000", "-1", "abc"):
    lend({MUG: 1}, {"stall_id": str(S1), f"price_p{MUG}": bad})
chk(loans_n() == n and stock(MUG) == mug, "price above retail, negative or junk is refused")
lend({MUG: 1}, {"stall_id": ""})
lend({MUG: 1}, {"stall_id": str(S2)})            # deactivated
lend({MUG: 1}, {"stall_id": "9999"})
chk(loans_n() == n and stock(MUG) == mug, "missing, inactive or unknown stall is refused")
html = client(admin=False, cart={str(MUG): 1}).get("/pos").get_data(as_text=True)
chk("lend-disc" not in html and 'name="due_date"' not in html, "lend panel: no % button, no due date")
r, left = lend({MUG: 50}, {"stall_id": str(S1)})
chk(loans_n() == n and stock(MUG) == mug and left == {str(MUG): 50}, "lend over stock refused, cart kept")
r, _ = lend({}, {"stall_id": str(S1)})
chk(loans_n() == n, "empty cart cannot be lent")

# race: the stock check passes, then another till takes the last units before the script runs
real_req = A.cart_requirements
A.cart_requirements = lambda e=None, s=None: (lambda t: (t[0], t[1], t[2], []))(real_req(e, s))
run("UPDATE products SET qty = 1 WHERE id = ?", (TEA,))
r, left = lend({TEA: 2}, {"stall_id": str(S1)})
A.cart_requirements = real_req
chk(loans_n() == n and stock(TEA) == 1 and left == {str(TEA): 2},
    "stock guard aborts a lend that would go negative; nothing written", (loans_n(), stock(TEA)))
run("UPDATE products SET qty = 7 WHERE id = ?", (TEA,))

# the till page offers the lend panel with active stalls only
html = client(admin=False, cart={str(MUG): 1}).get("/pos").get_data(as_text=True)
chk('action="/pos/lend"' in html and "Лангуу 1" in html and "Лангуу 2" not in html,
    "POS shows the lend panel with active stalls")

# ================================================================ Task 3: list, detail, repay, payoff
def repay(lid, amount, method="cash", paid_on="", admin=False, note=""):
    return post(client(admin=admin), f"/loans/{lid}/pay",
                {"amount": str(amount), "method": method, "paid_on": paid_on, "note": note})


def loan(lid):
    return q1("SELECT total, repaid, returned_amount, status, sale_id, closed_at FROM loans WHERE id=?", (lid,))


sales_n = q1("SELECT COUNT(*) FROM sales")[0]
r = repay(L1, 5000, paid_on="2026-12-01", note="first part")
chk(r.status_code == 302, "cashier records a repayment", r.status_code)
chk(loan(L1)[:4] == (20000, 5000, 0, "open"), "partial repayment keeps the loan open", loan(L1))
chk(q1("SELECT amount, method, paid_on, note FROM loan_payments WHERE loan_id=?", (L1,))[:]
    == (5000, "cash", "2026-12-01", "first part"), "repayment row saved with its date")
chk(q1("SELECT COUNT(*) FROM sales")[0] == sales_n, "partial repayment creates no sale")

for bad in ("0", "-1", "abc", "15001", ""):
    repay(L1, bad)
repay(L1, 1000, method="nosuch")
repay(L1, 1000, paid_on="05.12.2026")
chk(loan(L1)[1] == 5000 and q1("SELECT COUNT(*) FROM loan_payments WHERE loan_id=?", (L1,))[0] == 1,
    "bad amount, unknown method or bad date refused", loan(L1))

mug_before = stock(MUG)
r = repay(L1, 15000, method="bank")
row = loan(L1)
chk(row[1] == 20000 and row[3] == "paid" and row[4] and row[5], "last repayment closes the loan", row)
SALE = row[4]
sale = q1("SELECT total, paid, vat_amount, item_count, customer_note FROM sales WHERE id=?", (SALE,))
chk(sale[:4] == (20000, 20000, 0, 2), "payoff sale has the loan's total, no VAT", sale)
chk("LOAN-00001" in sale[4] and "Лангуу 1" in sale[4], "payoff sale names the loan and stall", sale[4])
chk([tuple(x) for x in qa("SELECT product_id, price, qty FROM sale_items WHERE sale_id=?", (SALE,))]
    == [(MUG, 10000, 2)], "payoff sale lines = what the stall kept")
chk(sorted(tuple(x) for x in qa("SELECT method, amount FROM payments WHERE sale_id=?", (SALE,)))
    == [("bank", 15000), ("cash", 5000)], "payoff sale payments = the repayments")
chk(stock(MUG) == mug_before, "payoff does not take stock a second time")
chk(q1("SELECT COUNT(*) FROM sales")[0] == sales_n + 1, "exactly one sale per paid-off loan")
r = repay(L1, 1)
chk(loan(L1)[1] == 20000, "a paid loan takes no more money")

d = client().get("/sales?format=json").get_json()
chk(d["total"] == 20000, "sales total counts the paid-off loan but not the open one", d["total"])

html = client(admin=False).get("/loans").get_data(as_text=True)
chk("LOAN-00002" in html and "LOAN-00001" not in html and "18,000" in html, "open tab lists open loans + balance")
html = client(admin=False).get("/loans?tab=closed").get_data(as_text=True)
chk("LOAN-00001" in html and "LOAN-00002" not in html, "closed tab lists paid loans")
html = client(admin=False).get(f"/loans/{L1}").get_data(as_text=True)
chk(f"/sales/{SALE}" in html and "first part" in html, "loan page links its sale and shows repayments")
chk(client().get("/loans/9999").status_code == 404, "unknown loan is a 404")

r = post(client(), f"/sales/{SALE}/void")
chk(stock(MUG) == mug_before and q1("SELECT voided_at FROM sales WHERE id=?", (SALE,))[0] is None,
    "a sale made from a loan cannot be voided - the stall still has the goods", stock(MUG))
html = client().get(f"/sales/{SALE}").get_data(as_text=True)
chk(f"/sales/{SALE}/void" not in html, "receipt of a loan sale offers no void button")

# ================================================================ Task 4: returns and cancel
def ret(lid, picks, admin=False):
    return post(client(admin=admin), f"/loans/{lid}/return", {f"ret_{k}": str(v) for k, v in picks.items()})


def item_of(lid):
    return q1("SELECT id FROM loan_items WHERE loan_id=? ORDER BY id", (lid,))[0]


run("UPDATE products SET qty = 10 WHERE id IN (?, ?)", (MUG, TEA))
L2_ITEM = item_of(L2)                                   # 3 x Tea at 6000, nothing paid
r = ret(L2, {L2_ITEM: 1})
chk(r.status_code == 302 and stock(TEA) == 11, "return puts the goods back in stock", stock(TEA))
chk(q1("SELECT returned_qty FROM loan_items WHERE id=?", (L2_ITEM,))[0] == 1, "line remembers what came back")
chk(loan(L2)[:4] == (18000, 0, 6000, "open"), "return lowers what the stall owes", loan(L2))
log = q1("SELECT delta, reason, loan_id FROM inventory_logs WHERE product_id=? ORDER BY id DESC", (TEA,))
chk(tuple(log) == (1, "loan return", L2), "return is in the stock log", log)
chk(q1("SELECT qty, amount FROM loan_returns WHERE loan_id=?", (L2,))[:] == (1, 6000), "return row saved")

ret(L2, {L2_ITEM: 3})
ret(L2, {L2_ITEM: -1})
ret(L2, {L2_ITEM: 0})
chk(stock(TEA) == 11 and loan(L2)[2] == 6000, "over-return, negative or empty return refused")

repay(L2, 10000)                                        # owes 2000 now, keeps 2 x 6000
ret(L2, {L2_ITEM: 1})
chk(stock(TEA) == 11 and loan(L2)[2] == 6000, "cannot return goods the stall has already paid for")

# the stall pays for one, then returns the other: the loan closes as a one-line sale
lend({MUG: 2}, {"stall_id": str(S1)})
L4 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
repay(L4, 10000)
mug = stock(MUG)
ret(L4, {item_of(L4): 1})
row = loan(L4)
chk(row[3] == "paid" and row[4], "return that clears the balance closes the loan", row)
chk([tuple(x) for x in qa("SELECT product_id, qty, line_total FROM sale_items WHERE sale_id=?", (row[4],))]
    == [(MUG, 1, 10000)] and stock(MUG) == mug + 1, "payoff sale holds only what the stall kept")

# a set on loan returns its parts; returning everything unpaid closes it with no sale
run("INSERT INTO sets (name, price, active) VALUES ('Mug+Tea', 15000, 1)")
SET = q1("SELECT id FROM sets WHERE name='Mug+Tea'")[0]
run("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, 1), (?, ?, 1)", (SET, MUG, SET, TEA))
mug, tea = stock(MUG), stock(TEA)
lend({}, {"stall_id": str(S1)}, sets={SET: 2})
L3 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
chk(stock(MUG) == mug - 2 and stock(TEA) == tea - 2 and loan(L3)[0] == 30000, "lending a set takes its parts")
sales_n = q1("SELECT COUNT(*) FROM sales")[0]
ret(L3, {item_of(L3): 2})
chk(stock(MUG) == mug and stock(TEA) == tea, "returning the set puts every part back")
chk(loan(L3)[3] == "cancelled" and loan(L3)[4] is None and q1("SELECT COUNT(*) FROM sales")[0] == sales_n,
    "everything returned, nothing paid: closed with no sale", loan(L3))

# cancel (admin, only before any payment)
lend({MUG: 3}, {"stall_id": str(S1)})
L5 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
mug = stock(MUG)
r = post(client(admin=False), f"/loans/{L5}/cancel")
chk(r.status_code == 401 and loan(L5)[3] == "open", "cashier cannot cancel a loan", r.status_code)
post(client(), f"/loans/{L5}/cancel")
chk(loan(L5)[3] == "cancelled" and stock(MUG) == mug + 3, "admin cancel returns all the goods", loan(L5))
chk(q1("SELECT reason FROM inventory_logs WHERE product_id=? ORDER BY id DESC", (MUG,))[0] == "loan cancelled",
    "cancel is in the stock log")
post(client(), f"/loans/{L5}/cancel")
chk(stock(MUG) == mug + 3, "cancelling twice changes nothing")
post(client(), f"/loans/{L2}/cancel")                  # has a repayment
chk(loan(L2)[3] == "open", "a loan with payments cannot be cancelled")
html = client(admin=False).get(f"/loans/{L2}").get_data(as_text=True)
chk(f'action="/loans/{L2}/return"' in html, "open loan page has the return form")

# ================================================================ Task 5: inventory Excel export
import openpyxl                                     # noqa: E402

run("UPDATE products SET barcode = '8650001', n_search = 'mug mug1 8650001' WHERE id = ?", (MUG,))
run("UPDATE products SET n_search = 'tea tea1' WHERE id = ?", (TEA,))
lend({MUG: 2}, {"stall_id": str(S1)})
mug = stock(MUG)
r = client(admin=False).get("/inventory/export.xlsx?q=mug")
chk(r.status_code == 200 and r.mimetype == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "export answers with an .xlsx file", (r.status_code, r.mimetype))
today = A.now_local()[:10]
chk(f"inventory-{today}.xlsx" in r.headers.get("Content-Disposition", ""), "file is named by date",
    r.headers.get("Content-Disposition"))
ws = openpyxl.load_workbook(io.BytesIO(r.data)).active
rows = [[c.value for c in row] for row in ws.iter_rows()]
chk(rows[0] == ["SKU", "Barcode", "Name", "Category", "Supplier", "Cost", "Price", "Qty", "On loan", "Stock value"],
    "header row", rows[0])
chk(len(rows) == 2 and rows[1] == ["MUG1", "8650001", "Mug", None, None, 6000, 10000, mug, 2, 6000 * mug],
    "filter applies; on-loan qty and stock value filled", (rows[1:], mug))
chk(ws["A1"].font.bold and ws.freeze_panes == "A2", "header is bold and frozen")
ws = openpyxl.load_workbook(io.BytesIO(client().get("/inventory/export.xlsx").data)).active
names = [row[2].value for row in ws.iter_rows(min_row=2)]
chk(sorted(names) == ["Mug", "Tea"], "no filter exports every active product", names)
c = client()
c.get("/lang/mn")
ws = openpyxl.load_workbook(io.BytesIO(c.get("/inventory/export.xlsx").data)).active
chk(ws["C1"].value == "Нэр", "headers follow the language", ws["C1"].value)
html = client().get("/inventory?q=mug").get_data(as_text=True)
chk("/inventory/export.xlsx?q=mug" in html, "inventory page links the export with its filters")

# ================================================================ final review fixes
# C1/I1: a request that read the loan before another change landed must not record on top of it
lend({TEA: 1}, {"stall_id": str(S1)})                 # 7000
L6 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
with A.app.test_request_context():
    stale = A.loan_or_404(L6)                          # balance 7000, as both tills saw it
real_loan = A.loan_or_404
repay(L6, 4000)                                        # till A commits first
A.loan_or_404 = lambda lid: dict(stale) if lid == L6 else real_loan(lid)
repay(L6, 3000)                                        # till B, stale: thinks 3000 leaves 4000 owed
A.loan_or_404 = real_loan
row = loan(L6)
chk(row[1] == 4000 and row[3] == "open", "stale repayment refused - no loan stuck open at 0", row)
repay(L6, 3000)
chk(loan(L6)[3] == "paid" and loan(L6)[4], "fresh repayment then closes it normally", loan(L6))

# I2: cancel that read the loan before a return landed must not restock twice
lend({MUG: 2, TEA: 1}, {"stall_id": str(S1)})
L7 = q1("SELECT id FROM loans ORDER BY id DESC")[0]
with A.app.test_request_context():
    stale = A.loan_or_404(L7)
    stale_items = A.loan_item_rows(A.db(), L7)
mug, tea = stock(MUG), stock(TEA)
mug_item = q1("SELECT id FROM loan_items WHERE loan_id=? AND product_id=?", (L7, MUG))[0]
ret(L7, {mug_item: 1})                                 # commits first
real_items = A.loan_item_rows
A.loan_or_404 = lambda lid: dict(stale) if lid == L7 else real_loan(lid)
A.loan_item_rows = lambda conn, lid: [dict(i) for i in stale_items] if lid == L7 else real_items(conn, lid)
post(client(), f"/loans/{L7}/cancel")
A.loan_or_404, A.loan_item_rows = real_loan, real_items
chk(stock(MUG) == mug + 1 and stock(TEA) == tea and loan(L7)[3] == "open",
    "stale cancel refused - no phantom stock", (stock(MUG) - mug, stock(TEA) - tea, loan(L7)))

# I3: text that looks like a formula is exported as plain text
run("UPDATE products SET name = '=HYPERLINK(\"http://x\",\"Mug\")', n_search = 'hyperlink' WHERE id = ?", (MUG,))
ws = openpyxl.load_workbook(io.BytesIO(client().get("/inventory/export.xlsx?q=hyperlink").data)).active
cell = ws["C2"]
chk(cell.data_type == "s" and cell.value == '=HYPERLINK("http://x","Mug")', "formula-like text stays text",
    (cell.data_type, cell.value))
run("UPDATE products SET name = 'Mug' WHERE id = ?", (MUG,))

# I1/M9: the money and lend buttons lock after the first click
html = client(admin=False).get(f"/loans/{L7}").get_data(as_text=True)
chk("data-once" in html, "loan forms lock on submit")
html = client(admin=False, cart={str(TEA): 1}).get("/pos").get_data(as_text=True)
chk('id="lend-form"' in html and "data-once" in html.split('id="lend-form"')[0][-300:] + html.split('id="lend-form"')[1][:50],
    "lend form locks on submit")

# ================================================================ small fixes after review
# stalls page header is not the cash-change word
c = client(); c.get("/lang/mn")
chk("Хариулт" not in c.get("/loans/stalls").get_data(as_text=True), "stalls page: no 'change' (cash) header")

# stock log: loan moves translated and linked to their loan
html = c.get("/logs").get_data(as_text=True)
chk(f'href="/loans/{L2}"' in html and "зээл" in html.lower() and ">loan return<" not in html,
    "stock log shows loan moves in Mongolian with a link")

# lend refuses while payments are already on the till
n = loans_n()
cl = client(admin=False, cart={str(TEA): 1}, payments=[{"method": "cash", "amount": 7000, "note": ""}])
post(cl, "/pos/lend", {"stall_id": str(S1)})
with cl.session_transaction() as sess:
    kept_pays = sess.get("payments")
chk(loans_n() == n and kept_pays, "lend refused while the till has payments; payments kept")

# a loan worth nothing is refused
lend({TEA: 1}, {"stall_id": str(S1), f"price_p{TEA}": "0"})
chk(loans_n() == n, "zero-total loan refused")
lend({TEA: 2, MUG: 1}, {"stall_id": str(S1), f"price_p{TEA}": "0"})
chk(loans_n() == n + 1, "a free line inside a paying loan is fine")
L8 = q1("SELECT id FROM loans ORDER BY id DESC")[0]

# repayments never offer note-only methods such as leasing
html = client(admin=False).get(f"/loans/{L8}").get_data(as_text=True)
chk('value="leasing"' not in html and 'value="cash"' in html, "leasing not offered for repayments")
repay(L8, 1000, method="leasing")
chk(loan(L8)[1] == 0, "leasing repayment refused")

# the stall list is cached: tapping the cart does not re-read stalls
calls = []
real_exec = A.DB.execute
A.DB.execute = lambda self, sql, args=(): (calls.append(sql), real_exec(self, sql, args))[1]
cl = client(admin=False, cart={str(TEA): 1})
cl.get("/pos")
calls.clear()
cl.post(f"/pos/add/{TEA}", headers={"X-CSRF-Token": "tok", "X-FX": "1"})
A.DB.execute = real_exec
chk(not any("FROM stalls" in s for s in calls), "cart tap does not query stalls", [s for s in calls if "stalls" in s])
post(client(), "/loans/stalls/new", {"name": "Лангуу 9"})
chk("Лангуу 9" in client(admin=False, cart={str(TEA): 1}).get("/pos").get_data(as_text=True),
    "a new stall shows in the lend panel straight away")

# ================================================================ loan page as a slip
html = client(admin=False).get(f"/loans/{L2}").get_data(as_text=True)
chk('class="receipt paper loan-slip"' in html, "loan page draws the loan as a slip")
chk(html.count('class="hist-row') == 2, "payments and returns in one history list",
    html.count('class="hist-row'))
html = client(admin=False).get("/loans").get_data(as_text=True)
chk("Pay by" not in html and "· late" not in html, "loans list has no due-date column")

# ================================================================ review fixes (round 2)
paysale = q1("SELECT sale_id FROM loans WHERE sale_id IS NOT NULL")[0]
html = client().get(f"/sales/{paysale}/refund").get_data(as_text=True)
box = html.split('name="restock"')[1][:60] if 'name="restock"' in html else ""
chk(box and "checked" not in box, "refunding a loan payoff sale does not tick 'back in stock' by default", box)
plain_sale = q1("SELECT id FROM sales WHERE id NOT IN (SELECT sale_id FROM loans WHERE sale_id IS NOT NULL)"
                " AND voided_at IS NULL AND refunded = 0 ORDER BY id DESC")
if plain_sale:
    html = client().get(f"/sales/{plain_sale[0]}/refund").get_data(as_text=True)
    chk("checked" in html.split('name="restock"')[1][:60], "an ordinary sale's refund still ticks it")
run("UPDATE products SET qty = qty + 5 WHERE id = ?", (TEA,))
lend({TEA: 1}, {"stall_id": str(S1)})
LF = q1("SELECT MAX(id) FROM loans")[0]
r = repay(LF, 100, paid_on="2099-01-01")
chk(q1("SELECT COUNT(*) FROM loan_payments WHERE loan_id=?", (LF,))[0] == 0, "a payment dated in the future is refused")
chk("stock_guards" and "returned_qty" in A.loan_cancel_guard_sql(), "cancel guard also checks returned quantities")

# ================================================================ deleting stalls
post(client(), "/loans/stalls/new", {"name": "Лангуу X"})
SX = q1("SELECT id FROM stalls WHERE name='Лангуу X'")[0]
r = post(client(admin=False), f"/loans/stalls/{SX}/delete")
chk(r.status_code == 401 and q1("SELECT COUNT(*) FROM stalls WHERE id=?", (SX,))[0] == 1, "cashier cannot delete a stall")
post(client(), f"/loans/stalls/{SX}/delete")
chk(q1("SELECT COUNT(*) FROM stalls WHERE id=?", (SX,))[0] == 0, "a stall with no loans is deleted outright")

post(client(), "/loans/stalls/new", {"name": "Лангуу Y"})
SY = q1("SELECT id FROM stalls WHERE name='Лангуу Y'")[0]
run("UPDATE products SET qty = qty + 5 WHERE id = ?", (MUG,))
lend({MUG: 1}, {"stall_id": str(SY)})
LY = q1("SELECT id FROM loans WHERE stall_id=?", (SY,))[0]
post(client(), f"/loans/stalls/{SY}/delete")
chk(q1("SELECT active FROM stalls WHERE id=?", (SY,))[0] == 1, "a stall with an open loan cannot be deleted")
repay(LY, q1("SELECT total FROM loans WHERE id=?", (LY,))[0])
chk(q1("SELECT status FROM loans WHERE id=?", (LY,))[0] == "paid", "stall Y's loan paid off")
post(client(), f"/loans/stalls/{SY}/delete")
chk(q1("SELECT active FROM stalls WHERE id=?", (SY,))[0] == 0, "a stall with past loans is hidden, not erased")
html = client().get("/loans/stalls").get_data(as_text=True)
chk("Лангуу Y" not in html, "deleted stall leaves the stalls page")
html = client().get(f"/loans/{LY}").get_data(as_text=True)
chk("Лангуу Y" in html, "its old loans still show its name")
post(client(), "/loans/stalls/new", {"name": "Лангуу Y", "contact": "88001122"})
chk(q1("SELECT COUNT(*), active, contact FROM stalls WHERE name='Лангуу Y'")[:] == (1, 1, "88001122"),
    "adding a deleted stall's name again brings it back")
html = client().get("/loans/stalls").get_data(as_text=True)
chk('name="active"' not in html and "/delete" in html, "stalls page has a delete button, no active checkbox")

# ================================================================ end
if DB.exists():
    DB.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
