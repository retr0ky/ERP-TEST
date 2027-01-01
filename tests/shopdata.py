"""A small ready-made shop for suites that need products, a set and a sale to look for.

The database file is made from scratch, so the suites run on a fresh checkout too."""
import pathlib
import sqlite3


def fill(path):
    """Put the sample shop into a database app.py has already built."""
    c = sqlite3.connect(str(path))
    cat = {n: c.execute("INSERT INTO categories (name) VALUES (?)", (n,)).lastrowid
           for n in ("Видео карт", "Процессор", "Тавилга")}
    ids = {}
    for name, sku, barcode, brand, price, qty, category in (
            ("ASUS DUAL RTX5060 8GB", "VGA-5060", "4711387000001", "ASUS", 1900000, 4, "Видео карт"),
            ("MSI RTX5070 Ventus", "VGA-5070", "4711387000002", "MSI", 2900000, 2, "Видео карт"),
            ("Intel Core i5 14400F", "CPU-14400", "5032037000001", "Intel", 650000, 6, "Процессор"),
            ("Gaming sandal Хар", "CHAIR-1", "8690000000001", "Sandal", 450000, 3, "Тавилга"),
            ("Ширээ 120см", "DESK-120", "8690000000002", "Office", 380000, 5, "Тавилга")):
        ids[sku] = c.execute(
            "INSERT INTO products (name, sku, barcode, brand, price, cost, qty, category_id, active, n_search, n_sku, n_barcode)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (name, sku, barcode, brand, price, price // 2, qty, cat[category],
             f"{name} {sku} {barcode} {brand}".casefold(), sku.casefold(), barcode)).lastrowid
    sid = c.execute("INSERT INTO sets (name) VALUES ('Intel combo багц')").lastrowid
    for sku in ("CPU-14400", "VGA-5060"):
        c.execute("INSERT INTO set_products (set_id, product_id, qty) VALUES (?, ?, 1)", (sid, ids[sku]))
    for n, sku in ((1, "DESK-120"), (2, "CPU-14400")):
        name, price = c.execute("SELECT name, price FROM products WHERE id = ?", (ids[sku],)).fetchone()
        ref = f"SALE-{n:05d}"
        c.execute("INSERT INTO sales (id, ref, total, paid, item_count, n_search, created_at)"
                  " VALUES (?, ?, ?, ?, 1, ?, '2026-12-20 12:00:00')", (n, ref, price, price, ref.casefold()))
        c.execute("INSERT INTO sale_items (sale_id, product_id, name, price, qty, line_total, n_name)"
                  " VALUES (?, ?, ?, ?, 1, ?, ?)", (n, ids[sku], name, price, price, name.casefold()))
        c.execute("INSERT INTO payments (sale_id, method, amount) VALUES (?, 'cash', ?)", (n, price))
    c.commit()
    c.close()


def fresh(path):
    path = pathlib.Path(path)
    if path.exists():
        path.unlink()
    return path
