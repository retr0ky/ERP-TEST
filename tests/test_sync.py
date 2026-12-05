"""sync_to_turso.py: moving a shop's database into a new hosted one (rehearsed on local files).

Run: python3 tests/test_sync.py
"""
import contextlib
import io
import os
import pathlib
import sqlite3
import sys

HERE = pathlib.Path(__file__).resolve().parent
os.environ["TURSO_URL"] = ""
os.environ["TURSO_TOKEN"] = ""
os.environ["ERP_DB"] = str(HERE / "test_sync_src.db")
os.environ["ERP_PASSWORD"] = "shoppass"
os.environ["ERP_ADMIN_PASSWORD"] = "pinpass"
os.environ["ERP_DEBUG"] = "0"
sys.path.insert(0, str(HERE.parent))

SRC = pathlib.Path(os.environ["ERP_DB"])
DST = HERE / "test_sync_dst.db"
for f in (SRC, DST):
    if f.exists():
        f.unlink()

import app as A                                    # noqa: E402
import sync_to_turso as S                          # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:300]) if extra else ""))
    if not cond:
        fails.append(label)


def q(path, sql, args=()):
    c = sqlite3.connect(str(path))
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def sync(*extra):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        S.main(["--source", str(SRC), "--target", str(DST), *extra])
    return out.getvalue()


# ------------------------------------------------- a source shop with every kind of row
with A.app.app_context():
    A.init_db()
c = sqlite3.connect(str(SRC))
c.executescript("""
UPDATE users SET last_login = '2026-12-01 09:00' WHERE username = 'admin';
INSERT INTO users (username, pass_hash, role) VALUES ('kassa', 'h-kassa', 'cashier');
INSERT INTO categories (id, name) VALUES (3, 'Сэнс');
INSERT INTO suppliers (id, name) VALUES (2, 'Нийлүүлэгч');
INSERT INTO products (id, name, price, qty, n_search, category_id) VALUES (7, 'RGB сэнс', 15000, 40, 'rgb сэнс', 3);
INSERT INTO sets (id, name, price) VALUES (4, 'Combo', 25000);
INSERT INTO set_products (set_id, product_id, qty) VALUES (4, 7, 2);
INSERT INTO sales (id, ref, total, paid, item_count, discount) VALUES (30, 'S-30', 13000, 13000, 1, 2000);
INSERT INTO sale_items (id, sale_id, product_id, name, price, qty, line_total, discount)
    VALUES (50, 30, 7, 'RGB сэнс', 15000, 1, 13000, 2000);
INSERT INTO payments (sale_id, method, amount) VALUES (30, 'cash', 13000);
INSERT INTO refunds (id, sale_id, amount, method, created_at) VALUES (5, 30, 1000, 'cash', '2026-12-02');
INSERT INTO refund_items (refund_id, sale_item_id, qty, amount) VALUES (5, 50, 1, 1000);
INSERT INTO warranty_lines (sale_id, line_key, serial) VALUES (30, 'i50', 'SN-1');
INSERT INTO settings (key, value) VALUES ('shop_name', 'Customer Shop');
INSERT INTO held_carts (label, data) VALUES ('later', '{}');
INSERT INTO inventory_logs (product_id, delta, reason) VALUES (7, 40, 'import');
INSERT INTO stalls (id, name) VALUES (9, 'Лангуу 1');
INSERT INTO loans (id, ref, stall_id, total, created_at) VALUES (11, 'L-11', 9, 15000, '2026-12-03');
INSERT INTO loan_items (id, loan_id, product_id, name, retail, price, qty, line_total)
    VALUES (12, 11, 7, 'RGB сэнс', 15000, 15000, 1, 15000);
INSERT INTO loan_payments (loan_id, method, amount, paid_on, created_at) VALUES (11, 'cash', 5000, '2026-12-03', '2026-12-03');
INSERT INTO loan_returns (loan_id, loan_item_id, qty, amount, created_at) VALUES (11, 12, 0, 0, '2026-12-03');
-- leftovers from an older build: a table and an FK column the new schema no longer has
CREATE TABLE locations (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
INSERT INTO locations (id, name) VALUES (1, 'Front');
ALTER TABLE products ADD COLUMN location_id INTEGER REFERENCES locations(id);
UPDATE products SET location_id = 1;
""")
c.commit()
c.close()

