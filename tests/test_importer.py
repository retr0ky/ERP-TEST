"""importer.py: understanding shops' own product spreadsheets, whatever the layout.

Run: python3 tests/test_importer.py
"""
import io
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from openpyxl import Workbook                    # noqa: E402

import importer as I                             # noqa: E402

fails = []


def chk(cond, label, extra=""):
    print(("OK   " if cond else "FAIL ") + label + ((" | " + str(extra)[:300]) if extra else ""))
    if not cond:
        fails.append(label)


def xlsx(rows, merges=(), sheets=None):
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    for m in merges:
        ws.merge_cells(m)
    for name, extra in (sheets or {}).items():
        s2 = wb.create_sheet(name)
        for r in extra:
            s2.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def understand(rows, **kw):
    sheet = I.read_file("x.xlsx", xlsx(rows, **kw))[0]["rows"]
    header = I.find_header(sheet)
    mapping, how = I.guess_mapping(sheet, header)
    return sheet, header, {I.text(sheet[header][c]) if header < len(sheet) else c: f for c, f in mapping.items()}, how, mapping


# ---------------------------------------------- 1. the typical Mongolian shop sheet
rows = [
    ["Компьютер Молл - барааны үлдэгдэл 2026.12.01"],
    [],
    ["№", "Барааны нэр", "Ангилал", "Код", "Баркод", "Авсан үнэ", "Зарах үнэ (₮)", "Үлдэгдэл", "Нийт дүн"],
    [1, "AMD Ryzen 7 7800X3D", "CPU", "CPU-001", 8801234567890, "1,050,000₮", "1 150 000", "5ш", "=G4*H4"],
    [2, "Logitech G Pro X", "Хулгана", "MS-01", None, 480000, "580.000", 3, None],
    [3, "  120mm  ARGB   fan ", "Сэнс", None, "4712345678901", 18000.0, 25000, "12 ширхэг", None],
    [None, None, None, None, None, None, None, None, None],
    ["", "Нийт", None, None, None, None, None, 20, 9000000],
]
sheet, header, named, how, mapping = understand(rows)
chk(header == 2, "the header is found under a title line and a blank line", header)
chk(named == {"Барааны нэр": "name", "Ангилал": "category", "Код": "sku", "Баркод": "barcode",
              "Авсан үнэ": "cost", "Зарах үнэ (₮)": "price", "Үлдэгдэл": "qty"}, "Mongolian column names understood", named)
chk(0 not in mapping and 8 not in mapping, "the № column and the line-total column are left out", mapping)
p = I.plan(sheet, header, mapping, [])
new = [r for r in p["rows"] if r["status"] == "new"]
chk(len(new) == 3, "three products", [(r["line"], r["status"], r.get("note")) for r in p["rows"]])
a, b, c = new
chk((a["cost"], a["price"], a["qty"], a["barcode"]) == (1050000, 1150000, 5, "8801234567890"),
    "'1,050,000₮', '1 150 000', '5ш' and a barcode stored as a number", a)
chk(b["price"] == 580000, "'580.000' is five hundred eighty thousand", b["price"])
chk(c["name"] == "120mm ARGB fan" and c["qty"] == 12 and c["cost"] == 18000, "spaces tidied, '12 ширхэг', 18000.0", c)
chk(any(r["status"] == "blank" and r["note"] == "Total line" for r in p["rows"]), "the 'Нийт' line is not a product")
chk(a["line"] == 4, "row numbers match what Excel shows", a["line"])

sheet, header, named, how, mapping = understand([["№", "Барааны нэр", "Үнэ"], [1, "A", 5000], [2, "B", 7000]])
chk(set(mapping.values()) == {"name", "price"}, "a № column is never taken for the quantity", mapping)

# ---------------------------------------------- 2. English headers, other order
sheet, header, named, how, mapping = understand([
    ["SKU", "Qty", "Product name", "Retail price", "Cost price", "Supplier"],
    ["A1", 4, "Keyboard", 120000, 90000, "Acme"],
])
chk(named == {"SKU": "sku", "Qty": "qty", "Product name": "name", "Retail price": "price", "Cost price": "cost",
              "Supplier": "supplier"}, "English headers in any order", named)

