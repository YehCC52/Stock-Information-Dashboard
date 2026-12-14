---
name: stock-report-acceptance
description: "執行或維護本專案跨日報表與瀏覽器驗收；適用於資料日期、快取、EPS 期間、操作限制或呈現一致性的回歸驗證。純版面設計使用 stock-dashboard-design；例行閱讀 Daily 不需啟動完整驗收。"
---

# 報表驗收

將錯誤定位到來源解析、SQLite、分析或呈現層；驗證實際輸出與獨立預期值，而非只確認能產檔。以下路徑與指令皆相對於專案根目錄，Python 使用已安裝專案的環境。

## 選擇檢查範圍

- 完整開發驗收：先讀 `docs/report-validation.md`、`scripts/check_report_quality.py` 與 `.github/workflows/report-validation.yml`，確認目前依賴與入口。
- 新增期間或行情完整性案例：讀 `docs/report-integrity-fixes.md` 中相關說明，再核對 `period_contract.py`、`market_sessions.py` 與對應測試；這些模組位於 `src/stock_daily_research/`。
- 特定正式報表的數據核對：另外取得來源原始回應，保留資料日與取得時間。測試 fixture 的價格不代表真實行情，SQLite 或畫面輸出不能直接充當外部正確性的答案。

## 執行與診斷

```sh
python scripts/check_report_quality.py
```

入口依序執行 pytest、隔離報表情境建置、瀏覽器驗收。Node、Playwright 與 Chromium 的版本及安裝方式以 CI workflow 為準；可用 `--node` 指定 Node，`NODE_PATH` 指向 Playwright，`STOCK_BROWSER_EXECUTABLE` 指定瀏覽器。缺少依賴應記為未完成，不能略過瀏覽器後宣稱全部通過。

定位失敗時可單獨執行失敗層：

```sh
python scripts/build_report_acceptance.py
node scripts/verify_report_browser.cjs --manifest output/report-acceptance/manifest.json --prove-oracle
```

`output/report-acceptance/` 是隔離測試產物。勿為測試修改個人 `watchlist.yaml`、正式 SQLite 或已發布報表。修正後重跑失敗層，完成程式變更時依 AGENTS.md 執行所需完整驗收。

## 新增案例的判準

- 從原始輸入或手動確定的交易日、財務期間寫預期值；不要呼叫 production formatter 或複製目前輸出來生成答案。
- 日期／快取案例固定時區、取得時間和寫入順序，覆蓋同日公告前後、來源失敗與歷史截點；測試中明確替換所有可能使用的網路備援。
- 期間案例區分 TTM、NTM、下一財年與下一季度；未知期間不得進入判斷，舊快取不得恢復已排除資料。
- 行情未通過完整日線與技術日期檢查時，瀏覽器也不得留下操作價位、2R 或部位數量。
- 美股 10MA 驗收包含同日由有效報表切換為暫不可用或停用監控。確認 JSON 與 CSV 已清除舊訊號，Daily 的檔案雜湊可攔下混入的舊匯出。跨收盤時另檢查減碼參考停用、事件旗標及連跌天數。
- 瀏覽器驗收確認優先清單顯示原有突破與回檔檢查，以及減碼區塊只在美股頁顯示。合併行動列要同時保留兩類理由，且每個市場的標的不重複。
- 核對八個導覽目標、頁籤選取狀態與內容參照。驗證黏性導覽跳轉後標題可見，同一市場預設最多五檔行動。核對策略選單的符合檔數、分數與色彩，實際用鍵盤及觸控展開五維依據。展開價量圖與逐日表，核對資料日、價位與重新展開時的列數。
- 風險主卡以原幣別金額、正式停損覆蓋及缺少計算資料的筆數為驗收值。缺匯率時核對有效的原幣金額仍可讀，跨市場資料缺口與估值快取都只標於其實際範圍。
- 驗證 US／Taiwan／crypto 與 1440／760／480px；檢查實際數值、市場隔離、收合、主題、列印與 overflow。沿用 `--prove-oracle` 刻意錯誤攔截，避免驗收器只驗證自己。

回報執行指令、退出結果、證據路徑與未完成層。區分「程式驗收通過」和「正式來源數據已核對」，不將其中之一推論為另一個。

## 每日工作流程

以實際 DOM 操作驗證三層首頁、各市場持股明細、兩份草稿之間的 SQLite 讀寫及舊檢視日期。正式報表另外核對 15 檔美股與五檔優先股、BTC/ETH 的來源與時點，以及有公司行動的持股成本。
