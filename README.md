# Stock Daily Research

Personal daily stock research dashboard for tracking a fixed watchlist, trusted news, valuation data, earnings dates, macro events, notes, checklist status, RSI, and a free market sentiment proxy.

This project is built for personal research workflow only. It is not investment advice.

## Features

- Watchlist-driven reports from `watchlist.yaml`
- Trusted news collection from Google News RSS, filtered by allowed domains
- Manual trusted X/Twitter signal input from `data/x_posts.yaml`
- Yahoo Finance style valuation snapshots via `yfinance`
- EPS and revenue estimate layer: TTM EPS, next FY EPS, EPS growth, FY1 EPS revision, FY1 revenue revision, and next-quarter revenue revision when available
- Last-known-good valuation fallback from SQLite
- Earnings date tracking
- Macro calendar reliability: official BLS selected releases, BLS/FOMC fallback schedules, cached macro events, and optional manual events
- Auditable right-side backtest with next-session execution, market costs, separate US/Taiwan/crypto portfolios, out-of-sample metrics, and deterministic replay verification
- Interactive HTML dashboard with search, filters, pins, notes, tags, checklist status, compare mode, exports, and work modes
- Market-scoped daily actions, portfolio risk, a strategy screener, and supporting price, earnings, news, and research evidence
- RSI 14 technical indicator and rule-based alerts
- Free Fear & Greed style market sentiment proxy using SPY, QQQ, VIX, and HYG/LQD
- Optional Telegram daily summary
- Optional Windows Task Scheduler helper

## Setup

```powershell
python -m pip install -e .[dev]
python run_daily.py --init-config
```

To use Telegram notifications, create a local `.env` file:

```powershell
Copy-Item .env.example .env
```

Then edit `.env`:

```dotenv
TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_CHAT_ID=your_chat_id_here
```

`.env` is ignored by git. Do not commit real tokens, API keys, or private credentials.

## Configuration

Main configuration lives in `watchlist.yaml`.

Important settings:

- `settings.report_timezone`: report timezone, default `Asia/Taipei`
- `settings.news.lookback_days`: news lookback window
- `settings.news.max_articles_per_ticker`: max trusted news items per ticker
- `settings.x_signals.manual_file`: manual X signal input file
- `settings.macro.enabled`: enable official macro calendar collection
- `settings.macro.days_back`: include recent macro events from the past N days
- `settings.macro.days_ahead`: include upcoming macro events for the next N days
- `settings.macro.manual_events`: optional manually maintained CPI, auction, Fed speech, or other critical fallback events
- `tickers[].position`: optional lightweight book context (`status`, `shares`, `avg_cost`, `portfolio_weight`, `position_size`)
- `tickers[].trusted_news_domains`: domains allowed for news collection
- `tickers[].trusted_x_accounts`: trusted accounts for manual X signals

Macro example:

```yaml
macro:
  enabled: true
  days_back: 1
  days_ahead: 14
  manual_events:
    - name: CPI Release
      category: inflation
      event_datetime: "2026-05-12T20:30:00+08:00"
      source: manual
      notes: Manually maintained fallback event
```

Position example:

```yaml
position:
  status: holding
  shares: 10
  avg_cost: 120.00
  portfolio_weight: 6.5
```

## Run

Generate today's report:

```powershell
python run_daily.py
```

Skip news or valuation fetching:

```powershell
python run_daily.py --no-news --no-valuation
```

Skip macro events:

```powershell
python run_daily.py --no-macro
```

Send Telegram summary:

```powershell
python run_daily.py --notify-telegram
```

Outputs:

- Markdown report: `reports/YYYY/MM/YYYY-MM-DD.md`
- HTML dashboard: `reports/YYYY/MM/YYYY-MM-DD.html`
- Daily 入口：`reports/YYYY/MM/YYYY-MM-DD-daily.html` 轉向主檔；同名 `.md` 提供主檔連結，可驗證的 `.json` 保留在此。
- Daily 唯一閱讀主檔：`daily/YYYY/MM/YYYY-MM-DD-daily.html` 與 `.md`。
- SQLite database: `data/stock_daily.sqlite3`