# ---------------------------------------------- 3. category headings, no category column
sheet, header, named, how, mapping = understand([
    ["Нэр", "Үнэ", "Тоо"],
    ["CPU"],
    ["Intel i5 13400", 580000, 2],
    ["AMD Ryzen 5 7600", 690000, 1],
    ["Видео карт"],
    ["RTX 5060", 1900000, 3],
])
p = I.plan(sheet, header, mapping, [])
cats = {r["name"]: r["category"] for r in p["rows"] if r["status"] == "new"}
chk(cats == {"Intel i5 13400": "CPU", "AMD Ryzen 5 7600": "CPU", "RTX 5060": "Видео карт"},
    "a word alone on a line is the category of the products under it", cats)
chk(p["summary"]["heading"] == 2, "headings are shown as headings, not products")

# a heading written in the first (row-number) column, not under the name
sheet, header, named, how, mapping = understand([
    ["№", "Барааны нэр", "Үнэ", "Тоо"],
    ["CPU"],
    [1, "Intel i5 13400", 580000, 2],
    ["Хулгана"],
    [2, "Logitech G Pro", 480000, 1],
])
p = I.plan(sheet, header, mapping, [])
cats = {r["name"]: r["category"] for r in p["rows"] if r["status"] == "new"}
chk(cats == {"Intel i5 13400": "CPU", "Logitech G Pro": "Хулгана"} and p["summary"]["error"] == 0,
    "a heading in any column is still a category heading", [(r["line"], r["status"], r.get("note")) for r in p["rows"]])

# ---------------------------------------------- 4. merged category cell down the side
sheet, header, named, how, mapping = understand([
    ["Төрөл", "Бараа", "Үнэ", "Тоо"],
    ["Дэлгэц", "Samsung 27", 650000, 2],
    [None, "LG 24", 420000, 1],
    [None, "AOC 32", 900000, 4],
], merges=["A2:A4"])
p = I.plan(sheet, header, mapping, [])
chk({r["category"] for r in p["rows"] if r["status"] == "new"} == {"Дэлгэц"}, "a merged category cell covers all its rows")

# ---------------------------------------------- 5. headers that mean nothing: read the content
sheet, header, named, how, mapping = understand([
    ["Column1", "Column2", "Column3", "Column4"],
    ["Logitech mouse", 45000, 2, "8801234567891"],
    ["Gaming chair X", 350000, 1, "8801234567892"],
    ["USB cable 1m", 5000, 30, "8801234567893"],
])
chk(set(mapping.values()) == {"name", "price", "qty", "barcode"} and set(how.values()) == {"content"},
    "with no usable names, columns are guessed from what is in them", (named, how))

# ---------------------------------------------- 6. matching what the shop already has
existing = [
    {"id": 1, "name": "Intel i5 13400", "sku": "CPU-1", "barcode": None, "qty": 4, "price": 560000, "cost": 500000,
     "category": "CPU", "supplier": None, "active": 1},
    {"id": 2, "name": "RTX 5060", "sku": None, "barcode": "111", "qty": 2, "price": 1900000, "cost": 0,
     "category": None, "supplier": None, "active": 1},
    {"id": 3, "name": "Old mouse", "sku": None, "barcode": None, "qty": 0, "price": 10000, "cost": 0,
     "category": None, "supplier": None, "active": 0},
]
rows = [
    ["Код", "Нэр", "Баркод", "Үнэ", "Тоо"],
    ["cpu-1", "Intel Core i5 13400", None, 580000, 6],   # code match (any case), renamed, new price
    [None, "rtx 5060", None, 1900000, 2],               # name match, nothing changes
    [None, "Old Mouse", None, 10000, 5],                # a deleted product comes back
    [None, "New thing", None, "abc", 1],                # bad price
    [None, "Brand new", None, None, 1],                 # no price
    [None, "brand new", None, 9000, 1],                 # same product twice in the file
    [None, "Negative", None, 5000, -2],
]
sheet = I.read_file("x.xlsx", xlsx(rows))[0]["rows"]
mapping, _ = I.guess_mapping(sheet, 0)
p = I.plan(sheet, 0, mapping, existing)
st = {r["name"]: r for r in p["rows"]}
chk(st["Intel Core i5 13400"]["status"] == "update" and st["Intel Core i5 13400"]["id"] == 1
    and set(st["Intel Core i5 13400"]["changes"]) == {"name", "price", "qty"}, "matched by code: name, price, stock change",
    st["Intel Core i5 13400"])
