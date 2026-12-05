# Internal loans + inventory Excel export Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Lend cart goods to internal stalls on hold (stock out, no sale), record repayments/returns, turn a paid-off loan into a normal sale, and export inventory to .xlsx.

**Architecture:** Everything lives in `app.py` (the project's single-module pattern) in a new `# ---- loans` section, with new templates. Every money+stock change is one `conn.script([...])` transaction guarded by `stock_guards`, exactly like `checkout_statements`.

**Tech Stack:** Flask 3, SQLite/libsql (Turso), Jinja, openpyxl (new).

**Spec:** `docs/superpowers/specs/2026-12-04-internal-loans-design.md`

## Global Constraints

- Money is whole tögrög INTEGER everywhere (`whole()`); no REAL columns.
- `SCHEMA_VERSION` becomes `"11"`; schema changes via `CREATE TABLE IF NOT EXISTS` in `SCHEMA` and `add_columns` — never destructive.
- Every user-facing string through `_()` / `tr()`, with a Mongolian entry in `translations.py`.
- Mutating routes are POST and pass the existing CSRF gate; admin-only endpoints go in `ADMIN_ONLY`.
- No loan ever touches `sales`/`payments` until payoff.
- Commits only when the user asks (no per-task commits).

## Review Focus

1. Two tills lending the last unit at once → second lend refused, nothing written (test in Task 2).
2. Repay amount > balance, 0, negative, or non-numeric → refused with a flash, nothing written (Task 3).
3. Discounted price above retail or below 0 in the lend form → clamped/refused (Task 2).
4. Return after partial repayment that would make balance < 0 → refused (Task 4).
5. Stall deactivated while it has open loans → still shown on its loans, just not offered in the lend panel (Task 1).

---

### Task 1: Schema v11 + stalls

**Files:** Modify `app.py` (SCHEMA, `SCHEMA_VERSION`, `ADMIN_ONLY`, new routes), create `templates/stalls.html`, create `tests/test_loans.py`.

**Interfaces — Produces:**
- Tables `stalls`, `loans`, `loan_items` (with `retail`, `price`, `returned_qty`), `loan_payments` (`paid_on` TEXT date), `loan_returns`, exactly as the spec's Data section; `inventory_logs.loan_id INTEGER` via `add_columns`; indexes on every `loan_id` FK.
- `stall_rows(active_only=False) -> list[dict]` each with `open_balance`.
- Routes: `GET /loans/stalls` (`stalls`), `POST /loans/stalls/new` (`stall_new`), `POST /loans/stalls/<int:sid>` (`stall_update`: name/contact/note/active). `stall_new` and `stall_update` in `ADMIN_ONLY`.

- [ ] Test `test_schema_and_stalls`: fresh DB has all five tables and `inventory_logs.loan_id`; admin POST `/loans/stalls/new` name="Лангуу 1" creates a row; duplicate name flashes an error and adds nothing; cashier POST is refused (401 PIN page); deactivated stall excluded from `stall_rows(active_only=True)`.
- [ ] Run `python3 tests/test_loans.py` → FAIL.
- [ ] Implement schema + stall routes/template (list with inline edit form, like categories tab).
- [ ] Run → PASS; run `python3 -m pytest` → all existing suites still pass (migration from v10 DB works).

### Task 2: Lend from the POS

**Interfaces:**
- Consumes: `cart_entries()`, `set_entries()`, `cart_requirements()`, `missing_set_components()`, `stall_rows(active_only=True)`.
- Produces: `next_loan_id(conn) -> int`; `lend_statements(loan_id, ref, stall_id, lines, need_lines, due_date, note, who) -> list` where `lines` is `[{"product_id"|None, "set_id"|None, "name", "retail", "price", "qty"}]`; route `POST /pos/lend` (`pos_lend`); `loan_price_fields(entries, cart_sets) -> list[dict]` used by the panel.

- [ ] Tests: `test_lend_takes_stock` (cart 2×A at 10000, lend to stall → product qty −2, one `inventory_logs` row reason `loan` with `loan_id`, loan total 20000, status open, ref `LOAN-00001`, cart empty, **no row in `sales`**); `test_lend_discount` (form `price_<line>`=8000 → `loan_items.price` 8000, `retail` 10000, total 16000; price 12000 or −1 → refused, nothing written); `test_lend_short_stock` (qty > stock → refused, stock/loans unchanged); `test_lend_race` (stock reduced directly in DB between page load and POST → stock_guards aborts, nothing written); `test_lend_needs_stall` (missing/inactive stall → refused).
- [ ] Run → FAIL.
- [ ] Implement. Form fields: `stall_id`, `due_date` (optional `YYYY-MM-DD`), `note`, `price_p<pid>` / `price_s<sid>` (whole, 0 ≤ price ≤ retail). Validation mirrors `pos_checkout` minus payments. Flash `"Loan {ref} given to {stall} - {money(total)}."`, redirect to `loan_detail`.
- [ ] UI in `_cart_panel.html`: **Зээлээр өгөх** button beside Pay opens a panel: stall select, per-line price input showing retail (struck through when lowered), **Хөнгөлөлт** button prompting a % that fills every price with `round(retail*(100-pct)/100)`, live total, due date, note, confirm. Plain JS in the existing static script style.
- [ ] Run → PASS; full suite passes.

### Task 3: Loans list, detail, repayments, payoff

**Interfaces:**
- Consumes: `payment_map()`, `absorbed_of()`, `surcharge_of()`, `next_sale_id()`.
- Produces: `loan_balance(loan) -> int` (= total − returned_amount − repaid); `payoff_statements(conn, loan, extra_payment=None) -> (sale_id, list)`; routes `GET /loans` (`loans`, `?tab=open|closed`), `GET /loans/<int:lid>` (`loan_detail`), `POST /loans/<int:lid>/pay` (`loan_pay`).

- [ ] Tests: `test_partial_repay` (pay 5000 cash on 20000 → repaid 5000, balance 15000, still open, still no sale); `test_bad_repay` (0, −1, "abc", 15001 when balance 15000 → refused, nothing written); `test_payoff` (pay remaining 15000 bank with `paid_on` → status paid, `closed_at` set, exactly one new sale with `created_at` = payoff stamp, `vat_amount` 0, sale_items qty/price = kept lines at loan price, payments = two rows cash 5000 + bank 15000, product qty unchanged by payoff, `customer_note` contains LOAN ref and stall name, `loans.sale_id` set); `test_payoff_void` (void that sale as admin → stock +2 via `stock_taken_by` fallback); `test_loans_not_in_sales_totals` (open loan never appears on `/sales` or its totals).
- [ ] Run → FAIL.
- [ ] Implement routes + `templates/loans.html` (tabs, outstanding total, overdue due dates in the danger colour) + `templates/loan_detail.html` (lines with retail/price/returned, repayment history, repay form: amount/method/date default today/note, link to sale when paid, print-friendly slip with signature line). Payoff runs in the same script as the last repayment; guard against double payoff with a `stock_guards` insert when `status <> 'open'`.
- [ ] Run → PASS; full suite passes.

### Task 4: Returns and cancel

**Interfaces:** Produces `POST /loans/<int:lid>/return` (`loan_return`, fields `ret_<loan_item_id>`), `POST /loans/<int:lid>/cancel` (`loan_cancel`, in `ADMIN_ONLY`).

- [ ] Tests: `test_return_restocks` (return 1 of 2 → stock +1, log reason `loan return`, `returned_qty` 1, `returned_amount` = price, balance down); `test_return_set` (set line returns its components × qty); `test_over_return` (qty > left → refused); `test_return_below_paid` (repaid 15000 on 20000, return 1×10000 → refused); `test_return_closes` (repaid exactly the kept value then return the rest → payoff sale with only the kept line); `test_return_all_nothing_paid` (→ status paid, no sale created); `test_cancel` (admin, no repayments → all remaining stock back, log `loan cancelled`, status cancelled; with a repayment → refused; cashier → PIN page).
- [ ] Run → FAIL. Implement return/cancel forms on `loan_detail.html`. Run → PASS; full suite passes.

### Task 5: Inventory Excel export

**Files:** `requirements.txt` (+`openpyxl>=3.1`), `app.py`, `templates/inventory.html`.

**Interfaces:** Consumes `product_rows(q, cat_id, low, sort, sdir)`. Produces `GET /inventory/export.xlsx` (`inventory_export`) and `on_loan_qty(conn) -> dict[int,int]` (sum of qty − returned_qty in open loans, sets expanded).

- [ ] Test `test_export_xlsx`: with filter `q` matching one product and that product having 2 on loan, response is `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, `Content-Disposition` filename `inventory-<today>.xlsx`; `openpyxl.load_workbook` gives header `SKU, Barcode, Name, Category, Supplier, Cost, Price, Qty, On loan, Stock value`, one data row, On loan = 2, Stock value = cost×qty; header bold, `freeze_panes == "A2"`. Headers translated when lang is mn.
- [ ] Run → FAIL. `pip install openpyxl`, implement, add **Excel татах** button in the inventory toolbar carrying the current filters. Run → PASS.

### Task 6: Nav, translations, docs, real-browser check

- [ ] Add **Зээл / Loans** to `nav_items` in `templates/base.html` (all users) with stalls reachable from the loans page header (admin).
- [ ] `test_i18n.py` must pass: every new `_()` string has an mn entry.
- [ ] README section "Internal loans" + CHANGELOG entry.
- [ ] `python3 -m pytest` → all suites pass.
- [ ] Run the app locally and drive it in a browser: lend with a 10% discount, partial repay, return one item, pay off, open the generated sale receipt, export Excel and open the file.
