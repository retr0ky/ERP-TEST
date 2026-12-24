"""Reading a shop's own product spreadsheet - whatever its layout - into clean product rows.

No Flask, no database: app.py hands in the file and the products it already has, and gets
back what each row would do. Everything here is about understanding messy real-world files:

  * a title or date line above the header, blank lines, a header repeated mid-sheet
  * columns in any order, named in Mongolian or English, abbreviated, with units in brackets
  * "25,000₮", "1 200 000", "25.000", "5ш", barcodes Excel turned into 8.80123E+12
  * category heading rows ("CPU" alone on a line) or a merged category cell down the side
  * a "Нийт" / "Total" line at the bottom, row-number and line-total columns
"""
import csv
import io
import math
import re
from datetime import date, datetime

FIELDS = ("name", "sku", "barcode", "category", "supplier", "cost", "price", "qty")
MAX_ROWS = 20000
MAX_COLS = 40
HEAD_SCAN = 30          # the header is looked for in the first rows only

# What people call each column. Matched after norm_head(): lower case, letters and digits only.
# Exact names score higher than "contains" hits, so "Зарах үнэ" beats a bare "Үнэ".
EXACT = {
    "name": ["нэр", "барааныннэр", "барааннэр", "барааныннэрс", "бараа", "бүтээгдэхүүн", "бүтээгдэхүүнийннэр",
             "name", "productname", "product", "item", "itemname", "description", "title", "наименование", "товар"],
    "sku": ["код", "барааныкод", "барааныннкод", "sku", "code", "itemcode", "productcode", "артикул", "art",
            "model", "модел", "загвар", "partnumber", "pn"],
    "barcode": ["баркод", "баркодыг", "barcode", "ean", "ean13", "upc", "штрихкод", "gtin"],
    "category": ["ангилал", "төрөл", "бүлэг", "category", "type", "group", "class", "категория"],
    "supplier": ["нийлүүлэгч", "нийлүүлэгчбайгууллага", "supplier", "vendor", "brand", "брэнд", "поставщик"],
    "cost": ["өртөг", "авсанүнэ", "ирсэнүнэ", "анхныүнэ", "өртөгүнэ", "татсанүнэ", "cost", "costprice",
             "purchaseprice", "buyprice", "себестоимость", "закупка"],
    "price": ["үнэ", "зарахүнэ", "борлуулахүнэ", "борлуулалтынүнэ", "жижиглэнүнэ", "нэгжүнэ", "price",
              "saleprice", "sellprice", "retail", "retailprice", "unitprice", "цена"],
    "qty": ["тоо", "тоохэмжээ", "үлдэгдэл", "ширхэг", "тооширхэг", "нөөц", "qty", "quantity", "stock",
            "onhand", "count", "pcs", "количество", "остаток"],
}
CONTAINS = [            # checked in this order: the first family that matches wins
    ("ignore", ["дүн", "total", "amount", "sum", "сумма"]),            # line totals = qty x price
    ("cost", ["өртөг", "авсан", "ирсэн", "татсан", "анхны", "cost", "purchase", "buy"]),
    ("price", ["зарах", "борлуул", "жижиглэн", "үнэ", "price", "retail", "sell"]),
    ("qty", ["үлдэгдэл", "ширхэг", "тоо", "qty", "quant", "stock", "нөөц"]),
    ("barcode", ["баркод", "barcode", "ean", "штрих"]),
    ("sku", ["код", "sku", "code", "артикул", "model"]),
    ("category", ["ангилал", "төрөл", "бүлэг", "categor", "group"]),
    ("supplier", ["нийлүүлэгч", "supplier", "vendor"]),
    ("name", ["нэр", "name", "бараа", "product", "item"]),
]
ROW_NUMBER = {"", "№", "no", "nr", "дд", "д/д", "#", "n", "num", "number", "дугаар", "д"}
# whole words only: "Grandstream GXP1610" is a phone, not a grand total
TOTAL_RE = re.compile(r"(нийт|бүгд|total|дүн|итого|всего|grand total)\b")
CURRENCY_WORDS = ("₮", "төгрөг", "төг", "mnt", "tg", "₮.", "төгр")
QTY_WORDS = ("ширхэг", "ширх", "ш.", "ш", "pcs", "pc", "шт", "ea")
LABEL = {"cost": "Cost", "price": "Price", "qty": "Qty"}


