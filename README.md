# 日韓便宜機票住宿巡邏員

每天台灣時間早上 9 點自動查：桃園、高雄直飛釜山、福岡、沖繩、大阪，未來 3 個月、平日去回、4~5 晚的廉航來回票價。低於門檻就查 Google 即時機票與飯店價，推播到 Telegram。

## 通知門檻（每人來回含稅，可在 config.json 修改 max_price）
- 釜山、福岡、沖繩：NT$5,000
- 大阪：NT$6,000

## 需要的 4 個金鑰（放在 GitHub repo 的 Settings → Secrets and variables → Actions）
| 名稱 | 取得方式 |
|---|---|
| TELEGRAM_BOT_TOKEN | Telegram 搜尋 @BotFather → /newbot → 取名 → 拿到 token |
| TELEGRAM_CHAT_ID | 先對你的 bot 傳一句話，再開 `https://api.telegram.org/bot<TOKEN>/getUpdates`，找 `"chat":{"id":數字}` |
| TRAVELPAYOUTS_TOKEN | travelpayouts.com 免費註冊 → Profile → API token |
| SERPAPI_KEY | serpapi.com 免費註冊 → Dashboard → API Key（每月 250 次，程式每天最多用 6 次） |

## 手動執行
GitHub repo → Actions → 機票巡邏 → Run workflow（勾選 test 只送測試訊息）。
