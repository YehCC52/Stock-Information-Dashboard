# Stock Daily Research Dashboard

Personal, offline-first stock research system that generates a daily static HTML report. It supports US equities, Taiwan equities/ETFs, and crypto while keeping each market's workspace and rankings separate.

## Product Mission

The report should answer three questions quickly:

1. What needs attention today?
2. Why does it matter?
3. What is the next planned action?

Prefer decision clarity over feature count. Do not add a new top-level section unless it replaces, consolidates, or materially improves an existing daily decision.

## Project and Stack

- Python 3.11+; install with `python -m pip install -e '.[dev]'`. The `src/` package uses requests, feedparser, pandas, scipy, yfinance, PyYAML, python-dotenv and Jinja2; persistence uses SQLite and tests use pytest.
- Static HTML/CSS/JavaScript is rendered with Jinja2. CI uses Python 3.11, Node 22 and Playwright/Chromium for report acceptance; see `.github/workflows/report-validation.yml`.
- Default output: `reports/YYYY/MM/YYYY-MM-DD.html`, Markdown and brief text; Daily journal entry and JSON are alongside the report, with the canonical Daily HTML/Markdown under `daily/YYYY/MM/` for the standard `reports/` layout. Backtests write under `reports/backtests/`.
- Markets: `us`, `twse`, `tpex`, and `crypto`; UI groups TWSE/TPEX under Taiwan.
- Data policy: free sources by default; no paid API dependency.
- Report cadence: generated snapshots, not intraday real-time data.
- UI language: Traditional Chinese for Taiwan users. Keep standard market terms such as ticker, ETF, EPS, RSI, ATR, P/E, and API when translating them would reduce clarity.

### Major Capabilities

- Morning actions and daily decision summary.
- Market-specific tabs, summaries, rankings, news, valuation, and ticker cards.
- Five-dimension health diagnostic: trend, momentum, volume/price, fundamentals, and risk, with a persisted five-session score trend.
- Strategy screener: overall, breakout, pullback, squeeze, fundamental, daily unusual activity, and risk-first.
- Right-side trading score with persisted five-session trend, execution gates, entry/invalidation/2R planning, and signal validation.
- Auditable technical right-side backtest with repaired OHLCV quality checks, next-session execution, volume and Taiwan locked-limit constraints, market-aware costs, independent portfolios, rolling out-of-sample folds, nearby-parameter sensitivity, profit concentration, universe snapshots, a full trade ledger, and deterministic replay fingerprint.
- Market-aware moving averages, relative strength, RSI, ATR, volume, gap, squeeze, breakout-hold, Wyckoff, VPA, Adam Theory scenario, and operator discipline analysis.
- Earnings, valuation, compact TTM-to-FY1 EPS outlook, Forward EPS, analyst-consensus targets, attributable major-firm targets, estimate revisions, data-quality confidence, trusted news, manual X signals, and macro context.
- Taiwan whole-market pulse, breadth, industry rotation, monthly revenue, dividends, institutional flow, futures positioning, and listed-market margin maintenance estimate from official/free sources.
- Portfolio weighting, P&L, concentration, stop-risk, correlation, liquidity, and mixed-currency safeguards.
- Research state, thesis, plans, post-earnings reviews, trade journal, export/import, and local save API.

## Quick Commands

```powershell
# Install the project and test dependencies; initialize only if the config is missing
python -m pip install -e '.[dev]'
python run_daily.py --init-config

# Full daily report using enabled free providers
python run_daily.py

# Data-rich report without news or macro fetches
python run_daily.py --no-news --no-macro

# Offline report from dated SQLite caches; current-report integrity gates still apply
python run_daily.py --offline

# Generate a historical date
python run_daily.py --date 2026-07-17

# Full test suite
python -m pytest tests/ -q

# Three-year right-side backtest for all markets
python run_backtest.py

# Taiwan-only period and offline cached replay
python run_backtest.py --start 2024-01-01 --market taiwan
python run_backtest.py --market taiwan --offline

# Focused backtest tests
python -m pytest tests/test_backtest.py -q

# Focused report tests
python -m pytest tests/test_report.py -q

# CI report acceptance: Python tests, offline scenarios and browser checks
python scripts/check_report_quality.py

# Validate configuration
python -c "from stock_daily_research.config import load_config; load_config('watchlist.yaml')"

# Local API used by the report's Save button
python -m stock_daily_research.api_server
```

Use `python run_daily.py --help` and `python run_backtest.py --help` for other options. Offline runs need suitable existing cache data and may fail integrity checks. The acceptance script requires Playwright and Chromium; installation and environment setup are in the CI workflow. On Windows, pytest may need an accessible `--basetemp` if the default temp directory denies access.

## Architecture

