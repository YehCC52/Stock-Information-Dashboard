# 2026-10-29 財報日期盤查

本次驗證範圍：觀察清單全部標的的財報能力、日期快取與來源衝突規則；美股日期／台北提醒；HTML、Markdown、Daily 日記；離線備援及排程發布行為。

## 根因與處理

1. **舊預估復活**：原 SQL 先篩選 `earnings_date >= 報表日` 再依最近事件日排序，排除了已更新的過去行程，反而選回舊預估。實際資料中 META 最新行程是 10/21、MSFT／GOOGL 是 10/28，但 8/24 yfinance 的 10/29 預估仍在資料庫。修正為先解決同一財報週期的來源與版本，再判斷是否仍屬未來事件。
2. **改期沒有優先**：AAPL 新排程 11/02 曾輸給較早的 10/29 演算法預估。已排程／公司 IR 的證據優先，過期觀察仍保留作為撤銷舊預估的依據。
3. **日期區間被截成一天**：Yahoo 的兩個日期端點原先直接取第一個。dict 與 DataFrame 現在都要求唯一日期，區間保留未確認；Nasdaq 標題與內文日期矛盾時拒絕採用。
4. **負天數被顯示為今日**：卡片 JavaScript 原先用 `days <= 0` 顯示今日。已移除該重算邏輯，表格、卡片與近期財報使用相同的 Python 顯示規則。
5. **美東／台北混用**：美股盤後日期保留美東原始日，同時顯示次日台北清晨；晨間提醒、事件風險、日記與持久化倒數統一此規則。未取得精確時間時不虛構時分。
6. **快取無期限重用**：預估來源超過 14 日、已排程來源超過 45 日會停止作為下一次日期；來源擷取時間維持原值。
7. **同日有效報表可能被覆蓋**：完整更新與快取更新失敗時，先保留已驗證的當日報表；不可用通知也加入後續重試識別。
8. **手機顯示**：修正頁面根元素橫向溢位；財報欄保留可讀寬度，表格本身仍可橫向捲動。

## 本次核對的官方資料

- META：10/21 已公布。https://investor.atmeta.com/investor-news/press-release-details/2026/Meta-Reports-Third-Quarter-2026-Results/default.aspx
- MSFT：10/28 已公布。https://news.microsoft.com/source/2026/10/28/microsoft-announces-first-quarter-results-2/
- MSTR：10/29 美東 17:00 財報會議。https://www.strategy.com/investor-relations/events-presentations
- SNDK：10/29 美西 13:30 財報會議。https://www.sandisk.com/company/newsroom/press-releases/2026/2026-09-29-sandisk-to-report-first-quarter-fiscal-year-2027-results-on-october-29-2026
- AMZN：10/29 美西 14:00／美東 17:00 財報會議。https://www.aboutamazon.com/news/company-news/amazon-earnings-q3-2026-report
- INTC：10/29 美股盤後。https://www.intel.com/content/www/us/en/newsroom/news/corporate/intel-reports-third-quarter-2026-financial-results.html

公司公告的會議時間不是推定的精確新聞稿發布時間。已核對的六筆觀察以來源網址及本次擷取時間存入既有 SQLite，未刪除歷史來源，也沒有將本次取得的公告回填為先前日期已知。

GOOGL 最新已排程觀察為 10/28；未用日曆本身推定結果已公布，畫面顯示「行程已過／下次未確認」。下一季日期沒有可靠來源時，保留未確認。

## 驗證

- 全套 Python 測試：497 passed。
- 完整來源模式及離線嚴格模式均實際產生 10/29 報表。
- 財報修訂、舊預估不可復活、下季切換、來源時效、區間與衝突解析、時區顯示、更新失敗保留檔案都有回歸案例。
- Chrome：1440、760、480px；美股 21／台股 24／加密 2，各市場資料隔離；無 JavaScript pageerror；收合、淺色及列印模式檢查。
- 可重跑瀏覽器檢查：`output/earnings-calendar-qa.cjs`；對應截圖在 `output/earnings-calendar-{1440,760,480}.png`。

免費來源仍可能暫時沒有新行程。本次修正保證的是不再由舊預估、錯誤日期區間或前端日期重算製造「今日」；不把缺少來源的日期當作已確認資料。

2026-10-30 補充：這份文件記錄 10/29 當時的檢查範圍，不能視為完整正確性的保證。後續補強了跨日與來源故障整合測試、歷史觀察保存、時間截點、代碼核對及精確瀏覽器驗收，詳見 [報表驗收說明](report-validation.md)。舊的畫面 smoke test 已由版本控制內的一鍵驗收取代。