### 每日報表怎麼看

1. 選擇市場，先看「資料健康」的有效收盤數與交易日，以及估值快取使用情形。美股缺少最新完整收盤時，會分別嘗試 Nasdaq 歷史日線與 Yahoo Chart，沿用公司欄位各自的來源及日期。行情未確認時暫停操作價位與部位估算。管線紀錄可展開查閱。
2. 「今日行動清單」分為「持倉風控」與「觀察股訊號」，每個市場同一檔一列，預設最多顯示五檔優先事項。其他待檢視事項可一次展開。財報、10MA 減碼及右側加碼檢查各有理由。個別估算停損留在持股明細。
3. 「組合曝險與持股總覽」按原幣別顯示持有風險、規劃保留額、跳空壓力，以及本機已登記停損、估算參考位及缺少計算資料的數量。換算合計需要有效匯率與可計算的部位。風險預算和集中曝險可展開查閱。

市場選擇下方有八個黏性導覽入口。策略雷達的選單顯示當前市場的符合檔數，各排行最多列出該市場前八檔。綜合排行顯示五維健診分，子策略以中性色顯示策略分，健診分旁帶有各自的顏色。風險優先的分數愈高愈需檢視。展開「五維依據」可查閱各維度的分數與理由。

個股的「價量結構」提供交易日、幣別、收盤、均線與成交量。展開圖表或逐日明細時才從報表內的資料繪圖與填表，可離線使用。

未設停損的部位先用進場均價減兩倍 ATR 估算，再依序取低於參考價的 20MA 或 60MA。估算只用於風控。跳空壓力在停損風險上加一個 ATR 或部位市值 3% 的較大值。缺少必要資料時，剩餘風險額度顯示待確認。至少 20 組同市場對齊日報酬的相關係數高於 0.85 時，系統合併相連的部位，扣除已持有與規劃訂單占用的額度。`settings.portfolio.max_correlated_weight` 預設為同市場已投資市值的 25%。

持股明細分開顯示正式停損設定、估算價位和收盤待核對。未實現虧損達 20% 的部位顯示結構修復進度、前 20 個完整交易日低點及上方壓力參考。已跌破該低點會明示。這些價位供持倉觀察，帳戶風險估算依原本的停損與壓力模型計算。集中曝險與財報窗口用於持倉處理順序。

單日價格變動達 ±40% 時會標記拆併股或代號沿用，並隔離價格斷點。已公告的拆併股依持倉計價日換算股數與每股成本。舊持倉若無法確定計價日，可在個股「管理」中補填。

台股公司使用證交所及櫃買中心公告的單月營收 YoY、MoM，卡片標明資料月份。BTC、ETH 各自列出 OKX 已結算資金費率、Farside 美國現貨 ETF 淨流入（百萬美元）及 CoinGecko 全球市值占比。資金流尚有基金待公布或使用上次有效觀察時，卡片標明狀態。

### 美股 10MA 減碼參考

`settings.sma10` 設定 15 檔美股監控名單，包含 AAOI（Applied Optoelectronics）與 LITE。優先追蹤 GOOGL、CRWD、PLTR、TSLA、SPCX，報表依原有右側評分排序，並顯示突破、回檔及執行條件。10MA 僅供持倉風險與減碼觀察。收盤首次跌破時提示觀察，連續兩日跌破時提示評估減碼，第三日後持續觀察。2% 提示只表示價格接近均線。

