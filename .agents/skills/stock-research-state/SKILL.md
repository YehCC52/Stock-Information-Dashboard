---
name: stock-research-state
description: "維護或除錯研究筆記、計畫、持倉、財報回顧與交易紀錄在 YAML、SQLite、localStorage、JSON 和本機 Save API 之間的保存流程。適用於資料遺失、匯入匯出、儲存衝突或 schema 遷移；單純編輯 watchlist 使用 stock-watchlist。"
---

# 研究狀態保存

先確定使用者要修改保存機制，還是實際研究資料；修正機制不代表可重設個人狀態。以下路徑相對於專案根目錄。

## 沿資料路徑定位

- `src/stock_daily_research/models.py`：`TickerResearchState`、`PostEarningsReview`、`TradeJournalEntry` 與 fills。
- `runner.py`／`report.py`（同一 package）：YAML 基線與 SQLite 狀態合併、產報及嵌入伺服器狀態。
- `src/stock_daily_research/templates/daily_report.html.j2`：`window.__serverResearch`、`window.__serverTradeJournal`、localStorage 草稿、export 與 Save payload。
- `src/stock_daily_research/storage.py`：schema／遷移、upsert、export／import；`api_server.py`、`local_auth.py`：本機請求驗證與 credential。

在問題涉及的層各選一個受影響欄位，追蹤原值、欄位是否存在、草稿值、送出 payload、持久化值與重新產報值；不要只用畫面顯示或 HTTP 200 判斷保存成功。

## 必須保留的語意

- 未編輯欄位使用伺服器原值；明確清空的字串、空陣列、false 與零不能被 truthiness fallback 還原。SQLite 已保存的空值也必須覆蓋 YAML 預設。
- 目前 import 對 ticker 的多數文字欄位採覆寫，並非通用的部分欄位 patch。新增欄位時同步核對 model、merge、HTML 嵌入、草稿、export、API、import、schema；省略欄位可能清掉既有值。
- `save_report` 對研究狀態、回顧與交易使用非覆寫 seed；較早載入的報表不能覆蓋另一 connection 剛存的新編輯。維持這項並行限制，不要把產報改為無條件 upsert。
- 普通 Save 不重設 review timestamp；完成 checklist 的真正轉換才記錄完成事件。API 的 `preserve_review_metadata=True` 防止未重新載入的瀏覽器恢復過時 metadata。
- 交易保留穩定的 `trade_id`、分批 fills、費用與幣別。人工交易紀錄和模擬回測交易是不同資料，不互相替代。
- 遷移必須可重跑並保留資料。正式資料修復前先保存可還原備份，只修改已授權標的與欄位；無法確定意圖的衝突先呈現差異。

## Save 與匯入匯出

本機 API 使用 `127.0.0.1:8765/api/save-research-state`，JSON POST 搭配 `X-Stock-Daily-Token`。保留 Origin、Content-Type、長度與 credential 檢查；不要以放寬 CORS 或移除 token 解決連線問題，也不輸出 token。

CLI 範例（使用已安裝專案的 Python）：

```sh
python run_daily.py --db /tmp/research-state-check.sqlite3 --export-research-state /tmp/research-state-check.json
```

`--export-research-state` 匯出後退出；`--import-research-state` 匯入後會繼續產報。檢查 `cli.py` 後，優先在臨時 SQLite 上使用 storage 函式驗證 roundtrip；不要為了測試匯入而改寫正式資料或觸發無關網路請求。

## 驗證變更

以臨時 SQLite 執行 `tests/test_storage.py`、`tests/test_api_server.py`、`tests/test_local_auth.py`，並依欄位加入 `tests/test_integrity_regressions.py`／`tests/test_trading_workflow.py`。涵蓋未編輯、明確清空、重複 Save、review metadata、兩個 connection 競爭，以及 export/import roundtrip。

瀏覽器儲存相關變更也需實際點擊 Save 並核對 payload 與重新載入結果；使用隔離資料庫和測試資料。報表變更依 AGENTS.md 完成整體驗收。回報修正層、驗證結果，以及是否實際修改使用者資料。

## 讀取與版本衝突

GET /api/research-state 回傳資料與 revision。報表以 If-Match 提交修改的欄位，遇 409 保留草稿。用隔離資料庫驗證跨視窗讀回、清空欄位、檢視日期及交易紀錄。遇拆股時以持倉計價日核對股數與均價。Mac 登入服務由 scripts/register_research_api_macos.sh 安裝。
