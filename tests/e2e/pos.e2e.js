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
  console.log('after login:', p.url(), 'tiles', await p.locator('#grid .tile').count());
  // scanner-style: type with focus on body, then Enter
  await p.click('#grid-title');
  await p.keyboard.type('rtx 5060', { delay: 5 }); await p.keyboard.press('Enter');
  await p.waitForSelector('.line[data-key]', { timeout: 5000 });
  console.log('search value:', await p.inputValue('#pos-q'), '| lines:', await p.locator('.line').count(),
              '| new?', await p.locator('.line.is-new').count(), '|', (await p.locator('.l-name').first().textContent()));
  // chip filter
  await p.click('.chip:has-text("Fan")'); await p.waitForTimeout(500);
  console.log('fan chip tiles:', await p.locator('#grid .tile').count(), 'title:', await p.textContent('#grid-title'), 'url:', p.url());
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
  console.log('modal visible:', await p.isVisible('.modal'), 'focused:', await p.evaluate(() => document.activeElement.id));
  await p.click('button:has-text("Pay the rest")'); await p.waitForTimeout(700);
  console.log('pay lines:', await p.locator('#pay-lines tr').count() - 1, 'complete enabled:', await p.isEnabled('.modal-foot button.btn.big'));
  await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-pay.png' });
  await Promise.all([p.waitForNavigation(), p.click('.modal-foot button.btn.big')]);
  console.log('after checkout:', p.url(), await p.textContent('.r-head h1'));
  await p.waitForTimeout(600); await p.screenshot({ path: (process.env.OUT || '/tmp') + '/e2e-receipt.png' });
  // inventory live filter + delete on edit page
  await p.goto(B + '/inventory'); await p.fill('#inv-q', 'ryzen'); await p.waitForTimeout(600);
  console.log('inventory rows for ryzen:', await p.locator('#inv-rows tr').count());
  await p.goto(B + '/sales'); await p.fill('#sales-q', 'rtx'); await p.waitForTimeout(500);
  console.log('sales rows for rtx:', await p.locator('#sales-rows tr').count());
  // theme toggle
  await p.click('#theme-btn'); await p.waitForTimeout(300); console.log('theme:', await p.getAttribute('html', 'data-theme'));
  console.log('ERRORS:', errs.length ? errs : 'none');
  await b.close();
})().catch(e => { console.error('FAILED', e.message); process.exit(1); });