# ------------------------------------------------------------------ reading
def read_file(filename, data):
    """[{'name': sheet, 'rows': [[cell, ...], ...]}] from .xlsx / .xlsm / .csv (and .xls if xlrd is there).
    Cells are str, int, float or None; merged cells are filled in from their top-left cell."""
    low = (filename or "").lower()
    if low.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        return _read_xlsx(data)
    if low.endswith(".xls") or data[:4] == b"\xd0\xcf\x11\xe0":
        return _read_xls(data)
    if low.endswith((".csv", ".txt", ".tsv")):
        return [{"name": filename, "rows": _read_csv(data)}]
    raise ValueError("Pick an Excel (.xlsx) or CSV file.")


def _cell(v):
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, str):
        v = v.replace("\xa0", " ").strip()
        return v or None
    return v


def _trim(rows):
    rows = [r[:MAX_COLS] for r in rows[:MAX_ROWS]]
    while rows and not any(c not in (None, "") for c in rows[-1]):
        rows.pop()
    width = max((max((i + 1 for i, c in enumerate(r) if c not in (None, "")), default=0) for r in rows), default=0)
    return [list(r[:width]) + [None] * (width - len(r[:width])) for r in rows]


def _read_xlsx(data):
    from openpyxl import load_workbook
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True)      # formulas -> their last computed value
    except Exception as exc:
        raise ValueError("This file could not be opened as Excel.") from exc
    out = []
    for ws in wb.worksheets:
        if ws.sheet_state != "visible":
            continue
        rows = [[_cell(c) for c in row] for row in ws.iter_rows(max_row=min(ws.max_row, MAX_ROWS),
                                                                  max_col=min(ws.max_column, MAX_COLS),
                                                                  values_only=True)]
        for rng in ws.merged_cells.ranges:                          # a merged "CPU" cell covers every row it spans
            top = rows[rng.min_row - 1][rng.min_col - 1] if rng.min_row <= len(rows) and rng.min_col <= MAX_COLS else None
            for r in range(rng.min_row, min(rng.max_row, len(rows)) + 1):
                for c in range(rng.min_col, min(rng.max_col, MAX_COLS) + 1):
                    if c - 1 < len(rows[r - 1]):
                        rows[r - 1][c - 1] = top
        out.append({"name": ws.title, "rows": _trim(rows)})
    return [s for s in out if s["rows"]] or [{"name": "Sheet1", "rows": []}]


def _read_xls(data):
    try:
        import xlrd
    except ImportError as exc:
        raise ValueError("Old .xls files are not supported here - open it in Excel and save as .xlsx.") from exc
    book = xlrd.open_workbook(file_contents=data, formatting_info=True)
    out = []
    for sh in book.sheets():
        rows = [[_cell(sh.cell_value(r, c)) for c in range(min(sh.ncols, MAX_COLS))]
                for r in range(min(sh.nrows, MAX_ROWS))]
        for r0, r1, c0, c1 in sh.merged_cells:
            if r0 < len(rows) and c0 < MAX_COLS:
                top = rows[r0][c0]
                for r in range(r0, min(r1, len(rows))):
                    for c in range(c0, min(c1, MAX_COLS)):
                        rows[r][c] = top
        out.append({"name": sh.name, "rows": _trim(rows)})
    return out


def _read_csv(data):
    for enc in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:4000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return _trim([[_cell(c) for c in row] for row in csv.reader(io.StringIO(text), dialect)])


# ------------------------------------------------------------------ understanding
def norm_head(text):
    return re.sub(r"[^0-9a-zа-яёөү]", "", str(text or "").casefold())


