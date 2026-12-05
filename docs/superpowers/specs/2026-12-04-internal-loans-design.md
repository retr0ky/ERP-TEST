# Internal loans (Дотоод зээл) + inventory Excel export — design

Date: 2026-12-04 · Status: approved

## Intent

The shop hands goods to its own internal stalls (лангуу) on credit. Today the only way
out of the till is a sale, which books revenue the shop has not received. We want a
**hold**: stock leaves inventory the moment the goods are handed over, but nothing is a
sale until the stall has paid in full. The stall pays in instalments; each payment's
amount and date is recorded. Separately, staff want the inventory list as an .xlsx file.

## Goals

- New drawer menu **Зээл / Loans** with a list of loans, a loan detail page and a
  stall list.
- On the POS cart, a **Зээлээр өгөх / Lend** button next to Pay: pick a stall, confirm,
  done. The cart is emptied exactly like a checkout.
- Lending takes stock off immediately, in one atomic script with the same stock guard
  as checkout (no negative stock, no half-written loan).
- Repayments: amount, date (defaults to today, editable), method (the shop's existing
  payment methods), optional note. Partial payments allowed.
- Returns: a stall can hand back unsold goods per line; stock goes back, the debt drops.
- When the balance reaches 0 the loan closes and **becomes a normal sale dated on the
  payoff day** (decided: option A). Its payments are the repayments, its lines are what
  the stall kept. From then on it is an ordinary sale: receipt, sales list, revenue,
  void, refund, warranty all work unchanged.
- Inventory → **Excel татах / Export to Excel** downloads the products tab as .xlsx.

## Non-goals

- No interest, fees or penalties on loans.
- No loans to outside customers — stalls only.
- No VAT on loans (the payoff sale is written with vat_amount 0).
- No stall-side login or self-service.
- No Excel import.

## Anti-goals (failure even if it "works")

- A held loan showing up in sales, revenue or any sales total.
- Stock going negative, or a loan saved without its stock being taken (or vice versa).
- Repayments + returns ever making the balance negative.
- The payoff sale taking stock a second time.

## Approaches considered

1. **Separate Lend button → own `loans` record; sale created at payoff** — *picked.*
   Sales code is untouched; holds can't leak into revenue; returns are a plain restock.
2. "Internal loan" as a payment method in the Pay panel, sale created at once and
   flagged unpaid — rejected: every revenue query must learn to skip it, and returns
   would have to go through the customer-refund flow.

## Data (schema v11)

```
stalls        id, name UNIQUE, contact, note, active, created_at
loans         id, ref UNIQUE ('LOAN-00001'), stall_id → stalls, total, repaid,
              returned_amount, status ('open'|'paid'|'cancelled'), due_date NULL,
              note, sale_id NULL → sales (set at payoff), actor, created_at, closed_at
loan_items    id, loan_id, product_id NULL, set_id NULL, name, retail, price, qty,
              returned_qty, line_total, n_name
loan_payments id, loan_id, method, amount, paid_on (date), note, actor, created_at
loan_returns  id, loan_id, loan_item_id, qty, amount, actor, created_at
```

`inventory_logs` gains `loan_id`. Reasons used: `loan` (handover, −), `loan return` (+),
`loan cancelled` (+). Balance = total − returned_amount − repaid.

## Flows

- **Lend** (`POST /pos/lend`): same validation as checkout (empty cart, shortages,
  broken sets), no payments required. One script: stock guard → insert loan →
  loan_items (products and sets, prices frozen from the cart) → logs → stock update.
  Cart, payments and customer cleared. Redirect to the loan page.
- **Loan price / discount** (decided: editable, retail shown). The lend panel lists each
  cart line at its retail price with a per-line price box (whole tögrög, 0 … retail)
  and a **Хөнгөлөлт / Discount** button that applies a % to every line at once (rounded
  to whole tögrög, still editable after). Discounted lines show retail struck through.
  loan_items stores both `retail` and the agreed `price`; total uses `price`. Set lines
  are discounted the same way as product lines.
- **Repay** (`POST /loans/<id>/pay`): amount 1 … balance (whole tögrög). If it brings
  the balance to 0 → payoff, in the same script.
- **Return** (`POST /loans/<id>/return`): qty per line up to qty − returned_qty;
  sets return their components. Refused if it would push balance below 0 (stall has
  already paid for more than it now keeps). If the return brings balance to 0 with
  repayments covering everything → payoff.
- **Payoff**: insert a sale (ref SALE-xxxxx, created_at = payoff timestamp,
  customer_note = "Дотоод зээл LOAN-xxxxx · <stall>") with sale_items = kept qty per
  line, and payments copied from loan_payments (commission computed from the method
  as checkout does). No stock change. Loan → status paid, sale_id set. If the stall
  kept nothing (everything returned, nothing paid) the loan closes with no sale.
  Voiding that sale later restocks the kept goods via `stock_taken_by`'s line-item
  fallback (there are no `sale` log rows for it) — no change to void needed.
- **Cancel** (admin, only with no repayments): returns all remaining stock, status
  cancelled.

## Pages

- `/loans` — tabs Нээлттэй / Хаагдсан; columns ref, stall, date, total, repaid,
  balance, due date (red when overdue). Header shows total outstanding.
- `/loans/<id>` — lines with returned qty, repayment history, forms for repay and
  return, link to the payoff sale once paid. Printable slip for the stall to sign.
- `/loans/stalls` — add / rename / deactivate stalls; each row shows its open balance.
- POS cart: Lend button opens a small panel: stall select, optional due date, note.

All strings go through `_()` with Mongolian entries in translations.py.

## Excel export

`GET /inventory/export.xlsx` using **openpyxl** (added to requirements.txt). Honours the
current search / category / low-stock filters. Columns: SKU, barcode, name, category,
supplier, cost, price, qty, **on loan** (qty out in open loans), stock value
(cost × qty). Header row bold and frozen, money as whole-number format, filename
`inventory-YYYY-MM-DD.xlsx`.

## Permissions

Lend (cashiers included — decided), repay and return: any logged-in user. Stall management and loan cancel: admin.
Export: anyone who can see the inventory page (it already shows cost).

## Tests

New `tests/test_loans.py` in the existing style: lend takes stock and writes logs; lend
over stock is refused and changes nothing; no loan appears in sales totals; partial
repay; return restocks and lowers balance; over-return refused; full payoff creates one
sale with the right lines/payments/date and no second stock change; voiding the payoff
sale restocks the kept qty only; cancel restores stock; xlsx export opens with openpyxl
and has the expected rows.

## Left to the builder

Exact layout/styling (follow existing tokens and the refund page's look), route
helper factoring, translation wording.