```text
watchlist.yaml
    -> config.py
    -> runner.py
       -> news.py / valuation.py / macro.py / taiwan_market.py / x_signals.py and other providers
       -> frozen dataclasses in models.py
       -> SQLite persistence in storage.py
       -> analysis and view models in report.py
       -> daily report and Daily journal templates / publication
```

```text
run_backtest.py
    -> backtest_runner.py
       -> backtest_data.py (repaired adjusted OHLCV + quality checks + SQLite cache)
       -> backtest.py (signals, execution constraints, replay, robustness)
       -> backtest_report.py (compact summary + collapsed validation evidence)
       -> backtest_report.html.j2 / backtest_report.md.j2 / audit JSON
```

### Key Files

| File | Responsibility |
| --- | --- |
| `watchlist.yaml` | Market, symbol, aliases, capabilities, plan, and position baseline |
| `src/stock_daily_research/models.py` | Frozen domain models and market defaults |
| `src/stock_daily_research/runner.py` | Provider orchestration, cache/fallback flow, persistence, report assembly |
| `src/stock_daily_research/report.py` | Pure analysis helpers, scoring, summaries, portfolio logic, render context |
| `src/stock_daily_research/storage.py` | SQLite schema, migrations, snapshots, research state, history |
| `src/stock_daily_research/valuation.py` | yfinance normalization and technical metric calculation |
| `src/stock_daily_research/earnings.py`, `period_contract.py` | Earnings schedules and validation of financial estimate periods |
| `src/stock_daily_research/market_sessions.py`, `exchange_calendars.py` | Completed sessions, trading calendars and execution-price integrity |
| `src/stock_daily_research/data_quality.py` | Data-quality checks and confidence |
| `src/stock_daily_research/sma10.py`, `sma10_provider.py` | US 10MA holding-risk reference, dual-source validation, and dated observations |
| `src/stock_daily_research/daily_journal.py`, `publication.py` | Daily journal, evidence fingerprints and publication locking |
| `src/stock_daily_research/backtest_data.py` | Repaired adjusted OHLCV, quality diagnostics, SQLite coverage cache, offline fallback |
| `src/stock_daily_research/backtest.py` | Point-in-time signals, executable fills, portfolio replay, performance and robustness metrics |
| `src/stock_daily_research/backtest_runner.py` | Backtest orchestration, universe snapshots, fingerprints, deterministic replay, persistence |
| `src/stock_daily_research/backtest_report.py` | Separate HTML/Markdown/JSON artifacts with compact robustness evidence |
| `src/stock_daily_research/taiwan_market.py`, `taifex.py`, `us_margin.py` | Taiwan disclosures, futures positioning and FINRA margin data |
| `src/stock_daily_research/kraken.py` | Public crypto daily-price fallback |
| `src/stock_daily_research/templates/daily_report.html.j2`, `price_chart.js.j2` | Static UI, responsive styles, and on-demand charts from embedded data |
| `src/stock_daily_research/api_server.py`, `local_auth.py` | Local research-state API on `127.0.0.1:8765` and token handling |
| `scripts/run_daily_resilient.py`, `scripts/check_report_quality.py` | Scheduled/retry orchestration and report acceptance |
| `tests/` | Unit and integration coverage |

## Development Conventions

- Follow existing Python style: four-space indentation, `snake_case` modules/functions/variables, `PascalCase` classes, `UPPER_SNAKE_CASE` constants and `test_*.py` / `test_*` tests. Add type hints consistent with nearby code and use the existing frozen dataclasses for domain data where appropriate.
- Keep business calculations in Python and render prepared values in Jinja; keep browser code focused on local interaction. Use Traditional Chinese for user-facing text and retain established market terms.
- Keep secrets in local environment/configuration; do not commit `.env`, tokens, credentials, generated reports, databases or logs. Avoid overwriting existing research state or user changes.
- No formatter or linter is configured in `pyproject.toml`; follow the surrounding file rather than introducing an unrelated formatting change.

## State and Persistence

Durable precedence:

```text
YAML defaults -> SQLite overrides -> localStorage session drafts -> export/import -> SQLite
```

- Do not silently overwrite user research state.
- `watchlist.yaml` is the durable baseline for positions and plans.
- SQLite stores research state, valuation/history snapshots, reviews, daily trades/report runs, backtest OHLCV coverage, backtest runs, tested-universe snapshots, and simulated trades.
- localStorage is a session editing layer; preserve intentional empty values.
- Reports are organized by year and month through `report_output_dir()`.
- Daily review publication shares the report lock and requires the fingerprint of the report actually read; changed evidence invalidates the old review. See `docs/daily-journal-review.md`.

## Market and Asset Rules

