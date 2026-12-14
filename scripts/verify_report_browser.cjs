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
  const funnel = await page.evaluate(() => Array.from(document.querySelectorAll(
    '#data-health-gate, #daily-summary, #portfolio-overview')).map(el => el.id));
  assert.deepEqual(funnel, ['data-health-gate','daily-summary','portfolio-overview']);
  assert.equal(await page.locator('[data-funnel-market]:visible:not([data-funnel-market="'+market+'"])').count(), 0);
  const queue = page.locator('#daily-summary [data-funnel-market="'+market+'"]');
  assert.equal(await queue.getAttribute('hidden'), null);
  const queuedSymbols = await queue.locator('[data-action-symbol]').evaluateAll(rows => rows.map(row => row.dataset.actionSymbol));
  assert.equal(new Set(queuedSymbols).size, queuedSymbols.length, 'a ticker should occur once in the action queue');
  assert.ok(queuedSymbols.every(symbol => expected[symbol] && bucket(expected[symbol].market) === market),
    'action rows must all belong to the selected market');
  assert.ok(await queue.locator('[data-action-symbol]:visible').count() <= 5, 'at most five default action rows');
  const tab = page.locator('.market-tabs [aria-selected="true"]');
  assert.equal(await tab.count(), 1);
  assert.equal(await tab.getAttribute('data-market-tab'), market);
  const tabPanel = page.locator('#' + await tab.getAttribute('aria-controls'));
  assert.equal(await tabPanel.isVisible(), true);
  assert.equal(await tabPanel.getAttribute('aria-labelledby'), await tab.getAttribute('id'));
  assert.deepEqual(await page.locator('.toc a').evaluateAll(links => links.map(link => document.querySelector(link.hash)?.id)),
    ['data-health-gate','morning-actions','portfolio-overview','strategy-screener','market-overview','earnings','trade-journal','tickers']);
  assert.ok(await page.locator('.toc').evaluate(el => el.scrollWidth <= el.clientWidth), 'navigation should wrap without horizontal scrolling');
  assert.ok(await page.locator('.toc').evaluate(el => el.previousElementSibling.id === 'market-workspace' && getComputedStyle(el).position === 'sticky'));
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

