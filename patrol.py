"""日韓便宜機票住宿巡邏員

流程：
1. 用 Travelpayouts 掃未來幾個月、直飛、平日去回、4~5 晚的最低來回票價（每人）
2. 低於門檻的候選，取最便宜幾筆用 SerpApi 查 Google Flights 即時價與 Google Hotels 最低房價
3. 比上次通知更便宜才推播到 Telegram（避免重複轟炸）

環境變數：TRAVELPAYOUTS_TOKEN、SERPAPI_KEY（可省略）、TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID
用法：python patrol.py            正常巡邏
      python patrol.py --test     只送一則測試訊息到 Telegram
      python patrol.py --dry-run  巡邏但不送 Telegram、不寫入 state.json
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
WEEKDAYS = "一二三四五六日"
DEBUG = os.environ.get("PATROL_DEBUG") == "1" or "--debug" in sys.argv


def http_get_json(url, params, headers=None):
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram 發送失敗：{result}")


def month_list(n):
    today = date.today()
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def parse_local_date(s):
    # Travelpayouts 回傳 ISO 8601，含時區，取當地日期
    return datetime.fromisoformat(s.replace("Z", "+00:00")).date()


def scan_travelpayouts(cfg, token):
    """回傳所有符合條件的候選（每人來回價）。"""
    candidates = []
    for origin in cfg["origins"]:
        for dest_code, dest in cfg["destinations"].items():
            months = month_list(cfg["months_ahead"] + 1)
            for i, month in enumerate(months[:-1]):
              # 沒給 return_at 會被當單程，所以回程月份也要查（含跨月）
              for ret_month in (month, months[i + 1]):
                try:
                    res = http_get_json(
                        "https://api.travelpayouts.com/aviasales/v3/prices_for_dates",
                        {
                            "origin": origin,
                            "destination": dest_code,
                            "departure_at": month,
                            "return_at": ret_month,
                            "direct": "true",
                            "one_way": "false",
                            "currency": "twd",
                            "sorting": "price",
                            "limit": 200,
                        },
                        headers={"X-Access-Token": token},
                    )
                except Exception as e:  # 單一航線失敗不影響其他
                    print(f"[警告] Travelpayouts {origin}-{dest_code} {month} 失敗：{e}")
                    continue
                data = res.get("data") or []
                if DEBUG:
                    low = min((int(x["price"]) for x in data), default=None)
                    print(f"[除錯] {origin}-{dest_code} 去{month} 回{ret_month}：原始 {len(data)} 筆，最低 {low}")
                for item in data:
                    if not item.get("return_at"):
                        continue
                    if item.get("transfers", 0) or item.get("return_transfers", 0):
                        continue
                    dep = parse_local_date(item["departure_at"])
                    ret = parse_local_date(item["return_at"])
                    nights = (ret - dep).days
                    if not (cfg["min_nights"] <= nights <= cfg["max_nights"]):
                        continue
                    if cfg["weekday_only"] and (dep.weekday() >= 5 or ret.weekday() >= 5):
                        continue
                    if dep <= date.today():
                        continue
                    price = int(item["price"])
                    if price > dest["max_price"]:
                        continue
                    candidates.append({
                        "origin": origin,
                        "dest": dest_code,
                        "dest_name": dest["name"],
                        "dep": dep,
                        "ret": ret,
                        "nights": nights,
                        "price": price,
                        "airline": item.get("airline", ""),
                        "link": "https://www.aviasales.com/search/" + item["link"].lstrip("/") if item.get("link") else "",
                    })
    candidates.sort(key=lambda c: c["price"])
    return candidates


def pick_best_per_route(candidates):
    best = {}
    for c in candidates:
        key = f"{c['origin']}-{c['dest']}"
        if key not in best or c["price"] < best[key]["price"]:
            best[key] = c
    return sorted(best.values(), key=lambda c: c["price"])


def serpapi_flight(c, cfg, key):
    dest = cfg["destinations"][c["dest"]]
    res = http_get_json("https://serpapi.com/search.json", {
        "engine": "google_flights",
        "departure_id": c["origin"],
        "arrival_id": dest["flight_airport"],
        "outbound_date": c["dep"].isoformat(),
        "return_date": c["ret"].isoformat(),
        "type": 1,
        "stops": 1,  # 只要直飛
        "adults": 1,
        "currency": "TWD",
        "hl": "zh-tw",
        "gl": "tw",
        "api_key": key,
    })
    flights = (res.get("best_flights") or []) + (res.get("other_flights") or [])
    prices = [f["price"] for f in flights if isinstance(f.get("price"), (int, float))]
    if not prices:
        return None
    cheapest = min(flights, key=lambda f: f.get("price", 10**9))
    airline = ""
    if cheapest.get("flights"):
        airline = cheapest["flights"][0].get("airline", "")
    return {"price": int(min(prices)), "airline": airline,
            "url": (res.get("search_metadata") or {}).get("google_flights_url", "")}


def serpapi_hotel(c, cfg, key):
    dest = cfg["destinations"][c["dest"]]
    res = http_get_json("https://serpapi.com/search.json", {
        "engine": "google_hotels",
        "q": dest["hotel_query"],
        "check_in_date": c["dep"].isoformat(),
        "check_out_date": c["ret"].isoformat(),
        "adults": cfg["adults"],
        "currency": "TWD",
        "hl": "zh-tw",
        "gl": "tw",
        "sort_by": 3,  # 價格由低到高
        "rating": cfg["hotel_min_rating"],  # 7 = 3.5 星以上
        "api_key": key,
    })
    for p in res.get("properties") or []:
        total = (p.get("total_rate") or {}).get("extracted_lowest")
        if total:
            return {"name": p.get("name", ""), "total": int(total),
                    "rating": p.get("overall_rating"), "url": p.get("link", "")}
    return None


def fmt_date(d):
    return f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})"


def build_message(c, flight, hotel, adults):
    origin_name = {"TPE": "桃園", "KHH": "高雄"}.get(c["origin"], c["origin"])
    lines = [
        f"✈️ {origin_name} → {c['dest_name']}  {fmt_date(c['dep'])} ~ {fmt_date(c['ret'])}  {c['nights']} 晚",
    ]
    flight_pp = flight["price"] if flight else c["price"]
    src = "Google 即時" if flight else "快取價，請自行確認"
    airline = (flight or {}).get("airline") or c["airline"]
    lines.append(f"機票：每人來回 NT${flight_pp:,}（{airline}，{src}）")
    total_pp = flight_pp
    if hotel:
        hotel_pp = hotel["total"] // adults
        total_pp += hotel_pp
        rating = f"，評分 {hotel['rating']}" if hotel.get("rating") else ""
        lines.append(f"住宿：{hotel['name']} 共 NT${hotel['total']:,}（每人 NT${hotel_pp:,}{rating}）")
    lines.append(f"👉 每人合計約 NT${total_pp:,}")
    url = (flight or {}).get("url") or c["link"]
    if url:
        lines.append(url)
    return "\n".join(lines), flight_pp


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def main():
    args = sys.argv[1:]
    if "--test" in args:
        send_telegram("✅ 機票巡邏員測試成功！之後有便宜機票會在這裡通知你。")
        print("測試訊息已送出")
        return
    dry = "--dry-run" in args

    cfg = load_json(CONFIG_PATH, None)
    state = load_json(STATE_PATH, {})
    tp_token = os.environ["TRAVELPAYOUTS_TOKEN"]
    serp_key = os.environ.get("SERPAPI_KEY", "")

    candidates = scan_travelpayouts(cfg, tp_token)
    best = pick_best_per_route(candidates)
    print(f"符合條件的候選 {len(candidates)} 筆，航線 {len(best)} 條")

    messages = []
    confirmed = 0
    today = date.today().isoformat()
    for c in best:
        key = f"{c['origin']}-{c['dest']}"
        last = state.get(key)
        # 已經通知過、且還沒變更便宜就跳過（14 天後重新提醒一次）
        if last and c["price"] >= last["price"] and last.get("date", "") >= (date.today() - timedelta(days=14)).isoformat():
            continue
        flight = hotel = None
        if serp_key and confirmed < cfg["max_confirmations_per_run"]:
            confirmed += 1
            try:
                flight = serpapi_flight(c, cfg, serp_key)
            except Exception as e:
                print(f"[警告] SerpApi 機票 {key} 失敗：{e}")
            try:
                hotel = serpapi_hotel(c, cfg, serp_key)
            except Exception as e:
                print(f"[警告] SerpApi 飯店 {key} 失敗：{e}")
            # 即時價已超過門檻就不通知（快取價過期）
            if flight and flight["price"] > cfg["destinations"][c["dest"]]["max_price"]:
                print(f"{key} 即時價 {flight['price']} 已超過門檻，略過")
                continue
        text, pp = build_message(c, flight, hotel, cfg["adults"])
        messages.append(text)
        state[key] = {"price": min(pp, c["price"]), "date": today}

    if not messages:
        print("今天沒有新的便宜機票")
        return
    body = "🔔 便宜機票巡邏報告\n\n" + "\n\n".join(messages)
    print(body)
    if dry:
        return
    send_telegram(body)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
