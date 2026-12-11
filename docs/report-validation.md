# 報表驗收與防回歸

這份驗收用來攔住已知錯誤與相鄰情境，不代表所有外部資料永遠正確。每次改資料管線、日期、快取或報表顯示，使用同一個入口：

```sh
python scripts/check_report_quality.py
```

流程依序為完整 pytest、建立隔離資料庫的跨日報表、Chrome／Chromium 精確比對。任一步失敗整體退出非零；缺少瀏覽器也不會被算成成功。可用 `--node /absolute/path/to/node` 指定 Node；`STOCK_BROWSER_EXECUTABLE` 指定瀏覽器，`NODE_PATH` 指定 Playwright 套件。

2026-10-30 實跑結果：一鍵驗收退出碼 0，542 項 Python 測試、45 組瀏覽器情境及四種瀏覽器刻意錯誤攔截均通過；10/30 正式報表也已啟用來源實際重產。Runner 未受控 HTTP 檢查在可連外環境下亦通過。

## 測試範圍

| 層級 | 實際驗證 | 預期值來源 |
| --- | --- | --- |
| 來源解析 → 快取 → 隔日備援 | 正常回應、沒有下次日期、逾時、格式錯誤、錯股票代碼 | 獨立撰寫的輸入與明確日期斷言 |
| 時效邊界 | 預估 13／14／15 日；排程 44／45／46 日 | 既定資料時效契約 |
| 時間／歷史 | 台北午夜前後、同日公告取得前後、年末、閏日、美國夏令時間前後 | 固定日期及原始取得時間 |
| 預估與實際期間 | 四季排序、缺季／重複衝突、NTM 與下一財年、同季實際／共識、跨期營收修正、舊快取不得恢復未知期間 | 原始季度的字面值與獨立加總，不使用 production formatter 生成答案 |
| 操作資料限制 | 過期／未完成／未確認日期、非有限值及技術日期衝突，不得產生操作價位、部位數量或新增資金判斷 | 有效與無效價格候選的固定交易日、手動指定結果 |
| 資料庫 | 同事件多次擷取仍保留早期已知資料；歷史查詢無後見資訊；新增觀察表的遷移可重跑 | 手動設定的觀察順序與時間 |
| 完整離線產報流程 | 6 個時間情境 × 正向／反向寫入順序，使用真實 SQLite、runner、HTML、Markdown、Daily 產物；禁止任何網路呼叫 | `tests/fixtures/earnings_acceptance.json` 的固定預期值 |
| 瀏覽器 | 6 情境 × 3 市場 × 3 寬度＝54 組；另有 3 種寬度的 EPS／操作限制情境。逐檔日期、狀態、價格、倒數、EPS 與 P/E 期間、排序、頁面寬度、實際收合／主題切換／列印 | 同一份獨立預期值清單，不從顯示函式算答案 |
| 驗收本身的有效性 | Python 故意改錯 6 類輸出；瀏覽器故意改錯日期、價格、市場、倒數、預估期間與被禁止的部位資訊 | 確認驗收確實拒絕錯誤 |

Runner 測試會在結束時確認沒有未受控的 HTTP 請求；即使程式捕捉了連線例外也算測試失敗。未指定回應的備援來源預設明確不可用。這可避免「沙箱斷網時通過、可連外卻因真實行情而失敗」的測試假象。快取案例也斷言當次來源函式確實被呼叫，避免測錯路徑。

跨日情境為改期前、同日新資訊取得前、取得後、隔日來源不可用、事件過後，以及台北凌晨美股尚未收盤。重播包含美股、上市、上櫃、ETF 與加密資產。固定事件日期沿用 10/29 盤查證據，來源網址保存在 fixture；取得時間為控制情境的測試輸入，上櫃測試事件及所有價格均為模擬值，不能當作行情證明。

## 本次測試先失敗後修正的缺口

1. 同來源同日期重新擷取時，舊程式覆蓋了先前取得時間，使歷史報表原本已知的事件消失。新增 append-only `earnings_observations` 保留觀察版本；相同觀察重播不重複，既有 `earnings_dates` 保留相容性。
2. 日期截點原為 UTC 日終，可能納入台北下一日才取得的資料。改依報表時區計算日終，當日報表再受實際產生時間約束。
3. 管線與解析器沒有拒絕另一檔股票的日曆回應。現在同時在來源與組裝處核對代碼，不會存成錯標的的事件。

