# Frontend redesign (2026-11-28)

Handoff notes. If the work stopped part-way, the checklist at the bottom says what is
done. Backend routes, form field names, element IDs used by JS and the AJAX contract
(`X-FX` cart partial, `/pos/search` JSON, `/inventory/search` JSON, `/sales?format=json`)
are **unchanged**. Only templates and `static/style.css` change, plus the small JS in
the templates.

## Who it is for

A cashier at the counter of a PC-parts shop (₮, Cyrillic product names, barcode
scanner, sometimes a phone or tablet). The main job: find a product fast, build the
cart, take split payment, print the receipt. The admin also manages stock and sales.

## Direction: "the till roll"

The memorable thing is the **cart drawn as a thermal receipt**: off-white paper,
monospace print, a torn zigzag edge, lines that "print in" as they are added, the
total in big figures. Everything around it is quiet and functional.

- No glows, no gradient buttons, no coloured shadows, no radial background blobs.
- One accent: **price-tag yellow** (`--accent #FFD23F`) with dark ink on top, used
  only for the primary action on a screen (Take payment, Complete sale, Add product,
  the active nav item marker, the selected search hit).
- **Red only means danger**: delete, void, out of stock, errors.
- **Green only means money back / OK**: change due, stock in.
- Light theme by default (shops are bright), dark theme available, or follow the OS.
  The receipt stays paper-coloured in both, because it is paper.

## Tokens (`static/style.css`, `:root`)

| token | light | dark | role |
| --- | --- | --- | --- |
| `--bg` | `#E8EBEE` | `#121417` | page (counter laminate) |
| `--surface` | `#FFFFFF` | `#1B1E22` | panels, tables, tiles |
| `--surface-2` | `#F3F5F7` | `#23272C` | hover, header rows, inputs |
| `--ink` | `#14171A` | `#ECEEF1` | text |
| `--ink-2` | `#5A636D` | `#9AA3AD` | secondary text |
| `--rule` | `#D5DAE0` | `#30353B` | borders |
| `--accent` | `#FFD23F` | `#FFD23F` | primary action fill |
| `--on-accent` | `#14171A` | `#14171A` | text on accent |
| `--danger` | `#C62A1F` | `#FF6B5E` | destructive / out of stock |
| `--ok` | `#1D7A45` | `#4CC38A` | change due, stock in |
| `--paper` | `#FBFAF5` | `#F2F0E8` | receipt paper (both themes) |
| `--paper-ink` | `#1C1B18` | `#1C1B18` | receipt text |

Type: **Onest** (has Cyrillic) for the UI; **IBM Plex Mono** (Cyrillic) only inside
the receipt/cart paper and on the printed receipt. Both are **self-hosted** in
`static/fonts/` via `static/fonts.css` (latin, latin-ext, cyrillic subsets, OFL):
the app's CSP (`CSP` in `app.py`) only allows same-origin styles, and a till may be
offline. Fallbacks are system fonts. Scale: 13 / 14 / 16 / 20 / 28 / 40 px.

Radius: 6px controls, 10px panels; the receipt has square corners (paper).

## Motion

- Cross-page: View Transitions API (`@view-transition { navigation: auto }`), a fast
  fade; the top bar does not move. Browsers without it just navigate.
- Cart: when `erpFx` swaps the cart partial, rows whose key is new get `.is-new`
  (print-in: grow from 0 height + fade); rows whose qty changed get `.is-bumped`
  (number pulse). The total counts to its new value.
- Product tile tap: press-down scale, then a short yellow "added" flash.
- Modals: backdrop fade + sheet rise (bottom sheet on phones); they also animate
  **out** (visibility/opacity transitions, not `display:none`).
- Toast: slides up from the bottom.
- All of it is off under `prefers-reduced-motion`.

## Layout changes

- **Top bar**: one row. Brand, nav (scrolls sideways on phones), user + theme
  toggle + log out on the right. The theme picker is now Auto / Light / Dark
  (`localStorage['erp-theme']`; old palette names fall back to Auto).
- **POS**: the product grid is on the page (no "Browse products" modal). One search
  box above it filters the grid live; Enter or a scanner adds the highlighted
  (first) tile; arrow keys move the highlight. Category chips are one scrolling row.
  The receipt column is sticky on the right (≥ 1000px). On phones a sticky bottom
  bar shows item count + total and jumps to the receipt.
- **Inventory**: row actions are quiet: `Stock`, `Edit`, `+ Cart`. Delete moved to the
  product edit page (admin), so it can't be hit by mistake in a dense table.
- **Sales / Logs / Accounts / Receipt / forms**: same content, restyled; dates stay on
  one line; VOIDED is a red stamp.

## Checklist

- [x] Plan + tokens (this file)
- [x] `static/style.css` rewritten
- [x] `base.html` (top bar, theme toggle, view transitions, shared confirm + toast JS)
- [x] `pos.html` + `_cart_panel.html` (inline grid, receipt cart, animations)
- [x] `inventory.html` + `_inv_rows.html`, `product_form.html` (delete moved)
- [x] `sales.html`, `receipt.html`, `logs.html`, `accounts.html`
- [x] `login.html`, `admin_pin.html`, `adjust.html`, `set_form.html`, `error.html`
- [x] Screenshots at 1440px and 390px, light + dark; fix what looks off
- [x] Test suites still pass (`python3 -m pytest`)
- [x] Browser run of the whole sale in Chromium (`tests/e2e/`): no console errors
- [x] README / CHANGELOG updated

## Things worth knowing (found while building)

- The shared helpers (`ERP.money`, `ERP.toast`) are in `<head>` on purpose: some
  page scripts (sales.html) sit inside `{% block content %}` and run before the end
  of `<body>`.
- The cart partial carries its payment lines as JSON (`<script id="pay-data">`), so
  `initPay()` reads fresh data after every AJAX swap instead of the page-load copy.
- `erpFx` (pos.html) is the only thing that repaints the cart. Its out-of-order guard
  (`fxSeq`) must stay.
- Set tiles post to `/pos/add/set/<id>/items`. The old browse modal built that URL
  with `/\/0$/` and posted to set 0, so adding a set from a search never worked.
  Fixed with `/\/0\/items$/`.
- While searching, sets are placed **after** the products (DOM order = Enter order), so
  a barcode scan adds the product, not a set that contains it.
- Picking a category clears the search text (same as before the redesign).
- `/pos/search` JSON now also has `low` (the product's reorder level) for the amber
  "N left" on tiles. That is the only backend change.
- The `.till` column is `position: sticky`, which makes its own stacking context;
  it has `z-index: 50` so the payment sheet inside it covers the top bar.
- Local scripts: `.env` sets `TURSO_URL`, which wins over `ERP_DB`. Blank
  `TURSO_URL` and `TURSO_DATABASE_URL` for anything that should touch a copy
  (the pytest suites already do).