async function verifyPeriodSafety(page, expected) {
  for (const [symbol, correct] of Object.entries(expected)) {
    const row = page.locator(`#valuation-rows tr[data-symbol="${symbol}"]`);
    const card = page.locator(`article[data-symbol="${symbol}"]`);
    assert.equal(await row.isVisible(), true, `${symbol}: period acceptance row missing`);
    assert.equal(clean(await row.locator('.eps-outlook-values').innerText()), correct.eps, `${symbol}: EPS period/value`);
    assert.equal(clean(await row.locator('.eps-outlook').evaluate(el => el.previousElementSibling.textContent)), correct.pe,
      `${symbol}: P/E basis/value`);
    if (correct.signal) assert.equal(clean(await row.locator('.eps-outlook-signal').innerText()), correct.signal);
    for (const forbidden of correct.forbidden || []) {
      assert.ok(!(await row.innerText()).includes(forbidden), `${symbol}: unverified estimate/claim leaked: ${forbidden}`);
    }
    if (symbol === 'LEGACY') {
      assert.equal(await row.getAttribute('data-forward-pe'), '', 'legacy estimate leaked into sorting');
      assert.equal(await row.getAttribute('data-eps-growth'), '', 'legacy growth leaked into sorting');
      assert.equal(await card.getAttribute('data-forward-pe'), '', 'legacy estimate leaked into card state');
      assert.equal(await card.getAttribute('data-eps-growth'), '', 'legacy growth leaked into card state');
    }
    if (correct.blocked) {
      assert.equal(await card.locator('.execution-status.blocked').count(), 1, `${symbol}: stale close must block execution`);
      assert.equal(clean(await card.locator('.execution-waiting-title').innerText()), '價格資料未確認，暫停操作判斷');
      assert.equal(await card.locator('.execution-plan-grid').count(), 0, `${symbol}: blocked plan leaked sizing/prices`);
      assert.equal(await card.locator('.execution-watch-reference').count(), 0, `${symbol}: blocked plan leaked watch prices`);
      assert.equal(await card.locator('.market-reading').count(), 0, `${symbol}: blocked plan leaked operator framework`);
      assert.ok((await card.innerText()).includes('資料未確認，暫停操作判斷'), `${symbol}: missing health execution warning`);
    }
    if (correct.old_session) {
      const health = page.locator('#data-health-gate [data-funnel-market="us"]');
      assert.ok((await health.innerText()).includes('應有交易日 ' + correct.expected_session));
      assert.ok((await health.locator('[data-market-price-lag]').innerText()).includes(correct.old_session));
      assert.ok((await card.locator('[data-ticker-price-lag]').innerText()).includes(correct.expected_session));
      const chart = card.locator('.price-structure');
      const plot = chart.locator('svg.price-structure-svg');
      if (!await chart.getAttribute('data-chart-rendered')) assert.equal(await plot.count(), 0, 'chart must render on demand');
      if (!await chart.evaluate(node => node.open)) await chart.locator(':scope > summary').click();
      await plot.waitFor({state: 'visible'});
      assert.equal(await plot.locator('.price-line-close').count(), 1);
      assert.ok(await plot.locator('.price-chart-tick').count() > 1);
      assert.ok((await chart.locator('[data-chart-price-lag]').innerText()).includes(correct.expected_session));
      assert.equal(await chart.locator('.price-chart-caption time').getAttribute('datetime'), correct.old_session);
      assert.equal(await chart.locator('.price-chart-values dd').first().innerText(), correct.old_close);
      assert.equal(await chart.locator('.price-level-pivot, .price-line-adam').count(), 0);
      const history = chart.locator('.price-chart-history');
      if (!await history.getAttribute('data-chart-rendered')) {
        assert.equal(await history.locator('tbody tr').count(), 0, 'daily rows must render on demand');
      }
      await history.locator('summary').click();
      await history.locator('tbody tr').first().waitFor({state: 'visible'});
      assert.equal(await history.locator('tbody tr').count(), 60, 'expand/collapse must preserve one row per day');
      assert.equal(await history.locator('tbody tr').first().locator('th').innerText(), correct.old_session);
      assert.equal(await history.locator('tbody tr').first().locator('td').first().innerText(), correct.old_close);
      await history.locator('summary').click();
    } else {
      assert.equal(await card.locator('[data-ticker-price-lag], [data-chart-price-lag]').count(), 0);
    }
  }
}

