#!/usr/bin/env node
// Exact browser acceptance of frozen multi-day reports. No account/profile use.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const manifestArg = process.argv.indexOf('--manifest');
if (manifestArg < 0 || !process.argv[manifestArg + 1]) {
  console.error('Usage: node scripts/verify_report_browser.cjs --manifest output/report-acceptance/manifest.json [--prove-oracle]');
  process.exit(2);
}
const manifest = JSON.parse(fs.readFileSync(process.argv[manifestArg + 1], 'utf8'));
let playwright;
for (const directory of [process.cwd(), ...(process.env.NODE_PATH || '').split(path.delimiter).filter(Boolean),
  '/Users/ycc/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules']) {
  try { playwright = require(require.resolve('playwright', { paths: [directory] })); break; } catch {}
}
if (!playwright) throw new Error('Playwright is required for browser acceptance; Python checks alone are not browser verification.');
const launch = {headless: true};
const executable = process.env.STOCK_BROWSER_EXECUTABLE || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
if (fs.existsSync(executable)) launch.executablePath = executable;
const widths = [1440, 760, 480];
const markets = ['us', 'taiwan', 'crypto'];
const bucket = value => ['twse', 'tpex'].includes(value) ? 'taiwan' : value;
const clean = value => value.replace(/\s+/g, ' ').trim();

async function verifyRows(page, expected, market) {
  const actual = await page.locator('#valuation-rows tr:visible').evaluateAll(rows => rows.map(row => ({
    symbol: row.dataset.symbol, market: row.dataset.market, delta: row.dataset.earningsDays,
    price: row.cells[1].textContent.trim(),
    label: row.cells[row.cells.length - 1].querySelector('span')?.textContent.trim(),
    detail: row.cells[row.cells.length - 1].querySelector('.muted')?.textContent.trim() || '',
  })));
  const symbols = Object.keys(expected).filter(symbol => bucket(expected[symbol].market) === market).sort();
  assert.deepEqual(actual.map(row => row.symbol).sort(), symbols, `${market}: missing/extra ticker`);
  for (const row of actual) {
    const correct = expected[row.symbol];
    assert.equal(row.market, correct.market, `${row.symbol}: market`);
    assert.equal(row.price, correct.price, `${row.symbol}: close`);
    assert.equal(clean(row.label || ''), correct.label, `${row.symbol}: exact earnings date/status`);
    assert.equal(clean(row.detail), correct.detail, `${row.symbol}: timezone/confirmation`);
    assert.equal(row.delta, correct.delta == null ? '' : String(correct.delta), `${row.symbol}: reminder/sort date`);
    const card = page.locator(`article[data-symbol="${row.symbol}"]`);
    assert.equal(await card.count(), 1, `${row.symbol}: card missing`);
    assert.equal(clean(await card.locator('.metrics .metric').first().locator('.metric-value').innerText()), correct.label, `${row.symbol}: card disagrees with table`);
  }
  return actual;
}

async function verifySorting(page, expected, market) {
  await page.selectOption('#valuation-sort', 'earnings_soon');
  const actual = await page.locator('#valuation-rows tr:visible').evaluateAll(rows => rows.map(row => row.dataset.symbol));
  const symbols = Object.keys(expected).filter(symbol => bucket(expected[symbol].market) === market);
  symbols.sort((a,b) => (expected[a].delta ?? Infinity) - (expected[b].delta ?? Infinity) || a.localeCompare(b));
  assert.deepEqual(actual, symbols, `${market}: earnings sort must match verified reminder dates`);
  await page.selectOption('#valuation-sort', 'symbol');
}

(async () => {
  const browser = await playwright.chromium.launch(launch);
  let checks = 0;
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    // Static reports must work without a network or a local save server.
    await page.route(/^https?:/, route => route.abort());
    for (const testCase of manifest.cases) {
      await page.emulateMedia({media:'screen'});
      await page.goto(pathToFileURL(testCase.html).href);
      for (const width of widths) {
        await page.setViewportSize({width, height:1000});
        for (const market of markets) {
          await page.locator(`[data-market-tab="${market}"]`).click();
          await verifyRows(page, testCase.rows, market);
          await verifySorting(page, testCase.rows, market);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false,
            `${testCase.id}: page overflow ${width}/${market}`);
          checks += 1;
        }
      }
      // Check state after actual UI interaction, not merely an event firing.
      await page.locator('[data-market-tab="us"]').click();
      await page.locator('#toggle-valuation').click();
      assert.equal(await page.locator('#valuation-body').isVisible(), false);
      await page.locator('#toggle-valuation').click();
      assert.equal(await page.locator('#valuation-body').isVisible(), true);
      await page.locator('#theme-toggle').click();
      const firstTheme = await page.locator('html').getAttribute('data-theme');
      await page.locator('#theme-toggle').click();
      assert.notEqual(await page.locator('html').getAttribute('data-theme'), firstTheme);
      await page.emulateMedia({media:'print'});
      assert.equal(await page.locator('#valuation-table').isVisible(), true);
      console.log('PASS', testCase.id, 'exact values, all markets/widths, sort, collapse, themes, print');
    }
    if (process.argv.includes('--prove-oracle')) {
      const testCase = manifest.cases.find(value => value.id === 'after-same-day-publication');
      assert.ok(testCase, 'mutation case must exist');
      await page.emulateMedia({media:'screen'});
      await page.goto(pathToFileURL(testCase.html).href);
      await page.locator('[data-market-tab="us"]').click();
      for (const mutation of ['date','price','market','countdown']) {
        const row = page.locator('#valuation-rows tr[data-symbol="AAPL"]');
        const original = await row.evaluate(el => el.outerHTML);
        await row.evaluate((el, type) => {
          if (type === 'date') el.cells[el.cells.length-1].querySelector('span').textContent = '11/09 美東盤後';
          if (type === 'price') el.cells[1].textContent = 'N/A';
          if (type === 'market') el.dataset.market = 'twse';
          if (type === 'countdown') el.dataset.earningsDays = '0';
        }, mutation);
        await assert.rejects(() => verifyRows(page, testCase.rows, 'us'), assert.AssertionError,
          `browser oracle missed deliberate corruption: ${mutation}`);
        await row.evaluate((el, html) => { el.outerHTML = html; }, original);
        console.log('PASS rejected deliberate browser corruption:', mutation);
      }
    }
    assert.deepEqual(errors, [], 'uncaught browser errors');
    console.log(`PASS ${checks} market/viewport/day combinations; no browser errors`);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
