# 日韓便宜機票住宿巡邏員

每天台灣時間早上 9 點自動查：桃園、高雄直飛釜山、福岡、沖繩、大阪、首爾、東京，未來 3 個月、平日去回、4~5 晚的廉航來回票價。低於門檻就查 Google 即時機票與飯店價，推播到 Telegram。

📊 每天的價格總覽：[latest.md](latest.md)

## 條件
- 直飛、平日去回、4~5 晚
- 避開紅眼班機：去回程都要在 06:00～22:59 起飛
- 含 23kg 託運行李：廉航票價自動加每人來回估算 NT$2,400，傳統航空視為已含

## 通知門檻（每人來回含行李，可在 config.json 修改 max_price）
- 釜山、福岡、沖繩：NT$8,000
- 大阪、首爾：NT$9,000
- 東京：NT$10,000

## 需要的 4 個金鑰（放在 GitHub repo 的 Settings → Secrets and variables → Actions）
| 名稱 | 取得方式 |
|---|---|
| TELEGRAM_BOT_TOKEN | Telegram 搜尋 @BotFather → /newbot → 取名 → 拿到 token |
| TELEGRAM_CHAT_ID | 先對你的 bot 傳一句話，再開 `https://api.telegram.org/bot<TOKEN>/getUpdates`，找 `"chat":{"id":數字}` |
| TRAVELPAYOUTS_TOKEN | travelpayouts.com 免費註冊 → Profile → API token |
| SERPAPI_KEY | serpapi.com 免費註冊 → Dashboard → API Key（每月 250 次，程式每天最多用 6 次） |

## 手動執行
GitHub repo → Actions → 機票巡邏 → Run workflow（勾選 test 只送測試訊息）。