async function verifySma10(page, testCase) {
  const group = page.locator('[data-sma10-us]');
  assert.equal(await group.isVisible(), true, '10MA monitor must be visible in US');
  assert.equal(await group.locator('[data-sma10-priority]').count(), testCase.priority_count);
  assert.equal(await group.locator('[data-sma10-symbol]').count(), testCase.monitor_count);
  const priority = group.locator('details').nth(0);
  const reduction = group.locator('details').nth(1);
  if (!(await priority.evaluate(el => el.open))) await priority.locator('summary').click();
  if (!(await reduction.evaluate(el => el.open))) await reduction.locator('summary').click();
  assert.ok((await priority.innerText()).includes('10MA 不參與加碼判斷'));
  const googl = clean(await group.locator('[data-sma10-symbol="GOOGL"]').innerText());
  for (const expected of ['收盤 98.00', '10MA 100.00', '乖離 -2.00%', '接近 10MA', '連續兩個交易日收盤跌破', '雙來源已核對']) {
    assert.ok(googl.includes(expected), `GOOGL 10MA evidence missing: ${expected}`);
  }
  const entry = group.locator('[data-sma10-priority="GOOGL"]');
  assert.equal(await entry.isVisible(), true, 'entry and reduction references must coexist');
  assert.match(await entry.locator('[data-entry-check="breakout"]').innerText(), /突破進場/);
  assert.match(await entry.locator('[data-entry-check="pullback"]').innerText(), /回檔進場/);
  const actions = page.locator('#market-actions-us');
  const googlAction = actions.locator('[data-action-symbol="GOOGL"]');
  assert.equal(await googlAction.count(), 1);
  assert.equal(await googlAction.locator('xpath=ancestor::div[@data-action-list]').getAttribute('data-action-list'), 'holding');
  assert.match(await googlAction.locator('[data-action-reason="10MA 減碼參考"]').textContent(), /連續兩個交易日收盤跌破/);
  assert.equal(await googlAction.locator('[data-action-reason="右側加碼檢查"]').count(), 1);
  assert.equal(await actions.locator('[data-action-symbol="TSLA"] [data-action-reason="10MA 減碼參考"]').count(), 0);
  await page.selectOption('#strategy-screen-select', 'unusual');
  const unusual = page.locator('[data-strategy-panel="unusual"] [data-symbol="GOOGL"]');
  assert.equal(await unusual.locator('[data-strategy-score]').innerText(), '55');
  assert.match(await unusual.locator('[data-strategy-score]').getAttribute('class'), /strategy-score-neutral/);
  assert.doesNotMatch(await unusual.locator('[data-strategy-score]').getAttribute('class'), /health-tone/);
  assert.match(await unusual.locator('[data-health-score]').innerText(), /^健診 \d+$/);
  assert.equal(await page.locator('#strategy-screen-select option:checked').innerText(), '今日異動（1）');
  const evidence = unusual.locator('details.strategy-health-evidence');
  const evidenceControl = evidence.locator('summary');
  await evidenceControl.focus();
  await page.keyboard.press('Enter');
  assert.equal(await evidence.locator('dl').isVisible(), true);
  assert.match(await evidence.locator('dl').innerText(), /相對動能.+分/);
  await page.keyboard.press('Space');
  assert.equal(await evidence.locator('dl').isVisible(), false);
  await page.selectOption('#strategy-screen-select', 'overall');
  const tsla = clean(await group.locator('[data-sma10-symbol="TSLA"]').innerText());
  assert.ok(tsla.includes('來源衝突'));
  assert.ok(tsla.includes('1.00%，價格口徑待核對'));
  assert.ok(tsla.includes('yahoo 100.0000（拆股調整）') && tsla.includes('nasdaq 99.0000（口徑待確認）'));
  assert.ok(!tsla.includes('10MA 100.00'), 'unverified 10MA must not be shown as actionable');
}