def head_scores(text):
    """{field: score} for one header cell. 3 = exact name, 1 = a word inside it, -1 = a column to leave out."""
    raw = str(text or "").strip().casefold()
    if raw in ("№", "#", "д/д", "no.", "n°") or raw.startswith("№"):
        return {"ignore": 3}                                         # a row-number column
    h = norm_head(re.sub(r"\(.*?\)|\[.*?\]", "", raw))              # "Үнэ (₮)" -> "үнэ"
    if not h:
        return {}
    if h in ROW_NUMBER:
        return {"ignore": 3}
    out = {f: 3 for f, names in EXACT.items() if h in names}
    if out:
        return out
    for field, words in CONTAINS:
        if any(w in h for w in words):
            return {field: 1}
    return {}


def find_header(rows):
    """Index of the row that names the columns: the one whose cells look most like column names."""
    best, best_score = None, 0
    for i, row in enumerate(rows[:HEAD_SCAN]):
        texts = [c for c in row if isinstance(c, str)]
        score = sum(max(head_scores(c).values() or [0]) for c in texts if not head_scores(c).get("ignore"))
        if "name" in {f for c in texts for f in head_scores(c)}:
            score += 2
        if score > best_score:
            best, best_score = i, score
    if best is not None and best_score >= 4:
        return best
    # no recognisable names: the first line with 2+ text cells that has data under it
    for i, row in enumerate(rows[:HEAD_SCAN]):
        if sum(isinstance(c, str) for c in row) >= 2 and i + 1 < len(rows):
            return i
    return 0


def _column(rows, header, col):
    return [r[col] for r in rows[header + 1:header + 201] if col < len(r) and r[col] not in (None, "")]


def guess_mapping(rows, header):
    """{column index: field}, plus {column index: 'head' | 'content'} saying how each was decided."""
    heads = rows[header] if header < len(rows) else []
    scored = []
    for col, text in enumerate(heads):
        for field, score in head_scores(text).items():
            scored.append((score, -col, col, field))
    mapping, how, taken = {}, {}, set()
    for score, _, col, field in sorted(scored, reverse=True):
        if field == "ignore":
            mapping.setdefault(col, None)
            continue
        if col in mapping or field in taken:
            continue
        mapping[col], how[col] = field, "head"
        taken.add(field)
    _guess_from_content(rows, header, len(heads), mapping, how, taken)
    return {c: f for c, f in mapping.items() if f}, how