- Never mix US, Taiwan, and crypto rows in a market-scoped view.
- Cross-market links such as `TSM` and `2330.TW` are references, not shared market membership.
- Use `TickerConfig.market` as the source of truth; use the report's market bucket helper for UI grouping.
- Respect `has_fundamentals` and `has_earnings`. ETFs and crypto must not trigger meaningless fundamental or earnings calls.
- Missing dimensions are unavailable, not zero. Reweight composite scores across available dimensions.
- Do not label daily data as real-time, smart monitoring, Level 2, or intraday alerts.
- Mixed currencies must not be summed without a valid FX conversion.
- Use completed market sessions and verified calendars for price dates. If execution-price integrity fails, suppress actionable prices and position sizing rather than presenting stale or incomplete prices as usable.
- Keep estimates tied to their source and financial period; unknown periods are unavailable. Do not equate NTM with a specific fiscal year or compare revisions from different periods.

## Decision-Engine Rules

The five-dimension diagnostic and strategy screener live in `report.py`.

- Keep rules inspectable and deterministic; every score needs evidence text.
- Keep calculation out of Jinja and JavaScript.
- Clamp scores to 0-100 and test strong, weak, missing-data, ETF/crypto, and regime-reset cases.
- Penalize unstable or negative EPS before rewarding large projected EPS growth.
- Do not let a missing fundamental dimension punish ETFs or crypto.
- A strategy match is a candidate for review, not a buy/sell instruction.
- Keep the three top sections in this order: per-market data health, deduplicated actions, and market-scoped portfolio risk/holdings. Keep pipeline diagnostics in the health details.
- Show each ticker once in its market's action list. Use `dashboard_markets` to pick up to five priority tickers across holdings and watch signals, then put other action rows in one disclosure. Keep ongoing estimate breaches and structural price levels in the holding evidence.
- Taiwan company fundamentals use the dated TWSE/TPEx monthly revenue changes. BTC and ETH each show their own settled funding, US spot ETF flows and global market share with observation time and source.
- Quarantine daily moves of 40% or more in either direction. Project documented splits from a dated holding basis while conserving total cost. Structural stop estimates are for stress tests. Apply the configured correlation cap to same-market groups above 0.85 with at least 20 aligned daily returns.
- Distinguish locally configured stops, estimates for unset stops, and unverified prices. Display risk by native currency, and show a converted total only when data and FX allow it. Include concentration and earnings in holding-review priority. For a verified unrealized loss of at least 20%, show the prior 20-session low and resistance as structural references. Use the existing stop and gap model for account risk and sizing.
- The local research API reads authenticated snapshots and accepts versioned field patches. Exercise a stale revision, existing review metadata and an independent remote read when changing synchronization.
- Use US 10MA and its 2% proximity flag only for holding-risk review. Keep them out of right-side entry scores, ranking, and execution gates. Reuse the existing breakout and pullback checks in the priority summary.
- Confirm the completed session, instrument, price basis, and both sources' below-MA streak before emitting a 10MA reduction reference. Keep the 60-close coverage check independent of the signal lookback.
- A dual-source 10MA gap above 0.5% of the higher mean requires a price-basis review. Suspend the reduction reference until the sources agree within the existing close and streak checks.
- Persist a signal before evaluating future performance. Never use future data when generating a historical signal.
- Historical backtest signals may use only rows through the signal close; fills occur no earlier than the next session open.
- If stop and target are both inside one daily bar, resolve the stop first.
- Include commission, slippage, Taiwan sell tax, cash, position caps, and concurrent-position limits.
- Keep US, Taiwan, and crypto as independent portfolios; never aggregate mixed-currency P&L.
- Cap entries by configured daily-volume participation and never invent fills on zero-volume bars.
- For Taiwan instruments, defer fills when an OHLC bar is locked at its daily limit.
- Use adjusted `0050.TW` for Taiwan performance comparison and `^TWII` only for relative strength.
- Report rolling out-of-sample, nearby-parameter sensitivity, data quality, and profit concentration without presenting them as proof of future returns.
- Do not backfill current Forward EPS, targets, news, or institutional data into historical signals without a point-in-time source.
- Keep new strategy thresholds market-aware and verify per-market ranking limits.

## UI and UX Rules

- The first visible workflow is the actual dashboard, not a landing page.
- Keep the hierarchy: daily decisions -> portfolio risk -> candidates -> ticker detail.
- Put advanced evidence in collapsed details instead of adding more badges or sections.
- Reuse CSS variables and existing spacing. No CDN, external font, or external runtime dependency.
- Preserve offline HTML, dark/light themes, print behavior, and localStorage interactions.
- Test at desktop and at 760px/480px. Text, scores, buttons, and market stats must not overlap or create horizontal page overflow.
- Use the existing market switch event (`stock-daily:market`) for market-scoped UI.
- Keep the eight primary report links under the market workspace. Verify that sticky links leave headings visible after a jump. Check keyboard market switching, selected states, and tab-to-panel references.
- In the overall screener, the displayed score and its color both describe five-dimension health. Substrategies show a neutral strategy score and a separately labeled health score with its own tone. Explain that a larger risk-first score means a higher review priority.
- Count strategy matches before applying market ranking limits. Put the five-dimension reasons in a keyboard- and touch-operable disclosure.
- Render chart labels and prices in Python. Keep the dated values in the report's embedded JSON and insert charts and daily rows when expanded.
- A new feature must pass at least three of these checks:
  - changes a daily decision;
  - uses reliable available data;
  - can be understood in about 10 seconds;
  - replaces manual work or an existing section.