(async () => {
  const browser = await playwright.chromium.launch(launch);
  let checks = 0;
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    // Static reports must work without a network or a local save server.
    await page.route(/^https?:/, route => route.abort());
    let savedPayload, remote, revision;
    await page.route('http://127.0.0.1:8765/api/**', async route => {
      const req = route.request();
      const headers = {'Access-Control-Allow-Origin':'null', 'Access-Control-Allow-Methods':'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers':'Content-Type, X-Stock-Daily-Token, If-Match'};
      let result = {};
      if (req.method() === 'GET') result = {research_state:remote, revision:String(revision)};
      if (req.method() === 'POST') {
        savedPayload = req.postDataJSON();
        assert.equal(req.headers()['if-match'], String(revision));
        assert.ok(savedPayload.partial);
        for (const [symbol, changes] of Object.entries(savedPayload.research_state.tickers)) {
          Object.assign(remote.tickers[symbol], changes);
        }
        result = {revision:String(++revision)};
      }
      await route.fulfill({status:200, headers, contentType:'application/json', body:JSON.stringify(result)});
    });
    for (const testCase of manifest.cases) {
      await page.clock.setFixedTime(new Date(testCase.at));
      await page.emulateMedia({media:'screen'});
      await page.goto(pathToFileURL(testCase.html).href);
      for (const width of widths) {
        await page.setViewportSize({width, height:1000});
        for (const market of markets) {
          await page.locator(`[data-market-tab="${market}"]`).click();
          await verifyRows(page, testCase.rows, market);
          await verifySorting(page, testCase.rows, market);
          if (testCase.us_margin) {
            const margin = page.locator('#us-margin-context');
            assert.equal(await margin.isVisible(), market === 'us', 'US leverage panel must follow the market tab');
            if (market === 'us') {
              assert.equal(clean(await margin.locator('.taiwan-margin-value').innerText()), testCase.us_margin.debt);
              const content = await margin.innerText();
              assert.ok(content.includes('資料月 ' + testCase.us_margin.month + '（月資料）'));
              assert.ok(content.includes('月增 ' + testCase.us_margin.mom));
              assert.ok(content.includes('近 3 月 ' + testCase.us_margin.three_month));
              assert.ok(!content.includes('25%'), 'a regulatory minimum is not a market measurement');
            }
          }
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
      await page.emulateMedia({media:'screen'});
      const review = await page.evaluate(() => window.__serverResearch.AAPL);
      assert.ok(review.last_reviewed_at, 'fixture must carry an existing review timestamp');
      remote = await page.evaluate(() => JSON.parse(JSON.stringify(window.__researchSeed)));
      revision = 1;
      savedPayload = null;
      const note = page.locator('textarea[data-note="AAPL"]');
      await note.evaluate(el => { for (let p=el.parentElement; p; p=p.parentElement) if (p.tagName==='DETAILS') p.open=true; });
      const edited = '驗收草稿 ' + testCase.id;
      await note.fill(edited);
      await page.locator('#save-to-db').click();
      await page.waitForFunction(() => window.__serverResearch?.AAPL?.note?.startsWith('驗收草稿') &&
        document.querySelector('#save-status').textContent === '已同步 SQLite');
      assert.deepEqual(savedPayload.research_state.tickers, {AAPL:{note:edited}});
      assert.equal(remote.tickers.AAPL.last_reviewed_at, review.last_reviewed_at);
      assert.equal(remote.tickers.AAPL.review_status, review.review_status);
      remote.tickers.AAPL.note = '另一視窗已儲存 ' + testCase.id;
      revision++;
      await page.locator('#read-from-db').click();
      await page.waitForFunction(() => window.__serverResearch?.AAPL?.note?.startsWith('另一視窗已儲存'));
      assert.equal(await note.inputValue(), remote.tickers.AAPL.note);
      console.log('PASS', testCase.id, 'exact values, all markets/widths, sort, collapse, themes, print, save metadata');
    }
    let safetyChecks = 0;
    assert.ok(manifest.safety_cases?.length, 'rebuild acceptance fixtures: EPS/execution safety cases are required');
    for (const testCase of manifest.safety_cases || []) {
      await page.clock.setFixedTime(new Date(testCase.at));
      await page.emulateMedia({media:'screen'});
      await page.goto(pathToFileURL(testCase.html).href);
      await page.locator('[data-market-tab="us"]').click();
      for (const width of widths) {
        await page.setViewportSize({width, height:1000});
        await verifyPeriodSafety(page, testCase.rows);
        await page.selectOption('#valuation-sort', 'forward_pe_asc');
        assert.deepEqual(await page.locator('#valuation-rows tr:visible').evaluateAll(rows => rows.map(row => row.dataset.symbol)),
          ['MSTR', 'ANNUAL', 'LEGACY'], 'P/E sorting must use verified displayed basis, not legacy forward P/E');
        await page.selectOption('#valuation-sort', 'eps_growth_desc');
        assert.deepEqual(await page.locator('#valuation-rows tr:visible').evaluateAll(rows => rows.map(row => row.dataset.symbol)),
          ['ANNUAL', 'LEGACY', 'MSTR'], 'unverified legacy growth must not rank first');
        await page.selectOption('#valuation-sort', 'symbol');
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false,
          `${testCase.id}: page overflow ${width}`);
        safetyChecks += 1;
      }
      console.log('PASS', testCase.id, 'literal NTM/annual values, legacy suppression, blocked execution, three widths');
      if (process.argv.includes('--prove-oracle')) {
        for (const mutation of ['period', 'execution']) {
          await page.goto(pathToFileURL(testCase.html).href);
          await page.locator('[data-market-tab="us"]').click();
          if (mutation === 'period') {
            await page.locator('#valuation-rows tr[data-symbol="MSTR"] .eps-outlook-values')
              .evaluate(el => { el.textContent = 'TTM -60.88／下一財年 60.81'; });
          } else {
            await page.locator('article[data-symbol="LEGACY"] .execution-plan').evaluate(el => {
              el.insertAdjacentHTML('beforeend', '<div class="execution-plan-grid">部位上限 999 單位</div>');
            });
          }
          await assert.rejects(() => verifyPeriodSafety(page, testCase.rows), assert.AssertionError,
            `browser oracle missed deliberate safety corruption: ${mutation}`);
          console.log('PASS rejected deliberate browser corruption:', mutation);
        }
      }
    }
    const sma10 = manifest.sma10_case;
    assert.ok(sma10, 'rebuild acceptance fixtures: 10MA safety case is required');
    await page.clock.setFixedTime(new Date(sma10.at));
    await page.emulateMedia({media:'screen'});
    await page.goto(pathToFileURL(sma10.html).href);
    for (const width of widths) {
      await page.setViewportSize({width, height:1000});
      await page.locator('[data-market-tab="us"]').click();
      await verifySma10(page, sma10);
      for (const market of ['taiwan', 'crypto']) {
        await page.locator(`[data-market-tab="${market}"]`).click();
        assert.equal(await page.locator('[data-sma10-us]').isVisible(), false,
          `10MA monitor must not leak into ${market}`);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false,
          `10MA fixture overflow ${width}/${market}`);
      }
      await page.locator('[data-market-tab="us"]').click();
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false,
        `10MA fixture overflow ${width}/us`);
    }
    if (process.argv.includes('--prove-oracle')) {
      const row = page.locator('[data-sma10-symbol="GOOGL"]');
      await row.evaluate(el => { el.innerHTML = el.innerHTML.replace('收盤 98.00', '收盤 99.00'); });
      await assert.rejects(() => verifySma10(page, sma10), assert.AssertionError,
        'browser oracle missed deliberate 10MA price corruption');
      await page.goto(pathToFileURL(sma10.html).href);
      await page.locator('[data-market-tab="us"]').click();
    }
    await page.clock.setFixedTime(new Date('2026-12-05T00:00:01+08:00'));
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    assert.equal(await page.locator('[data-sma10-us]').isVisible(), false,
      'expired 10MA references must be hidden');
    console.log('PASS 10MA: separate entry/reduction, exact evidence, market isolation, three widths and expiry');
    // The open file must become read-only for plans across a new close,
    // including when the Mac has just woken and the scheduler is still fetching.
    const early = manifest.cases.find(value => value.id === 'early-login-before-us-close');
    assert.ok(early);
    await page.setViewportSize({width:480,height:1000});
    await page.clock.setFixedTime(new Date('2026-10-29T03:59:59+08:00'));
    await page.goto(pathToFileURL(early.html).href);
    await page.locator('[data-market-tab="us"]').click();
    assert.equal(await page.locator('#report-expiry-note').isVisible(), false);
    assert.equal(await page.locator('#daily-summary').isVisible(), true);
    await page.clock.setFixedTime(new Date('2026-10-29T04:00:00+08:00'));
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    assert.equal(await page.locator('#report-expiry-note').isVisible(), true);
    assert.equal(await page.locator('#daily-summary').isVisible(), false);
    assert.equal(await page.locator('.execution-plan:visible').count(), 0);
    assert.ok(await page.locator('#valuation-rows tr:visible').count() > 0, 'old close remains available as dated evidence');
    await page.locator('[data-market-tab="taiwan"]').click();
    assert.equal(await page.locator('#report-expiry-note').isVisible(), false, 'US expiry must not disable Taiwan');
    await page.clock.setFixedTime(new Date('2026-10-29T13:30:00+08:00'));
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    assert.equal(await page.locator('#report-expiry-note').isVisible(), true);
    assert.equal(await page.locator('#daily-summary').isVisible(), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
    console.log('PASS open report expires at each market close and keeps dated quotes visible');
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
    const liveIndex = process.argv.indexOf('--live-margin-report');
    if (liveIndex >= 0) {
      await page.clock.setFixedTime(new Date());
      const baselineIndex = process.argv.indexOf('--live-provider-baseline');
      const providerRows = baselineIndex >= 0 ? JSON.parse(fs.readFileSync(process.argv[baselineIndex + 1], 'utf8')).rows : [];
      const periodBaselineIndex = process.argv.indexOf('--live-period-baseline');
      const periodRows = periodBaselineIndex >= 0 ? JSON.parse(fs.readFileSync(process.argv[periodBaselineIndex + 1], 'utf8')).rows : [];
      // Optional spot-check against this run's independently recorded FINRA
      // baseline. Not used for arbitrary future months in automated CI.
      const expected = manifest.cases[0].us_margin;
      assert.ok(expected, 'a recorded FINRA baseline is required');
      await page.emulateMedia({media:'screen'});
      await page.goto(pathToFileURL(path.resolve(process.argv[liveIndex + 1])).href);
      for (const width of [1440,1024,760,480]) {
        await page.setViewportSize({width,height:1000});
        for (const market of markets) {
          await page.locator(`[data-market-tab="${market}"]`).click();
          const visibleMarkets = await page.locator('#valuation-rows tr:visible').evaluateAll(rows => rows.map(row => row.dataset.market));
          assert.ok(visibleMarkets.every(value => bucket(value) === market), 'published report mixed markets');
          for (const expectedRow of providerRows.filter(row => bucket(row.market) === market)) {
            const row = page.locator(`#valuation-rows tr[data-symbol="${expectedRow.symbol}"]`);
            assert.equal(await row.isVisible(), true, `${expectedRow.symbol}: provider row missing`);
            assert.equal(await row.locator('td').nth(1).innerText().then(text => Number(text.replaceAll(',', '').trim())), expectedRow.close,
              `${expectedRow.symbol}: official completed close`);
            if (expectedRow.rsi != null) {
              assert.equal(Number(await row.getAttribute('data-rsi')), expectedRow.rsi, `${expectedRow.symbol}: RSI`);
            }
            if (expectedRow.price_date) {
              assert.ok((await page.locator(`article[data-symbol="${expectedRow.symbol}"] .price-asof`).innerText()).includes(expectedRow.price_date),
                `${expectedRow.symbol}: original price date is missing`);
            }
            if (expectedRow.no_earnings) assert.ok((await row.locator('td').last().innerText()).includes('不適用'));
          }
          for (const expectedRow of periodRows.filter(row => bucket(row.market) === market)) {
            const row = page.locator(`#valuation-rows tr[data-symbol="${expectedRow.symbol}"]`);
            assert.equal(await row.isVisible(), true, `${expectedRow.symbol}: live EPS row missing`);
            assert.equal(clean(await row.locator('.eps-outlook-values').innerText()), expectedRow.eps_text,
              `${expectedRow.symbol}: raw-source EPS values/periods disagree`);
            const pe = await row.locator('.eps-outlook').evaluate(el => el.previousElementSibling.textContent);
            assert.equal(clean(pe), `${(expectedRow.close / expectedRow.expected.forward_eps).toFixed(2)} ${expectedRow.pe_basis}`,
              `${expectedRow.symbol}: live P/E must use NTM price/EPS`);
            assert.equal(await row.getAttribute('data-eps-growth'), '', `${expectedRow.symbol}: incompatible growth reached live sort`);
            assert.ok(!(await row.innerText()).includes('預估轉盈'), `${expectedRow.symbol}: incompatible turnaround claim`);
            assert.ok(!(await row.innerText()).includes('下一財年'), `${expectedRow.symbol}: NTM relabeled as next fiscal year`);
          }
          const margin = page.locator('#us-margin-context');
          assert.equal(await margin.isVisible(), market === 'us');
          if (market === 'us') {
            assert.equal(clean(await margin.locator('.taiwan-margin-value').innerText()), expected.debt);
            const text = await margin.innerText();
            assert.ok(text.includes('資料月 ' + expected.month + '（月資料）'));
            assert.ok(text.includes('月增 ' + expected.mom));
            await margin.scrollIntoViewIfNeeded();
            await page.screenshot({path:path.resolve(`output/market-leverage-${width}.png`)});
          }
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
        }
      }
      console.log('PASS published report: exact FINRA values, independent completed closes/EPS periods, four widths and three markets');
    }
    assert.deepEqual(errors, [], 'uncaught browser errors');
    console.log(`PASS ${checks} market/viewport/day combinations; ${safetyChecks} EPS/execution safety viewports; no browser errors`);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