觀察表遷移只能保存目前仍存在的紀錄；過去已被舊版覆蓋的取得時間不能憑空重建。

## 自動化與產物

- pytest 會自動收集 `test_earnings_lifecycle.py`、`test_report_acceptance.py`，不用另記特殊測試檔名。
- `.github/workflows/report-validation.yml` 在推送／PR 執行相同驗收。加入設定檔不代表已推送或遠端 CI 已執行。
- `output/report-acceptance/manifest.json` 與子目錄是隔離測試報表，不會寫入個人觀察清單、研究狀態或正式行情資料庫。
- 單獨重建：`python scripts/build_report_acceptance.py`。
- 單獨跑瀏覽器：`node scripts/verify_report_browser.cjs --manifest output/report-acceptance/manifest.json --prove-oracle`。
- 核對特定正式報表時，可另加 `--live-margin-report`、`--live-provider-baseline` 與 `--live-period-baseline`；baseline 必須另外讀取原始來源並手動定義對應期間，不能把資料庫或畫面輸出直接當答案。11/7 原始行情比對涵蓋 MSTR、0050、00685L、2330、BTC、ETH；EPS 比對涵蓋 MSTR 四季實際與未來四季共識。
- 舊的 `output/earnings-calendar-qa.cjs` 是 10/29 當日畫面 smoke test，未逐檔驗證確切日期；不再作為完整驗收依據。

## 每日發布與補跑

每份新版報表在寫入前會核對估值表與個股卡片的市場、收盤價、日漲跌、RSI、EPS 期間、P/E、財報日期及排序欄位。價格未核實的個股也會檢查畫面是否藏有操作價位或部位數量。核對結果隨 Daily JSON 的指紋保存，舊版歷史檔仍可查閱。

macOS 的每日工作在登入、整點與半點檢查當日報表。日曆排程在睡眠中漏過的觸發點會於喚醒後合併補跑。每次檢查都比對觀察清單、目前應有的完整交易日及逐檔缺值，並記錄 `logs/daily-run-status.json` 的 `checked_at`。跨收盤、缺值、驗證失敗或觀察清單變更會觸發重建。即使行情時段相同，每四小時也會嘗試更新資料與新聞。當日報表處理完成後，才回頭補最近七天的歷史缺檔。

原始日期仍有效的快取可保留於備援版。新日線未取得時，受影響標的暫停操作提示；線上與快取皆無法通過時發布暫不可用通知，下一次排程再嘗試。新版 HTML 即使一直開著，跨過所選市場下一次收盤或報表日午夜也會暫停該市場的操作提示，價格與新聞仍可查閱。

排程自十月起查核下一年度的證交所、櫃買中心及 NYSE 日曆。來源回傳的標題、年份、日期與交易邊界須符合查詢年度。成功後保存至本機快取，遇到尚未公布或端點異常時後續再查。沒有已驗證日曆的年度會將對應市場標記為日期待核對。 [Apple 排程說明](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html) · [證交所](https://www.twse.com.tw/zh/trading/holiday.html) · [櫃買中心](https://www.tpex.org.tw/zh-tw/announce/market/holiday.html) · [NYSE](https://www.nyse.com/trade/hours-calendars)

## 驗收界線

此流程驗證日期規則、跨層資料一致性與已知故障回歸；不會將「程式通過」當成每檔即時行情都經公司／交易所逐筆確認。新增來源或規則須增加新的獨立預期案例，不能直接把產生結果複製成答案。每日產物的結構／時效檢查與這套程式修改驗收是不同用途。

期間、快取與操作限制的原因與行為見 [11/7 完整性修正](report-integrity-fixes.md)。


## 每日工作流程驗收

`tests/test_market_factors.py` 驗證台灣上市、上櫃的單月營收期間、BTC 與 ETH 資金費率、ETF 淨流入暫定值及市佔率。`tests/test_trading_workflow.py` 核對結構停損、跳空壓力、相關性上限及 SNDK 拆股總成本。`tests/test_resilient_daily.py` 覆蓋 05:30、07:00、08:00 與休市情境。

瀏覽器驗收實際編輯單一欄位，確認 SQLite 同步只送出該欄，再以另一個視窗的值驗證讀回。`tests/test_api_server.py` 透過 HTTP 處理器和隔離 SQLite 驗證版本衝突、拒絕未授權讀取及保留舊資料。