chk(st["rtx 5060"]["status"] == "same", "matched by name with nothing new: left alone", st["rtx 5060"])
chk(st["Old Mouse"]["status"] == "update" and "restore" in st["Old Mouse"]["changes"], "a deleted product is brought back")
chk(st["New thing"]["status"] == "error" and "price" in st["New thing"]["note"].lower(), "a price that is not a number is an error")
chk(st["Brand new"]["status"] == "new" and st["Brand new"]["price"] is None and "0" in st["Brand new"]["note"],
    "an empty price is allowed, with a warning", st["Brand new"])
chk(st["brand new"]["status"] == "skip" and "line 6" in st["brand new"]["note"], "the same product twice: the second is skipped")
chk(st["Negative"]["status"] == "error", "negative stock is an error")
p = I.plan(sheet, 0, mapping, existing, qty_mode="add")
chk(next(r for r in p["rows"] if r.get("id") == 1)["new_qty"] == 10, "'a delivery' adds the file's quantity to the stock")
p = I.plan(sheet, 0, mapping, existing, update_existing=False)
chk(next(r for r in p["rows"] if r.get("id") == 1)["status"] == "skip", "'only add new' leaves existing products alone")

# ---------------------------------------------- 7. money and quantity parsing
for raw, want in (("25,000₮", 25000), ("25 000", 25000), ("25.000", 25000), ("1.200.000", 1200000),
                  ("1,200,000.00", 1200000), ("1.200.000,50", 1200001), ("12000 төг", 12000), (19999.6, 20000),
                  ("abc", None), ("", None), ("12-34", None)):
    chk(I.money(raw) == want, f"money({raw!r}) = {want}", I.money(raw))
for raw, want in (("5ш", 5), ("5 ширхэг", 5), (5.0, 5), ("1,200", 1200), ("2.5", None), (2.5, None), ("шт", None)):
    chk(I.quantity(raw) == want, f"quantity({raw!r}) = {want}", I.quantity(raw))

# ---------------------------------------------- 8. CSV and other files
csv_data = "Нэр;Үнэ;Тоо\nМонитор;450 000;2\n".encode("utf-8-sig")
sheet = I.read_file("x.csv", csv_data)[0]["rows"]
chk(sheet == [["Нэр", "Үнэ", "Тоо"], ["Монитор", "450 000", "2"]], "CSV with ; and a BOM", sheet)
cp = "Название,Цена\nКабель,5000\n".encode("cp1251")
chk(I.read_file("x.csv", cp)[0]["rows"][1][0] == "Кабель", "an old Cyrillic (cp1251) CSV")
book = I.read_file("x.xlsx", xlsx([["a", "b"]], sheets={"Бараа": [["Нэр", "Үнэ"], ["X", 1]]}))
chk([s["name"] for s in book] == ["Sheet", "Бараа"], "every sheet is offered", [s["name"] for s in book])
for name, data in (("x.pdf", b"%PDF-1.4"), ("x.xlsx", b"PK\x03\x04garbage")):
    try:
        I.read_file(name, data)
        chk(False, f"refuses {name}")
    except ValueError:
        chk(True, f"refuses {name} with a clear message")
chk(I.signature([["Нэр", "Үнэ (₮)"]], 0) == I.signature([["нэр", "Үнэ ₮"]], 0), "the same layout is recognised again")

print("FAILS:", fails) if fails else print("ALL OK")
sys.exit(1 if fails else 0)