系統保留 Yahoo 與 Nasdaq 各自的來源觀察、價格日期及修正紀錄。兩個來源的收盤價須落在設定的容許差內，且對連續跌破的判定一致。交易日、證券身分、OHLCV 和拆股狀態也須通過檢查，才顯示 10MA 減碼參考。Yahoo `Close` 採拆股調整口徑。遇拆股時，只使用拆股後的完整日線。只取得單一有效來源時，保留具來源與交易日的收盤價，並暫停 10MA 減碼參考。過期、衝突或資料不足時顯示原因。線上重試會重新抓取上一輪有衝突的標的。SPCX 的 SpaceX 資料依 2026-06-12 的上市日區分。

雙來源 10MA 差距超過 0.5% 時，報表列出兩個均線及其價格口徑並暫停減碼參考。兩條均線的差距以較高者為分母，逐日收盤價仍須各自通過既有容許差。

隨日報輸出 `reports/YYYY/MM/YYYY-MM-DD-sma10.json` 與 `-sma10.csv`，產物檢查會驗證兩個檔案屬於同一版報表。同日改發暫不可用通知或停用監控時，原有匯出會同步改為空白訊號清單。資料日是最新已完成美股交易日，每輪跌破只記一次事件。歷史重播依報表時區截點讀取行情、事件和執行紀錄。`history_sessions` 控制訊號往前計算的交易日數，雙來源覆蓋另以 60 筆收盤為驗收基準。JSON 與畫面顯示最近五個交易日的完整驗證次數。可用以下指令查詢紀錄或備份資料庫。

```sh
python -m stock_daily_research.sma10_cli inspect
python -m stock_daily_research.sma10_cli backup --output data/backups/stock_daily-backup.sqlite3
```

備份檔不會覆蓋既有檔案。還原時先停止排程及本機 Save API，保留目前資料庫，再將備份複製到資料庫路徑並重新啟動。`data/backups/` 不納入版本控制。Alpha Vantage 預設關閉。若自備免費 Key，可在 `.env` 設定 `ALPHA_VANTAGE_API_KEY`，並將 `settings.sma10.alpha_vantage_enabled` 設為 `true`。啟用後，離線可使用報表截點前已保存的 Alpha Vantage 行情與拆股證據。本機以 UTC 自然日限制最多 20 次請求。

macOS 排程沿用現有每半小時檢查；報表保存在本機，不新增推播。Mac 關機或睡眠時無法保證 08:00 完成，喚醒後會補跑。Yahoo 為非官方資料來源，服務與授權可能變動；離線時只使用保留原始日期的快取。

每次產生 report 也會產生一分鐘 Daily 日記，可從報表上方「Daily 重點日記」開啟。正文包含一句結論、最多三個重點與一個下一步，閱讀解讀目標 150～220 字元、上限 300 字元。復盤明細依市場列出集中曝險、持倉近期財報、新訊號與已記錄成交。HTML 預設收合，Markdown 可直接讀取相同欄位。

使用標準 `reports/YYYY/MM/` 產報時，HTML／Markdown 日記主檔放在 `daily/YYYY/MM/`；報表內原有入口自動轉向這一份，保留通往完整 report 與個股卡片的相對連結。頁尾標示版本與解讀時間，開啟的新版分頁會每分鐘及回到前景時更新。產報與解讀共用發布鎖；僅更新擷取時間會保留解讀，實際證據變動才顯示解讀待更新。

日記的規則整理可離線產生。Codex 可補上「今日解讀」，並將解讀綁定讀過的報表指紋。證據變動時，日記顯示本版簡短重點並提示解讀待更新。手動發布解讀時，先讀同日 Daily Markdown 與已驗證的 `-daily.json`，記下 `fingerprint`，再執行下列指令。

```sh
.venv/bin/python scripts/update_daily_review.py --date 2026-10-28 --review-file /tmp/daily-review.txt --fingerprint <讀取時的指紋>
```

Codex 的每日閱讀排程需要電腦開機、應用程式持續執行，並可存取此專案。原有報表排程仍透過 macOS LaunchAgent 執行；補跑與資料不足通知也會同步產生日記。

