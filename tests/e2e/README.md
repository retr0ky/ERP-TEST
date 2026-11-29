# Browser test (optional, not part of pytest)

Drives the real POS in headless Chromium: category landing, scanner-style typing +
Enter, category card, tile tap, +/- quantity, the out-of-stock block, payment sheet,
checkout, partial and full refund, inventory and sales live search, the burger menu
and every theme, and a phone-width layout. Prints each step and any browser
console errors (expect `ERRORS: none`).

**Never point it at the live Turso database** - it completes a real sale.

```bash
cp erp.db /tmp/e2e.db          # throwaway copy; set an admin password in it you know
TURSO_URL= TURSO_DATABASE_URL= ERP_DB=/tmp/e2e.db ERP_PORT=5077 ERP_SECRET_KEY=x python3 app.py &
npm i playwright-core          # anywhere outside the repo
CHROME=/path/to/chrome ERP_PASS=yourpass NODE_PATH=./node_modules node tests/e2e/pos.e2e.js
```

It assumes the sample data in `erp.db` (an "rtx 5060" product, a "Fan" category
whose first product has 1 in stock). Adjust the steps if the data changes.
