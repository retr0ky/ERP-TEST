const { chromium } = require('playwright-core');
(async () => {
  const b = await chromium.launch({ executablePath: process.env.CHROME });
  const p = await b.newPage({ viewport: { width: 1440, height: 950 } });
  const errs = [];
  p.on('pageerror', e => errs.push('pageerror: ' + e.message));
  p.on('console', m => { if (m.type() === 'error') errs.push('console: ' + m.text()); });
  const B = process.env.BASE || 'http://127.0.0.1:5077';
  await p.goto(B + '/login');
  await p.fill('input[name=username]', process.env.ERP_USER || 'admin'); await p.fill('input[name=password]', process.env.ERP_PASS);
  await Promise.all([p.waitForNavigation(), p.click('button.btn')]);
  console.log('after login:', p.url(), '| product tiles on landing:', await p.locator('#grid .tile:visible').count(),
              '| category cards:', await p.locator('.cat-card').count());
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-home.png' });
  // scanner-style: type with focus on body, then Enter
  await p.click('.shelf-h');
  await p.keyboard.type('rtx 5060', { delay: 5 }); await p.keyboard.press('Enter');
  await p.waitForSelector('.line[data-key]', { timeout: 5000 });
  console.log('search value:', await p.inputValue('#pos-q'), '| lines:', await p.locator('.line').count(),
              '| new?', await p.locator('.line.is-new').count(), '|', (await p.locator('.l-name').first().textContent()));
  // clear the search, then open a category from its card
  await p.fill('#pos-q', ''); await p.dispatchEvent('#pos-q', 'input'); await p.waitForTimeout(400);
  console.log('back home after clearing:', await p.isVisible('#home'));
  await p.click('.cat-card:has-text("Fan")'); await p.waitForTimeout(500);
  console.log('fan card tiles:', await p.locator('#grid .tile').count(), 'title:', await p.textContent('#grid-title'), 'url:', p.url());
  // tap a tile
  await p.locator('#grid .tile').first().click(); await p.waitForTimeout(600);
  console.log('lines after tile:', await p.locator('.line').count(), 'total:', await p.textContent('#cart-total'), 'sum of lines:', await p.$$eval('.l-total', els => els.map(e => e.textContent).join(' + ')));
  // + on first line
  await p.locator('.line .qbtn[title="One more"]').first().click(); await p.waitForTimeout(600);
  console.log('bumped:', await p.locator('.line.is-bumped').count(), 'qty:', await p.locator('.qn').first().textContent());
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-cart.png' });
  console.log('blocked sale shown:', await p.isVisible('.paybar .btn.off'));
  await p.locator('.line .qbtn[title="One fewer"]').first().click(); await p.waitForTimeout(600);
  // payment
  await p.click('.paybar label.btn'); await p.waitForTimeout(500);
  console.log('pay panel visible:', await p.isVisible('.paysheet'), 'focused:', await p.evaluate(() => document.activeElement.id));
  // empty amount + a method button pays what is left; Enter in the amount box = cash
  await p.focus('#pay-amount'); await p.keyboard.press('Enter'); await p.waitForTimeout(700);
  console.log('pay lines:', await p.locator('#pay-lines tr').count(), 'complete enabled:', await p.isEnabled('#complete-btn'));
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-pay.png' });
  await Promise.all([p.waitForNavigation(), p.click('#complete-btn')]);
  console.log('after checkout:', p.url(), await p.textContent('.r-head h1'));
  await p.waitForTimeout(600); await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-receipt.png' });
  // warranty card: type a serial, save, it comes back
  const receiptUrl = p.url();
  await Promise.all([p.waitForNavigation(), p.click('a:has-text("Warranty card")')]);
  await p.fill('td.sn input >> nth=0', 'E2E-SN-0001');
  await Promise.all([p.waitForNavigation(), p.click('button[form=wc-form]:not([name])')]);
  console.log('warranty saved:', await p.inputValue('td.sn input >> nth=0'), '| sheets:', await p.locator('.wc-sheet').count(), '(want 1)');
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-warranty.png', fullPage: true });
  await p.goto(receiptUrl);
  // partial refund of one unit, then the rest
  await Promise.all([p.waitForNavigation(), p.click('a:has-text("Refund")')]);
  await p.locator('.stepper [data-step="1"]').first().click();
  console.log('refund preview:', await p.textContent('#refund-amount'));
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-refund.png' });
  await Promise.all([p.waitForNavigation(), p.click('#refund-some')]);
  console.log('after partial refund:', await p.textContent('.flash'), '| returned note:', await p.locator('.paynote:has-text("returned")').count());
  await Promise.all([p.waitForNavigation(), p.click('a:has-text("Refund")')]);
  await Promise.all([p.waitForNavigation(), p.click('button[name=all]')]);
  console.log('after full refund:', await p.textContent('.flash'), '| stamp:', await p.isVisible('.void-stamp'),
              '| refund link left:', await p.locator('a:has-text("Refund")').count());
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-refunded.png' });
  // inventory live filter + delete on edit page
  await p.goto(B + '/inventory'); await p.fill('#inv-q', 'ryzen'); await p.waitForTimeout(600);
  console.log('inventory rows for ryzen:', await p.locator('#inv-rows tr').count());
  await p.goto(B + '/sales'); await p.fill('#sales-q', 'rtx'); await p.waitForTimeout(500);
  console.log('sales rows for rtx:', await p.locator('#sales-rows tr').count());
  // burger menu + themes
  await p.click('#menu-btn'); await p.waitForTimeout(400);
  console.log('menu open:', await p.isVisible('#drawer .drawer-links'), '| links:', await p.locator('#drawer .drawer-links a').count());
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-menu.png' });
  for (const t of ['ocean', 'sage', 'plum', 'clay', 'dark', 'light']) {
    await p.click(`.theme-opt[data-theme-key="${t}"]`); await p.waitForTimeout(250);
    console.log('theme:', await p.getAttribute('html', 'data-theme'));
  }
  await p.keyboard.press('Escape'); await p.waitForTimeout(400);
  console.log('menu closed by Esc:', !(await p.evaluate(() => document.documentElement.classList.contains('menu-open'))));
  for (const t of ['ocean', 'clay']) {
    await p.evaluate((t) => localStorage.setItem('erp-theme', t), t);
    await p.goto(B + '/pos'); await p.waitForTimeout(300);
    await p.screenshot({ path: (process.env.OUT || '/tmp') + `/e2e-theme-${t}.png` });
  }
  await p.evaluate(() => localStorage.removeItem('erp-theme'));
  await p.setViewportSize({ width: 390, height: 844 }); await p.goto(B + '/pos'); await p.waitForTimeout(300);
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-phone.png' });
  await p.click('#menu-btn'); await p.waitForTimeout(400);
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-phone-menu.png' });
  console.log('ERRORS:', errs.length ? errs : 'none');
  await b.close();
})().catch(e => { console.error('FAILED', e.message); process.exit(1); });