## Right-Side Backtest

### 第一次使用

在專案目錄開啟 PowerShell，直接執行以下指令。第一次會下載三個市場最近三年的日線行情並寫入 SQLite 快取，請勿加上 `--offline`：

```powershell
python run_backtest.py
```

完成後，終端會顯示 `HTML 報表` 的完整路徑。直接雙擊該 `.html` 檔案即可查看；報表通常位於 `reports/backtests/YYYY/MM/`。

若顯示缺少 `scipy`，先安裝專案依賴後再重跑：

```powershell
python -m pip install -e .
python run_backtest.py
```

### 指定市場或標的

可指定期間、市場或觀察清單中的部分標的：

```powershell
python run_backtest.py --start 2024-01-01 --end 2026-08-08 --market taiwan
python run_backtest.py --market us --symbols NVDA MSFT AMZN
```

### 之後使用離線快取

至少成功執行過一次一般回測後，才可使用 `--offline`。此模式不連網，只重用 SQLite 內已有的 OHLCV：

```powershell
python run_backtest.py --offline
```

Backtest outputs are kept separate from the daily dashboard:

- HTML: `reports/backtests/YYYY/MM/right-side_<start>_<end>_<id>.html`
- Markdown: `reports/backtests/YYYY/MM/right-side_<start>_<end>_<id>.md`
- Full audit JSON: `reports/backtests/YYYY/MM/right-side_<start>_<end>_<id>.json`
- SQLite tables: `backtest_price_bars`, `backtest_price_coverage`, `backtest_runs`, `backtest_universe_members`, and `backtest_trades`

The default execution contract is deliberately conservative:

- A signal uses only data available at that session's close.
- Entry occurs at the next session's open, including configured slippage.
- Position size is limited by account risk, position weight, cash, maximum concurrent holdings, and a default 5% share of daily volume.
- Taiwan locked-limit bars do not assume an executable fill; locked limit-down exits are deferred to the next tradable bar.
- Stops, 2R targets, a maximum holding period, commissions, and sell taxes are included.
- If stop and target are both touched inside one daily candle, the stop is assumed to occur first.
- US, Taiwan, and crypto each use independent capital and currency; their P&L is never summed.
- The final 30% of sessions is reported separately as out-of-sample, with five rolling validation folds over the latter half of the history.
- Nine nearby target-R and holding-period combinations expose parameter sensitivity without re-optimizing signal history.
- Profit concentration reports whether a few trades or symbols dominate gross profit.
- Repaired adjusted OHLCV receives per-symbol coverage, staleness, zero-volume, and extreme-return diagnostics.
- Taiwan performance uses adjusted `0050.TW` as an investable benchmark; `^TWII` remains the relative-strength reference.
- A second replay must produce the same result fingerprint unless `--no-replay-check` is explicitly used.

Historical news, analyst targets, Forward EPS, and institutional-flow fields are not reconstructed because free point-in-time histories are unavailable. The backtest therefore replays the inspectable technical right-side rules only, avoiding current-data leakage into old signals. It also uses the current watchlist, so results retain survivorship and selection bias; the exact universe is persisted with every run for auditability.

Use `python run_backtest.py --help` for capital, commission, slippage, risk, holding period, volume participation, walk-forward folds, sensitivity, and sample-split controls.

## Interactive Dashboard & Data Management

### Editing Research State in the Report

The HTML dashboard (`reports/YYYY-MM-DD.html`) is fully interactive. You can:

1. **Edit ticker information** via the "Manage" panel on each card:
   - Research thesis (state, trigger, text)
   - Notes and revisit date
   - Investment plan (bull/bear case, entry, add zone, reduce zone, stop loss)
   - Position details (status, shares, avg cost, weight, stop loss)
   - Post-earnings review

2. **Use filters and search**:
   - Quick search by ticker or company name
   - Filter by focus, state, earnings timing, RSI, topic, sector, cluster, or risk
   - Compare multiple tickers side-by-side