## Provider Rules

- Free providers are the default. Ask before adding a paid or usage-billed dependency.
- Cache before network, set timeouts, retry transient failures, and do not retry expected 4xx capability gaps.
- Isolate failures into warnings so one ticker/provider cannot abort the report.
- Preserve `source`, `as_of_date`, and retrieval timestamps.
- Show valuation cache use alongside completed-close health for the same market. Count tickers with displayed cached valuation fields or a usable cached valuation snapshot.
- When a US close is missing or delayed, check Nasdaq history and Yahoo Chart independently of fundamentals probes. Prefer the newest completed session at the report cutoff and preserve source, dates, and periods for carried company fields.
- Prefer official Taiwan disclosures for Taiwan-specific fields.
- yfinance is an unofficial personal-use source; always retain last-known-good fallback behavior.

## Testing Expectations

Scale tests with the change:

| Change | Minimum verification |
| --- | --- |
| Watchlist/config | `tests/test_config.py` plus config load |
| News | `tests/test_news.py` |
| Valuation/earnings | `tests/test_valuation.py` and fallback/storage tests |
| Taiwan data | `tests/test_taiwan_market.py` |
| Backtest | `tests/test_backtest.py`, deterministic replay, real cached run, market isolation, and rendered artifact checks |
| Scoring/strategy/UI | focused `tests/test_report.py`, rendered report, browser market/mobile checks |
| Storage/schema/state | `tests/test_storage.py`, `tests/test_api_server.py`, migration coverage |
| Runner/provider | provider unit tests plus `tests/test_runner.py` |
| Trading workflow | `tests/test_trading_workflow.py` |
| US 10MA | `tests/test_sma10.py` and browser coverage for entry/risk separation, market tabs, and expiry |
| Earnings/periods or execution integrity | relevant `test_earnings*`, `test_period*`, `test_execution_data_integrity.py` and acceptance cases |
| Daily journal/publication | `tests/test_daily_journal.py`, including decision-only summaries, dated fills, and the publication fingerprint |

Before declaring a user-facing report change complete:

1. Run focused tests.
2. Run `python -m pytest tests/ -q`.
3. Generate a real report with the required data enabled.
4. Verify US/Taiwan/crypto isolation.
5. Check desktop, mobile, empty states, expand/collapse, and browser console.

For the reproducible CI acceptance workflow and its dependencies, see `docs/report-validation.md` and `.github/workflows/report-validation.yml`. Use independent expected values for new data integrity cases.

## Project Skills

Use the narrowest applicable skill:

| Skill | Use for |
| --- | --- |
| `stock-dashboard-design` | Report layout, information hierarchy, responsive behavior, localization, template interactions |
| `stock-strategy-validation` | Five-dimension scores, screener rules, right-side logic, signal persistence, backtest integrity |
| `stock-watchlist` | Add/remove/configure US, Taiwan, ETF, or crypto symbols |
| `stock-pipeline-provider` | Add or change a data provider and its orchestration/storage boundary |
| `stock-news-curator` | Trusted news collection, relevance, deduplication, classification, ranking |
| `stock-valuation-calendar` | Valuation, technical snapshots, earnings capability, cache/fallback behavior |
| `stock-x-signal-curator` | Manual or official-API X signals without unsafe scraping |
| `stock-report-acceptance` | Cross-day replay, independent expected values, and browser report acceptance |
| `stock-daily-review` | Read verified reports and publish concise Daily reviews tied to the original fingerprint |
| `stock-research-state` | Research-state, trade-journal, JSON and local Save API persistence integrity |

## Known Boundaries

- Backtests persist the exact current-watchlist universe for auditability, but still retain selection and survivorship bias because historical constituents and delisted symbols are not reconstructed.
- Historical strategy replay is technical-only until reliable free point-in-time fundamentals, estimates, and event histories are available.
- Strategy categories are current-day rankings; they do not yet have separate persisted performance histories.
- The report is static and generated on demand. It is not a broker terminal.
- No Level 2, options flow, broker order routing, or guaranteed real-time alerts without an appropriate licensed source.
- Avoid building a generic AI chat surface until a concrete daily workflow justifies it.
- Favor background validation and compact confidence indicators over additional visible sections.