def _guess_from_content(rows, header, width, mapping, how, taken):
    """Columns the header did not explain: look at what is in them."""
    free = [c for c in range(width) if c not in mapping]
    stats = {}
    for c in free:
        vals = _column(rows, header, c)
        if not vals:
            continue
        nums = [money(v) for v in vals]
        good = [n for n in nums if n is not None]
        digits = [str(v).replace(".0", "") for v in vals if re.fullmatch(r"\d{8,14}(\.0)?", str(v))]
        text_len = sum(len(str(v)) for v in vals if isinstance(v, str) and money(v) is None) / max(len(vals), 1)
        stats[c] = {"n": len(vals), "num": len(good) / len(vals), "digits": len(digits) / len(vals),
                    "median": sorted(good)[len(good) // 2] if good else 0, "text": text_len,
                    "ints": all(float(x).is_integer() for x in good) if good else False}

    def pick(field, cols):
        if field in taken or not cols:
            return
        c = cols[0]
        mapping[c], how[c] = field, "content"
        taken.add(field)
        stats.pop(c, None)

    pick("barcode", [c for c, s in stats.items() if s["digits"] >= .8])
    pick("name", sorted((c for c, s in stats.items() if s["text"] >= 4 and s["num"] < .5), key=lambda c: -stats[c]["text"]))
    money_cols = sorted((c for c, s in stats.items() if s["num"] >= .8 and s["median"] >= 100), key=lambda c: -stats[c]["median"])
    pick("price", money_cols[:1])
    pick("cost", [c for c in money_cols[1:] if c in stats])
    pick("qty", [c for c, s in stats.items() if s["num"] >= .8 and s["ints"] and s["median"] < 1000])


# ------------------------------------------------------------------ values
def money(v):
    """Whole tögrög from 25000, 25000.0, '25,000₮', '25 000', '25.000', '1,200,000.00'. None if it is not money."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return int(math.floor(v + 0.5)) if v >= 0 else -int(math.floor(-v + 0.5))
    s = str(v).casefold().replace("\xa0", "").replace(" ", "").replace(" ", "")
    for w in CURRENCY_WORDS:
        s = s.replace(w, "")
    s = s.strip("'\"")
    if not s or not re.fullmatch(r"-?[\d.,]+", s):
        return None
    neg = s.startswith("-")
    s = s.lstrip("-")
    if "," in s and "." in s:                       # the later one is the decimal mark
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+", s) else s.replace(",", ".")
    elif "." in s and re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")                     # 25.000 = twenty-five thousand
    try:
        n = float(s)
    except ValueError:
        return None
    whole = int(math.floor(n + 0.5))                  # half up, as people round money
    return -whole if neg else whole


def quantity(v):
    """Whole pieces from 5, 5.0, '5', '5ш', '5 ширхэг', '1,200'. None if not a whole number."""
    if v is None or v == "":
        return None
    if isinstance(v, str):
        s = v.casefold().replace(" ", "")
        for w in QTY_WORDS:
            if s.endswith(w):
                s = s[: -len(w)]
                break
        v = s
    n = money(v)
    if n is None:
        return None
    if isinstance(v, float) and not v.is_integer():
        return None
    if isinstance(v, str) and re.fullmatch(r"-?\d+[.,]\d{1,2}", v) and not re.fullmatch(r"-?\d+[.,]0+", v):
        return None
    return n


def text(v):
    """Cell as text; numbers Excel stored as floats lose their '.0' (barcodes, codes)."""
    if v is None:
        return ""
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v).strip()


def fold(v):
    return re.sub(r"\s+", " ", text(v)).casefold()


# ------------------------------------------------------------------ deciding
def other_code(row, product):
    """True when the file and the shop give the same name different codes: two products
    (an 8 GB and a 12 GB card, say), not one that changed its code."""
    return any(row[f] and product.get(f) and fold(row[f]) != fold(product[f]) for f in ("sku", "barcode"))


def plan(rows, header, mapping, existing, update_existing=True, qty_mode="set"):
    """What every data row would do.

    existing: [{'id', 'name', 'sku', 'barcode', 'qty', 'price', 'cost', 'category', 'supplier', 'active'}]
    Returns {'rows': [...], 'summary': {...}} - each row has 'line' (1-based, as in Excel), 'status'
    (new / update / same / skip / error / heading / blank) and a 'note', plus the clean values."""
    cols = {f: c for c, f in mapping.items() if f in FIELDS}
    existing = sorted(existing, key=lambda p: not p.get("active", 1))      # a deleted twin never wins over a live product
    by_sku = {fold(p["sku"]): p for p in existing if p.get("sku")}
    by_code, by_name = {}, {}
    for p in existing:
        if p.get("barcode"):
            by_code.setdefault(fold(p["barcode"]), p)
        by_name.setdefault(fold(p["name"]), []).append(p)
    head_fold = [fold(c) for c in (rows[header] if header < len(rows) else [])]
    heading = None
    seen, taken = {}, {}
    out = []

    def get(row, field):
        c = cols.get(field)
        return row[c] if c is not None and c < len(row) else None

    for i in range(header + 1, len(rows)):
        row = rows[i]
        line = i + 1
        if not any(c not in (None, "") for c in row):
            continue
        if [fold(c) for c in row] == head_fold:
            out.append({"line": line, "status": "blank", "note": "Header repeated"})
            continue
        name = re.sub(r"\s+", " ", text(get(row, "name")))
        r = {"line": line, "name": name, "sku": text(get(row, "sku")) or None,
             "barcode": text(get(row, "barcode")) or None,
             "category": text(get(row, "category")) or heading,
             "supplier": text(get(row, "supplier")) or None}
        raw = {f: get(row, f) for f in ("cost", "price", "qty")}
        filled = [c for c in row if c not in (None, "")]

        # a total line at the bottom: "Нийт" / "Total" and numbers, no code
        first_text = next((fold(c) for c in row if isinstance(c, str)), "")
        if (TOTAL_RE.match(first_text) and not r["barcode"]
                and fold(r["sku"]) in ("", first_text)
                and (not name or fold(name) == first_text)):
            out.append({"line": line, "status": "blank", "note": "Total line"})
            continue
        # a lone word on its own line - in whichever column - is a category heading for the rows below it
        if ("category" not in cols and len(filled) == 1 and isinstance(filled[0], str)
                and money(filled[0]) is None):
            heading = re.sub(r"\s+", " ", filled[0]).strip()
            out.append({"line": line, "status": "heading", "name": heading, "note": "Category heading"})
            continue
        if not name:
            r.update(status="error", note="Name is empty")
            out.append(r)
            continue
        errs = []
        for f, parse in (("cost", money), ("price", money), ("qty", quantity)):
            v = raw[f]
            n = parse(v)
            if v not in (None, "") and n is None:
                errs.append(f"{LABEL[f]} is not a number: {text(v)[:40]}")
            elif n is not None and n < 0:
                errs.append(f"{LABEL[f]} is negative")
            r[f] = n
        if errs:
            r.update(status="error", note="; ".join(errs))
            out.append(r)
            continue

        key = (fold(r["sku"]) and "s" + fold(r["sku"])) or (fold(r["barcode"]) and "b" + fold(r["barcode"])) or "n" + fold(name)
        if key in seen:
            r.update(status="skip", note=f"Same product as line {seen[key]}")
            out.append(r)
            continue
        seen[key] = line

        match = ((r["sku"] and by_sku.get(fold(r["sku"]))) or (r["barcode"] and by_code.get(fold(r["barcode"])))
                 or next((p for p in by_name.get(fold(name), []) if not other_code(r, p)), None))
        if match and match["id"] in taken:
            r.update(status="skip", note=f"Same product as line {taken[match['id']]}")
            out.append(r)
            continue
        if match:
            taken[match["id"]] = line
        if not match:
            r.update(status="new", note="Price is empty - it will be 0" if r["price"] is None and "price" in cols else "")
            out.append(r)
            continue
        r["id"] = match["id"]
        if not update_existing:
            r.update(status="skip", note="Already in the shop")
            out.append(r)
            continue
        changes = []
        if fold(name) != fold(match["name"]):        # "rtx 5060" vs "RTX 5060" is not a rename
            changes.append("name")
        for f in ("sku", "barcode"):
            if r[f] and fold(r[f]) != fold(match.get(f)):
                changes.append(f)
        for f in ("cost", "price"):
            if r[f] is not None and r[f] != int(round(match.get(f) or 0)):
                changes.append(f)
        if r["category"] and fold(r["category"]) != fold(match.get("category")):
            changes.append("category")
        if r["supplier"] and fold(r["supplier"]) != fold(match.get("supplier")):
            changes.append("supplier")
        if r["qty"] is not None:
            new_qty = match["qty"] + r["qty"] if qty_mode == "add" else r["qty"]
            if new_qty != match["qty"]:
                changes.append("qty")
            r["new_qty"] = new_qty
            r["old_qty"] = match["qty"]
        if not match.get("active", 1):
            changes.append("restore")
        r.update(status="update" if changes else "same", changes=changes, note=", ".join(changes))
        out.append(r)

    summary = {s: sum(1 for r in out if r["status"] == s) for s in ("new", "update", "same", "skip", "error", "heading", "blank")}
    return {"rows": out, "summary": summary}


def signature(rows, header):
    """Identifies a file layout, so the column choices made once are reused next time."""
    heads = rows[header] if header < len(rows) else []
    return "|".join(norm_head(h) for h in heads)