3. **Pin and tag** tickers for personalized workflow

4. **Export research state** as JSON for backup or multi-device sync

### 在報表內讀寫 SQLite

台北時間 05:30、07:00 會檢查美股新收盤，08:00 再做早報更新。睡眠錯過時在喚醒後補跑。

Mac 上執行一次 `scripts/register_daily_task_macos.sh`，即可註冊產報排程及登入後常駐的同步服務。已安裝排程的 Mac 可單獨執行 `scripts/register_research_api_macos.sh`。其他系統可在專案環境執行 `python -m stock_daily_research.api_server`。

開啟當日 HTML，在頁首按「讀取最新狀態」，即可載入資料庫裡的研究筆記、持倉與交易紀錄。編輯後按「儲存到資料庫」。只送出這次修改的欄位。另一個視窗改過同一欄時，畫面會請你選擇版本。服務暫時離線時，草稿保存在瀏覽器，重新連線即可再存。JSON 仍可作為備份。

服務限 `127.0.0.1:8765`，讀寫均驗證本機憑證。報表內的收盤價、組合壓力與市場排名是產報當下的快照。持倉編輯器會立即更新個股的本機試算，組合分析於下次產報重算。

### Alternative: Export & Import via CLI

If you prefer not to run the API server, use the manual export/import workflow:

```powershell
# 1. Edit in the report and click "Export research state"
# 2. Import the JSON file back:
python -m stock_daily_research.cli --import-research-state research-state-2026-06-17.json
```

## Windows Daily Schedule

Register an 08:00 daily scheduled task:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_daily_task.ps1
```

Register with Telegram notification:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_daily_task.ps1 -NotifyTelegram
```

Use a custom time:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_daily_task.ps1 -Time 07:30
```

## Data Sources

- Google News RSS: free RSS search, constrained by trusted domains and relevance checks
- `yfinance`: unofficial Yahoo Finance data for valuation, adjusted daily OHLCV, RSI, moving averages, earnings dates, and backtest history with SQLite fallback
- Federal Reserve: official FOMC calendar and statements
- BLS: official selected-release calendar for NFP, CPI, and PPI, with BLS-specific and built-in fallback schedules
- X/Twitter: manual input only; this MVP does not call paid or usage-billed X APIs

市場槓桿風險依市場分開呈現：台股是 TWSE 上市市場融資維持率估算（不含上櫃），美股是 FINRA 會員券商客戶證券融資帳戶的月度餘額、月增減與近三月變化。美股統計通常於次月第三週公布，不會被標為每日全市場維持率。資料有 SQLite 快取與保留原月份的備援；可用 `--no-us-margin` 停用 FINRA 資料。詳見 [市場槓桿資料說明](docs/market-leverage.md)。

## Telegram Summary

Telegram summary can include:

- Macro events
- US overnight news
- Earnings within 7 days
- Top trusted news
- Valuation, RSI, and data-quality flags
- Link to the generated report

Troubleshooting:

- Confirm `.env` exists
- Confirm `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set
- Confirm the bot can message the target chat
- Run with `--notify-telegram` or enable Telegram in `watchlist.yaml`

## Tests

```powershell
python -m pytest
```

修改資料管線或報表後，執行完整驗收（含跨日資料重播與瀏覽器精確比對）：

```sh
python scripts/check_report_quality.py
```

需 Node.js、Playwright 與可用的 Chrome／Chromium。瀏覽器缺少或啟動失敗會讓驗收失敗，不會跳過後宣稱通過。完整範圍與限制見 [報表驗收說明](docs/report-validation.md)。

## Security Notes

- Keep `.env`, local SQLite databases, and generated reports out of git
- Treat `watchlist.yaml` as publishable configuration before pushing
- Do not store API secrets in README, tests, watchlist files, or report templates
