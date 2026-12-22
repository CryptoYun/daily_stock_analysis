# 台股及美股盤前雷達

此功能獨立於原有每日分析。只讀取公開資料與專用資料服務，不經過 main.py、股票清單、券商或交易介面。僅提供研究資料。通知按正式及觀察分組，以繁體中文標示量比、前收價差、資料限制及 AI 狀態，機器可讀欄位使用英文。原有多語通知、Web、API、Docker 及桌面端均不變。

## 本機驗收

從專案根目錄使用 Python 3.12 及隔離環境。需 exchange-calendars 4.13.4、pandas 3.0.6、PyYAML 6.0.5 和 IANA 時區資料。Windows 若缺少時區資料，請先檢查環境的 tzdata。程式只讀取程序環境，不會自動讀取 .env。

```sh
python -m unittest discover -s tests -p test_premarket_radar.py
python -m scripts.premarket_radar --market tw --check
python -m scripts.premarket_radar --market us --check
python -m scripts.premarket_radar --market tw
python -m scripts.premarket_radar --market us
```

前 3 行離線。後 2 行在交易日對公開來源發出請求，美股需要資料金鑰。預設不發訊息或使用 AI。輸出 .radar/{tw,us}/report.json，檢查 session_date、cutoff、generated_at 確認來自本次執行。休市不產生新報告。手動盤後執行只適合診斷，公告截止為執行時刻，不能當成歷史盤前回測。

## 設定與控制費用

GitHub Environment 名稱為 premarket-radar，建議只允許受保護的 main 存取。勿在 YAML、程式、Issues 或日誌寫入私人值。交易帳號不在此功能的使用範圍內。

| 參數 | 位置及用途 |
|---|---|
| RADAR_MASSIVE_KEY | Secret，美股專用 Massive Stocks Basic。只用證券名錄、拆股及未調整 grouped daily。請先確認方案與行情授權。 |
| RADAR_SEC_CONTACT | Secret，供 SEC 公平存取要求的聯絡信箱，會以 User-Agent 送至 data.sec.gov。缺少時跳過美股公告。 |
| RADAR_BOT_TOKEN、RADAR_CHAT_ID | Secrets，專用 Telegram 機器人及私人聊天室，僅正式發送時需要。 |
| RADAR_GEMINI_KEY | Secret，限獨立且沒有連結帳務的免費專案。無法確認時留空。 |
| RADAR_GEMINI_MODEL | Variable，填寫 AI Studio 當下可用的穩定免費 Flash 或 Flash Lite 型號。 |
| RADAR_FREE_CONFIRMED | Variable，僅經帳務確認後設 true。這是人工確認開關，無法自動判別金鑰的計費層級。 |
| RADAR_ALLOW_SHARED_BARS | Variable，預設 false。公開倉庫快取可能由其他工作流程讀取，確認行情授權後才可設 true。 |
| RADAR_ALLOW_PUBLIC_JSON | Variable，預設 false。設 true 將公開可下載的 JSON 上傳一天，僅於授權允許時使用。 |

每次市場任務最多一批 generateContent，僅遇 HTTP 503 時依序等待 4、12 秒，時間足夠才重試，合計最多三次。只有最後保留的候選及觀察項有公告時傳送標題，不傳金鑰以外的私人資料。AI 只能摘錄原文及選擇風險標籤。不啟用搜尋或模型備援。遇到 429 即停止 AI，保留量化報告。不同任務共用配額時仍須由供應商免費專案限制費用。通知僅傳 Telegram 文字，不產生交易指令。

## 股池與證據

- 台股使用 TWSE 與 TPEx 公司名錄及逐日全市場行情。上市及上櫃名錄優先取公開資訊觀測站 CSV，異常時改查相應交易所 API，出表日期須在前一交易日與當天之間。交易所行情遇暫時性網路錯誤最多重試兩次。櫃買中心日線可改用其官方英文版，同樣核對日期、股數、成交金額與報價。限制四位數普通股候選，排除 -DR。金額為台幣，使用前一交易日最後揭示價差，不能解讀為盤前即時報價。
- 美股以 Massive 的 CS 類型及 XNAS、XNYS、XASE 為準，21 日均使用比較日完整名錄作分母，不因上市期間或缺少行情而縮小。排除視窗內拆股，金額按 VWAP 乘成交量估算。每 12.5 秒最多一次供應商請求。首版無 NBBO，全部列入觀察區，不進入正式名單。資料不可用時不切換到樣本池。
- 日曆取 XTAI 或 XNYS 的前 21 個完整交易日。當日不入樣。按交易日對齊，前 20 筆均量不含比較日。每日期名錄匹配至少 98%，最新可用行至少 98%。資料缺漏、非正成交量或重複衝突的個股剔除。縮短交易日計一日，不將成交量外推。交易所臨時停市可能早於日曆更新，遇公告異動應暫停。
- 門檻見 config/premarket_radar.yaml。沿用 apply_hard_filters，RVOL 至少 2。額外保守排除相鄰收盤價差異超過台股 11.5% 或美股 45% 的視窗，及高爆量長上影。這是異常風險代理，無法完整核實處置及停牌清單。
- 先按是否可驗價差、趨勢、量能及流動性選最多 30 檔。以台灣重大訊息及 SEC 公告為催化代理，72 小時內去重，24 小時內給滿分，並不表示利多。社群只取 ApeWisdom 美股首頁實際提及數，未知為 null，時間未驗證。未涵蓋一般媒體全文或台股社群。
- 最終分數由公告 35、趨勢 30、RVOL 15、流動性 15、社群 5 組成。無任何社群資料時按 95 分正規化。8 倍以上扣 10 分，15 倍以上且無公告排除。正式與觀察合計最多 10 檔。issues 與 missing_fields 區分缺漏。結果中的 partial 代表來源有限，不能視為全部資料已驗證。

## 工作流程與回滾

新增 01-premarket-radar.yml 預設只供主分支人工測試，deliver 為 false。不替換 00-daily-analysis.yml。待分別通過至少五個交易日的試跑、資料授權及通知驗收，另行批准後才取消 SCHEDULE_DISABLED 下方五行的註解。排程為台北 08:30 及紐約 09:00，時區自動處理 DST。正式模式只接受開盤前 30 至 10 分鐘內的任務，完成即送，保留通知時間，逾時停止。工作逾時 18 分鐘，失敗通知另設 2 分鐘。缺少 Telegram 授權時只能看 Actions。未觸發、取消或整個平台故障時不保證警報。

以市場序列化，已發送標記按日期快取。快取失效或送達後儲存失敗時仍可能重複，人工重跑前先核對聊天室。禁用共用行情快取時台股需 42 次行情請求，美股需 21 次加上比較日名錄分頁及拆股請求。單日匹配不足時再查一次含場外市場的未調整批次，只補原交易所名錄內未回傳的股票，排除場外交易。如時間和呼叫預算足夠，餘缺再向同一供應商查單日未調整日線。預留後續日線，補查預算以每次任務 68 次 Massive 呼叫估算，三筆無有效回應即中止單檔補查。仍不足 98% 即停止。手動預覽不使用 AI 或 Telegram。公開 JSON 關閉時，Actions 只保留執行統計；要取得完整 JSON 優先在本機執行。

資料過時、意外費用、重複通知或不合規輸出時，先停用此獨立工作流程並撤銷專用授權。確認沒有後續執行，再回復本功能的變更。原工作流程、選股設定和資料庫均無遷移。回復後檢查舊工作流程未變並重跑原始交易日曆測試。
