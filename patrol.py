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
import html
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")
REPORT_PATH = os.path.join(HERE, "latest.md")
HTML_PATH = os.path.join(HERE, "index.html")
TW_TZ = timezone(timedelta(hours=8))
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


def parse_local_dt(s):
    # Travelpayouts 回傳 ISO 8601，含當地時區
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def bag_fee(cfg, airline_code):
    b = cfg["baggage"]
    return b["lcc_fee"] if airline_code in b["lcc_airlines"] else b["other_fee"]


def not_redeye(cfg, *dts):
    r = cfg.get("no_redeye")
    if not r:
        return True
    return all(r["earliest_hour"] <= d.hour <= r["latest_hour"] for d in dts)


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
                    dep_dt = parse_local_dt(item["departure_at"])
                    ret_dt = parse_local_dt(item["return_at"])
                    dep, ret = dep_dt.date(), ret_dt.date()
                    nights = (ret - dep).days
                    if not (cfg["min_nights"] <= nights <= cfg["max_nights"]):
                        continue
                    if cfg["weekday_only"] and (dep.weekday() >= 5 or ret.weekday() >= 5):
                        continue
                    if dep <= date.today():
                        continue
                    if not not_redeye(cfg, dep_dt, ret_dt):
                        continue
                    price = int(item["price"])
                    airline = item.get("airline", "")
                    link = item.get("link") or ""
                    # airline 欄位有時是代售航空，實際承運航空在連結的 t= 參數開頭
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
                    carrier = (q.get("t") or [""])[0][:2] or airline
                    bag = max(bag_fee(cfg, airline), bag_fee(cfg, carrier))
                    candidates.append({
                        "origin": origin,
                        "dest": dest_code,
                        "dest_name": dest["name"],
                        "dep": dep,
                        "ret": ret,
                        "dep_time": dep_dt.strftime("%H:%M"),
                        "ret_time": ret_dt.strftime("%H:%M"),
                        "nights": nights,
                        "fare": price,
                        "bag": bag,
                        "price": price + bag,  # 含行李每人來回
                        "max_price": dest["max_price"],
                        "airline": carrier,
                        "link": ("https://www.aviasales.com" + link) if link.startswith("/") else link,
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
        **({"outbound_times": f"{cfg['no_redeye']['earliest_hour']},{cfg['no_redeye']['latest_hour']}",
            "return_times": f"{cfg['no_redeye']['earliest_hour']},{cfg['no_redeye']['latest_hour']}"}
           if cfg.get("no_redeye") else {}),
        "adults": 1,
        "currency": "TWD",
        "hl": "zh-tw",
        "gl": "tw",
        "api_key": key,
    })
    flights = (res.get("best_flights") or []) + (res.get("other_flights") or [])
    flights = [f for f in flights if isinstance(f.get("price"), (int, float))]
    if not flights:
        return None
    cheapest = min(flights, key=lambda f: f["price"])
    airline, code, dep_time = "", "", ""
    if cheapest.get("flights"):
        seg = cheapest["flights"][0]
        airline = seg.get("airline", "")
        code = (seg.get("flight_number") or "").split(" ")[0]
        dep_time = ((seg.get("departure_airport") or {}).get("time") or "")[-5:]
    fare = int(cheapest["price"])
    bag = bag_fee(cfg, code)
    return {"fare": fare, "bag": bag, "price": fare + bag, "airline": airline, "dep_time": dep_time,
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
    f = flight or c
    lines = [
        f"✈️ {origin_name} → {c['dest_name']}  {fmt_date(c['dep'])} ~ {fmt_date(c['ret'])}  {c['nights']} 晚",
        f"去程 {f.get('dep_time') or c['dep_time']} 起飛，回程 {c['ret_time']} 起飛",
    ]
    src = "Google 即時" if flight else "快取價，請自行確認"
    airline = f.get("airline") or c["airline"]
    bag_txt = f"＋行李估 NT${f['bag']:,}" if f["bag"] else "（已含託運）"
    lines.append(f"機票：每人來回 NT${f['fare']:,}{bag_txt} = NT${f['price']:,}（{airline}，{src}）")
    total_pp = f["price"]
    if hotel:
        hotel_pp = hotel["total"] // adults
        total_pp += hotel_pp
        rating = f"，評分 {hotel['rating']}" if hotel.get("rating") else ""
        lines.append(f"住宿：{hotel['name']} 共 NT${hotel['total']:,}（每人 NT${hotel_pp:,}{rating}）")
    lines.append(f"👉 每人合計約 NT${total_pp:,}")
    url = (flight or {}).get("url") or c["link"]
    if url:
        lines.append(url)
    return "\n".join(lines), f["price"]


def write_report(cfg, best_all, messages):
    now = datetime.now(TW_TZ).strftime("%Y/%m/%d %H:%M")
    origin_name = {"TPE": "桃園", "KHH": "高雄"}
    rows = []
    for c in sorted(best_all, key=lambda c: (c["origin"], c["price"])):
        ok = "✅ 低於門檻" if c["price"] <= c["max_price"] else "—"
        link = f"[看票]({c['link']})" if c["link"] else ""
        rows.append(f"| {origin_name.get(c['origin'], c['origin'])} | {c['dest_name']} | "
                    f"{fmt_date(c['dep'])} {c['dep_time']} ~ {fmt_date(c['ret'])} {c['ret_time']} | {c['airline']} | "
                    f"{c['fare']:,} | {c['bag']:,} | **{c['price']:,}** | {c['max_price']:,} | {ok} | {link} |")
    lines = [
        "# ✈️ 日韓便宜機票巡邏總覽",
        "",
        f"更新時間：{now}（台灣時間）",
        "",
        "條件：直飛、平日去回、4~5 晚、避開紅眼班機、含 23kg 行李估算。價格為每人來回新臺幣，來源為 Travelpayouts 快取，訂票前請再確認。",
        "",
        "## 各航線目前最低價",
        "",
        "| 出發 | 目的地 | 日期與起飛時間 | 航空 | 票價 | 行李 | 含行李 | 門檻 | 狀態 | 連結 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ] + (rows or ["| | 今天沒有符合條件的航班資料 | | | | | | | | |"])
    lines += ["", "## 今天的通知", ""]
    lines += [m.replace("\n", "  \n") + "\n" for m in messages] or ["今天沒有新通知。"]
    with open(REPORT_PATH, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")


def write_html(cfg, best_all, messages):
    esc = html.escape
    now = datetime.now(TW_TZ).strftime("%Y/%m/%d %H:%M")
    origin_name = {"TPE": "桃園", "KHH": "高雄"}
    cards = []
    for c in sorted(best_all, key=lambda c: c["price"] - c["max_price"]):
        ok = c["price"] <= c["max_price"]
        diff = c["price"] - c["max_price"]
        status = "低於門檻" if ok else f"差 NT${diff:,}"
        bag = f"＋行李 {c['bag']:,}" if c["bag"] else "含託運"
        link = f'<a href="{esc(c["link"])}" target="_blank" rel="noopener">看票 →</a>' if c["link"] else ""
        cards.append(f"""<div class="card{' ok' if ok else ''}">
  <div class="top"><span class="route">{esc(origin_name.get(c['origin'], c['origin']))} → {esc(c['dest_name'])}</span><span class="tag">{esc(status)}</span></div>
  <div class="price">NT${c['price']:,}<small> / 每人來回</small></div>
  <div class="meta">票價 {c['fare']:,}{esc(bag)}・門檻 {c['max_price']:,}</div>
  <div class="meta">{esc(fmt_date(c['dep']))} {esc(c['dep_time'])} 去 ・ {esc(fmt_date(c['ret']))} {esc(c['ret_time'])} 回 ・ {c['nights']} 晚 ・ {esc(c['airline'])}</div>
  <div class="link">{link}</div>
</div>""")
    if not cards:
        cards.append('<p class="empty">今天沒有符合條件的航班資料。</p>')
    notes = "".join(f"<pre>{esc(m)}</pre>" for m in messages) or '<p class="empty">今天沒有新通知。</p>'
    page = f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>日韓便宜機票巡邏總覽</title>
<style>
:root{{--bg:#f6f7f9;--fg:#1d2330;--mut:#667085;--card:#fff;--line:#e4e7ec;--ok:#0f7b4b;--okbg:#e7f6ee;--acc:#2563eb}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1218;--fg:#e8eaf0;--mut:#98a2b3;--card:#181c24;--line:#2a303c;--ok:#4ade80;--okbg:#12301f;--acc:#7aa2ff}}}}
*{{box-sizing:border-box}}body{{margin:0;font-family:system-ui,-apple-system,"Noto Sans TC","PingFang TC",sans-serif;background:var(--bg);color:var(--fg)}}
main{{max-width:900px;margin:0 auto;padding:24px 16px 48px}}h1{{font-size:1.5rem;margin:0 0 4px}}h2{{font-size:1.1rem;margin:32px 0 12px}}
.sub{{color:var(--mut);font-size:.9rem;line-height:1.6}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}}
.card.ok{{border-color:var(--ok);box-shadow:0 0 0 1px var(--ok) inset}}
.top{{display:flex;justify-content:space-between;align-items:center;gap:8px}}.route{{font-weight:600}}
.tag{{font-size:.75rem;padding:2px 8px;border-radius:999px;background:var(--line);color:var(--mut);white-space:nowrap}}
.ok .tag{{background:var(--okbg);color:var(--ok)}}
.price{{font-size:1.5rem;font-weight:700;margin:8px 0 4px;font-variant-numeric:tabular-nums}}.price small{{font-size:.75rem;font-weight:400;color:var(--mut)}}
.meta{{color:var(--mut);font-size:.82rem;line-height:1.6}}.link{{margin-top:6px}}a{{color:var(--acc);text-decoration:none}}
pre{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;white-space:pre-wrap;font-family:inherit;font-size:.9rem}}
.empty{{color:var(--mut)}}
</style></head><body><main>
<h1>✈️ 日韓便宜機票巡邏總覽</h1>
<div class="sub">更新時間：{now}（台灣時間）<br>條件：直飛、平日去回、4~5 晚、避開紅眼班機、含 23kg 行李估算。價格為每人來回新臺幣，來源為快取資料，訂票前請再確認。</div>
<h2>各航線目前最低價</h2>
<div class="grid">{''.join(cards)}</div>
<h2>今天的通知</h2>
{notes}
</main></body></html>
"""
    with open(HTML_PATH, "w", encoding="utf-8") as fp:
        fp.write(page)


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
    best_all = pick_best_per_route(candidates)
    best = [c for c in best_all if c["price"] <= c["max_price"]]
    print(f"通過日期與時段條件 {len(candidates)} 筆，低於門檻航線 {len(best)} 條")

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
            if flight and flight["price"] > c["max_price"]:
                print(f"{key} 即時價 {flight['price']} 已超過門檻，略過")
                continue
        text, pp = build_message(c, flight, hotel, cfg["adults"])
        messages.append(text)
        state[key] = {"price": min(pp, c["price"]), "date": today}

    if not dry:
        write_report(cfg, best_all, messages)
        write_html(cfg, best_all, messages)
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