# an older source file: its schema marker says v1 - copying must not upgrade it in place
c = sqlite3.connect(str(SRC))
c.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
c.commit()
c.close()
import hashlib                                     # noqa: E402
SRC_HASH = hashlib.sha256(SRC.read_bytes()).hexdigest()

# ---------------------------------------------------- every data table is in the copy
tables = S.data_tables(S.open_sqlite(SRC))
for t in ("users", "settings", "refunds", "refund_items", "warranty_lines",
          "stalls", "loans", "loan_items", "loan_payments", "loan_returns", "products", "sales"):
    chk(t in tables, f"{t} is copied")
chk(not {"meta", "login_throttle", "stock_guards"} & set(tables), "bookkeeping tables are skipped")
out = sync("--dry-run")
chk("locations: not on the target" in out, "an old table the new schema dropped is skipped, not an error", out[-300:])
chk(tables.index("stalls") < tables.index("loans") < tables.index("loan_items") < tables.index("loan_returns")
    and tables.index("sales") < tables.index("refunds") < tables.index("refund_items"),
    "parents come before the rows that point at them", tables)

# ---------------------------------------------------------------- dry run changes nothing
chk("dry run" in out and "Would add" in out, "dry run says what it would do", out[-300:])
chk(q(DST, "SELECT COUNT(*) FROM products")[0][0] == 0, "dry run leaves the target empty")

# --------------------------------------------- a real copy into a brand-new database
out = sync()
for t, n in (("products", 1), ("categories", 1), ("sales", 1), ("sale_items", 1), ("refunds", 1),
             ("refund_items", 1), ("warranty_lines", 1), ("stalls", 1), ("loans", 1), ("loan_items", 1),
             ("loan_payments", 1), ("loan_returns", 1), ("held_carts", 1), ("set_products", 1)):
    got = q(DST, f"SELECT COUNT(*) FROM {t}")[0][0]
    chk(got == n, f"{t}: {n} row(s) arrive", got)
chk(q(DST, "SELECT id, qty, category_id FROM products")[0] == (7, 40, 3), "product keeps its id, stock and category")
chk(q(DST, "SELECT discount FROM sales WHERE id = 30")[0][0] == 2000, "sale keeps its discount")
chk(q(DST, "SELECT value FROM settings WHERE key = 'shop_name'")[0][0] == "Customer Shop", "settings come along")
users = dict(q(DST, "SELECT username, pass_hash FROM users"))
src_admin = q(SRC, "SELECT pass_hash FROM users WHERE username = 'admin'")[0][0]
chk(users.get("admin") == src_admin and users.get("kassa") == "h-kassa",
    "the shop's own logins replace the new database's starting admin", users)
seq = dict(q(DST, "SELECT name, seq FROM sqlite_sequence"))
chk(seq.get("sales", 0) >= 30 and seq.get("loans", 0) >= 11, "new sale/loan numbers continue after the copied ones", seq)

chk(hashlib.sha256(SRC.read_bytes()).hexdigest() == SRC_HASH, "the source file is only read, never changed")

# ------------------------------------------------------- running it again adds nothing
out = sync()
chk("Added 0 row(s)" in out, "second run adds nothing", out[-200:])
chk(q(DST, "SELECT COUNT(*) FROM sales")[0][0] == 1, "no duplicates after a second run")

# ----------------------- a target already in use keeps its admin and its own settings
c = sqlite3.connect(str(DST))
c.execute("UPDATE settings SET value = 'Hosted name' WHERE key = 'shop_name'")
c.commit()
c.close()
out = sync()
chk("shop_name" in out and "NOT overwritten" in out, "differing settings are reported, not overwritten", out[-300:])
chk(q(DST, "SELECT value FROM settings WHERE key = 'shop_name'")[0][0] == "Hosted name", "target's setting kept")

# --------------------------------------------------------------------- refusals
for argv, label in ((["--source", str(SRC), "--target", str(SRC)], "source and target the same file"),
                    (["--source", str(HERE / "nope.db"), "--target", str(DST)], "missing source file"),
                    (["--source", str(SRC)], "no TURSO_URL and no --target")):
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            S.main(argv)
        chk(False, f"refuses: {label}")
    except SystemExit:
        chk(True, f"refuses: {label}")

for f in (SRC, DST):
    if f.exists():
        f.unlink()
print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
