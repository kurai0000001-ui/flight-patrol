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
import random
import re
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
HISTORY_PATH = os.path.join(HERE, "history.json")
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
    scan_travelpayouts.calls = scan_travelpayouts.fails = 0
    for origin in cfg["origins"]:
        for dest_code, dest in cfg["destinations"].items():
            months = month_list(cfg["months_ahead"] + 1)
            for i, month in enumerate(months[:-1]):
              # 沒給 return_at 會被當單程，所以回程月份也要查（含跨月）
              for ret_month in (month, months[i + 1]):
                scan_travelpayouts.calls += 1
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
                    scan_travelpayouts.fails += 1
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


def trip_link(c, cfg):
    """Trip.com 同日期航班搜尋連結（Trip.com 沒有開放個人 API，改用一鍵比價連結）。"""
    dest = cfg["destinations"][c["dest"]]
    return ("https://tw.trip.com/flights/showfarefirst?" + urllib.parse.urlencode({
        "dcity": c["origin"].lower(), "acity": dest["flight_airport"].lower(),
        "ddate": c["dep"].isoformat(), "rdate": c["ret"].isoformat(),
        "triptype": "rt", "class": "y", "quantity": 1, "nonstoponly": "on",
        "locale": "zh-TW", "curr": "TWD"}))


def build_message(c, flight, hotel, adults, cfg=None):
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
    if cfg:
        lines.append("Trip.com 比價：" + trip_link(c, cfg))
    return "\n".join(lines), f["price"]


ORIGIN_NAME = {"TPE": "桃園", "KHH": "高雄"}


def monthly_lows(candidates):
    """各航線 × 出發月份的最低含行李價，用來看哪幾個月容易出現便宜票。"""
    months = sorted({c["dep"].strftime("%Y-%m") for c in candidates})
    table = {}
    for c in candidates:
        route = f"{ORIGIN_NAME.get(c['origin'], c['origin'])}→{c['dest_name']}"
        m = c["dep"].strftime("%Y-%m")
        row = table.setdefault(route, {})
        if m not in row or c["price"] < row[m]:
            row[m] = c["price"]
    return {"months": months, "rows": table}


def month_label(m):
    y, mo = m.split("-")
    return f"{int(y) % 100}/{int(mo)}月"


def write_report(cfg, best_all, messages, month_table):
    now = datetime.now(TW_TZ).strftime("%Y/%m/%d %H:%M")
    origin_name = {"TPE": "桃園", "KHH": "高雄"}
    rows = []
    for c in sorted(best_all, key=lambda c: (c["origin"], c["price"])):
        ok = "✅ 低於門檻" if c["price"] <= c["max_price"] else "—"
        link = (f"[看票]({c['link']}) " if c["link"] else "") + f"[Trip.com]({trip_link(c, cfg)})"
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
    mt = month_table
    if mt["months"]:
        lines += ["", "## 各出發月份最低價（找便宜月份用，★ 為該航線最便宜月份）", "",
                  "| 航線 | " + " | ".join(month_label(m) for m in mt["months"]) + " |",
                  "|---|" + "---|" * len(mt["months"])]
        for route, row in sorted(mt["rows"].items()):
            low = min(row.values())
            cells = [("★" if row.get(m) == low else "") + (f"{row[m]:,}" if m in row else "–") for m in mt["months"]]
            lines.append(f"| {route} | " + " | ".join(cells) + " |")
    lines += ["", "## 今天的通知", ""]
    lines += [m.replace("\n", "  \n") + "\n" for m in messages] or ["今天沒有新通知。"]
    with open(REPORT_PATH, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")


def write_html(cfg, best_all, messages, month_table, hist=None):
    esc = html.escape
    now = datetime.now(TW_TZ).strftime("%Y/%m/%d %H:%M")
    origin_name = ORIGIN_NAME
    cards = []
    for c in sorted(best_all, key=lambda c: c["price"] - c["max_price"]):
        ok = c["price"] <= c["max_price"]
        diff = c["price"] - c["max_price"]
        status = "低於門檻" if ok else f"差 NT${diff:,}"
        bag = f"＋行李 {c['bag']:,}" if c["bag"] else "含託運"
        link = (f'<a href="{esc(c["link"])}" target="_blank" rel="noopener">看票 →</a>' if c["link"] else "") + \
               f'<a href="{esc(trip_link(c, cfg))}" target="_blank" rel="noopener">Trip.com 比價 →</a>'
        flag = "🇰🇷" if c["dest"] in ("PUS", "SEL") else "🇯🇵"
        cards.append(f"""<div class="card{' ok' if ok else ''}">
  <div class="top"><span class="route">{flag} {esc(origin_name.get(c['origin'], c['origin']))} <i>✈</i> {esc(c['dest_name'])}</span><span class="tag">{'✿ ' if ok else ''}{esc(status)}</span></div>
  <div class="price">NT${c['price']:,}<small>每人來回・含行李</small></div>
  <div class="dash"></div>
  <div class="meta"><b>去</b>{esc(fmt_date(c['dep']))} {esc(c['dep_time'])} 起飛</div>
  <div class="meta"><b>回</b>{esc(fmt_date(c['ret']))} {esc(c['ret_time'])} 起飛・{c['nights']} 晚</div>
  <div class="meta">{esc(c['airline'])}・票價 {c['fare']:,}{esc(bag)}</div>
  <div class="meta">門檻 {c['max_price']:,}{'・Google 即時' if c.get('live') else ''}</div>
  {sparkline(series(hist or {}, c['origin'] + '-' + c['dest']), c['max_price'])}
  <div class="link">{link}</div>
</div>""")
    if not cards:
        cards.append('<p class="empty">今天沒有符合條件的航班資料。</p>')
    mt = month_table
    mrows = []
    for route, row in sorted(mt["rows"].items()):
        low = min(row.values())
        tds = "".join(
            f'<td class="{"low" if row.get(m) == low else ""}">{row[m]:,}</td>' if m in row else "<td>–</td>"
            for m in mt["months"])
        mrows.append(f"<tr><th>{esc(route)}</th>{tds}</tr>")
    month_html = (f"""<div class="tbl"><table><thead><tr><th>航線</th>{"".join(f"<th>{esc(month_label(m))}</th>" for m in mt["months"])}</tr></thead>
<tbody>{"".join(mrows)}</tbody></table></div><div class="sub" style="margin-top:8px">✿ 為該航線最便宜的出發月份。資料只含已有人搜尋過的日期，空白不代表沒有航班。</div>"""
                  if mrows else '<p class="empty">尚無資料。</p>')
    def linkify(m):
        return re.sub(r"(https?://[^\s<]+)", lambda x: f'<a href="{x.group(1)}" target="_blank" rel="noopener">開啟連結 →</a>', esc(m))
    notes = "".join(f"<pre>{linkify(m)}</pre>" for m in messages) or '<p class="empty">今天沒有新通知。</p>'
    page = f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>日韓便宜機票巡邏總覽</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Huninn&family=Noto+Sans+TC:wght@400;700&display=swap" rel="stylesheet">
<style>
:root{{--bg:#f3ebe1;--paper:#fffaf3;--fg:#5b4636;--mut:#9c8574;--line:#e6d6c4;--tea:#c9a582;--deep:#8b6a4f;--ok:#7c9a6b;--okbg:#eef3e6;--pink:#e8b4a8}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:"Huninn","Noto Sans TC","PingFang TC",system-ui,sans-serif;background:var(--bg);color:var(--fg);
  background-image:radial-gradient(var(--line) 1.2px,transparent 1.2px);background-size:22px 22px}}
main{{max-width:880px;margin:0 auto;padding:36px 18px 56px}}
header{{text-align:center;margin-bottom:28px}}
.jp{{letter-spacing:.3em;color:var(--tea);font-size:.78rem}}
h1{{font-size:1.6rem;margin:6px 0 10px;color:var(--deep);font-weight:700}}
h1 .cloud{{display:inline-block;animation:float 3s ease-in-out infinite}}
@keyframes float{{50%{{transform:translateY(-4px)}}}}
.sub{{color:var(--mut);font-size:.82rem;line-height:1.8}}
.pill{{display:inline-block;background:var(--paper);border:1px solid var(--line);border-radius:999px;padding:4px 14px;margin:2px;font-size:.78rem;color:var(--deep)}}
h2{{font-size:1.05rem;color:var(--deep);margin:36px 0 14px;display:flex;align-items:center;gap:10px}}
h2::before{{content:"";width:8px;height:8px;border-radius:50%;background:var(--pink);box-shadow:14px 0 0 var(--tea)}}
h2 span{{margin-left:16px}}
h2 small{{color:var(--tea);font-weight:400;font-size:.72rem;letter-spacing:.15em}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:14px}}
.card{{background:var(--paper);border:1.5px solid var(--line);border-radius:18px;padding:16px 18px;box-shadow:0 3px 0 var(--line);transition:transform .15s}}
.card:hover{{transform:translateY(-2px)}}
.card.ok{{border-color:var(--ok);box-shadow:0 3px 0 var(--ok)}}
.top{{display:flex;justify-content:space-between;align-items:center;gap:8px}}
.route{{font-weight:700}}.route i{{font-style:normal;color:var(--tea);font-size:.85em}}
.tag{{font-size:.72rem;padding:3px 10px;border-radius:999px;background:#f1e4d6;color:var(--mut);white-space:nowrap}}
.ok .tag{{background:var(--okbg);color:var(--ok)}}
.price{{font-size:1.55rem;font-weight:700;margin:10px 0 2px;color:var(--deep);font-variant-numeric:tabular-nums}}
.price small{{display:block;font-size:.7rem;font-weight:400;color:var(--mut)}}
.dash{{border-top:2px dashed var(--line);margin:10px -18px;position:relative}}
.dash::before,.dash::after{{content:"";position:absolute;top:-8px;width:14px;height:14px;border-radius:50%;background:var(--bg)}}
.dash::before{{left:-8px}}.dash::after{{right:-8px}}
.meta{{color:var(--mut);font-size:.8rem;line-height:1.8}}
.meta b{{display:inline-block;background:var(--tea);color:#fff;border-radius:6px;font-size:.68rem;padding:0 5px;margin-right:4px;font-weight:400}}
.link{{margin-top:8px;display:flex;gap:8px;flex-wrap:wrap}}
.link a{{font-size:.76rem;color:var(--deep);text-decoration:none;background:#f1e4d6;border-radius:999px;padding:4px 12px}}
.link a:hover{{background:var(--tea);color:#fff}}
.tbl{{overflow-x:auto;background:var(--paper);border:1.5px solid var(--line);border-radius:18px}}
table{{border-collapse:collapse;width:100%;font-size:.82rem;font-variant-numeric:tabular-nums}}
th,td{{padding:9px 12px;border-bottom:1px dashed var(--line);text-align:right;white-space:nowrap}}
tr:last-child th,tr:last-child td{{border-bottom:0}}
th:first-child{{text-align:left;color:var(--fg)}}thead th{{color:var(--mut);font-weight:400}}
td.low{{color:var(--ok);font-weight:700}}td.low::before{{content:"✿ ";font-weight:400}}
pre a{{color:var(--deep);background:#f1e4d6;border-radius:999px;padding:1px 10px;text-decoration:none;font-size:.78rem}}
pre{{background:var(--paper);border:1.5px solid var(--line);border-radius:18px;padding:14px 16px;white-space:pre-wrap;word-break:break-all;font-family:inherit;font-size:.85rem;line-height:1.7}}
.empty{{color:var(--mut);text-align:center;padding:18px;background:var(--paper);border-radius:18px;border:1.5px dashed var(--line)}}
.spark{{width:100%;height:44px;margin-top:8px;display:block}}
.spark .ln{{fill:none;stroke:var(--deep);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}}
.spark .thr{{stroke:var(--tea);stroke-width:1;stroke-dasharray:3 3}}
.spark .dot{{fill:var(--deep);stroke:var(--paper);stroke-width:2}}
.spark-cap,.spark-empty{{color:var(--mut);font-size:.7rem;margin-top:2px}}
footer{{text-align:center;color:var(--tea);font-size:.75rem;margin-top:40px}}
</style></head><body><main>
<header>
<div class="jp">たびのパトロール</div>
<h1><span class="cloud">☁️</span> 日韓便宜機票巡邏 <span class="cloud">✈️</span></h1>
<div class="sub">更新時間 {now}（台灣時間）</div>
<div style="margin-top:10px"><span class="pill">直飛</span><span class="pill">平日去回</span><span class="pill">4~5 晚</span><span class="pill">不搭紅眼</span><span class="pill">含 23kg 行李</span></div>
</header>
<h2><span>各航線目前最低價 <small>本日の最安値</small></span></h2>
<div class="grid">{''.join(cards)}</div>
<h2><span>各出發月份最低價 <small>月別の最安値</small></span></h2>
{month_html}
<h2><span>今天的通知 <small>おしらせ</small></span></h2>
{notes}
<footer>價格為每人來回新臺幣，來源為快取資料，訂票前請再確認 ♡</footer>
</main></body></html>
"""
    with open(HTML_PATH, "w", encoding="utf-8") as fp:
        fp.write(page)


def tw_today():
    return datetime.now(TW_TZ).date()


def sample_live(cfg, key, candidates, state, n):
    """用閒置的 SerpApi 額度直接查 Google 即時價，補 Travelpayouts 快取漏掉的日期。
    航線輪流查；日期挑該航線目前最便宜的月份（沒有資料就隨機月份）裡的隨機平日組合。"""
    routes = [(o, d) for o in cfg["origins"] for d in cfg["destinations"]]
    idx = state.get("_sample_idx", 0)
    out, used = [], 0
    start = tw_today() + timedelta(days=7)
    for _ in range(n):
        o, d = routes[idx % len(routes)]
        idx += 1
        mine = [c for c in candidates if c["origin"] == o and c["dest"] == d]
        if mine:
            month = min(mine, key=lambda c: c["price"])["dep"].strftime("%Y-%m")
        else:
            month = random.choice(month_list(cfg["months_ahead"])[1:])
        y, m = map(int, month.split("-"))
        combos = []
        for day in range(1, 32):
            try:
                dd = date(y, m, day)
            except ValueError:
                break
            if dd < start:
                continue
            for nights in range(cfg["min_nights"], cfg["max_nights"] + 1):
                rr = dd + timedelta(days=nights)
                if cfg["weekday_only"] and (dd.weekday() >= 5 or rr.weekday() >= 5):
                    continue
                combos.append((dd, rr, nights))
        if not combos:
            continue
        dep, ret, nights = random.choice(combos)
        dest = cfg["destinations"][d]
        used += 1
        try:
            f = serpapi_flight({"origin": o, "dest": d, "dep": dep, "ret": ret}, cfg, key)
        except Exception as e:
            print(f"[警告] SerpApi 抽查 {o}-{d} 失敗：{e}")
            continue
        print(f"[抽查] {o}-{d} {dep}~{ret}：{f['price'] if f else '無直飛'}")
        if not f:
            continue
        out.append({
            "origin": o, "dest": d, "dest_name": dest["name"], "dep": dep, "ret": ret,
            "dep_time": f.get("dep_time") or "", "ret_time": "白天", "nights": nights,
            "fare": f["fare"], "bag": f["bag"], "price": f["price"], "max_price": dest["max_price"],
            "airline": f["airline"], "link": f["url"], "live": True,
        })
    state["_sample_idx"] = idx
    return out, used


def update_history(best_all):
    hist = load_json(HISTORY_PATH, {})
    today = tw_today().isoformat()
    day = hist.setdefault(today, {})
    for c in best_all:
        key = f"{c['origin']}-{c['dest']}"
        day[key] = min(day.get(key, 10**9), c["price"])
    cutoff = (tw_today() - timedelta(days=120)).isoformat()
    return {k: v for k, v in sorted(hist.items()) if k >= cutoff}


def recent_low(hist, key, days=30):
    """過去 N 天（不含今天）的最低價與有資料的天數。"""
    today = tw_today()
    vals = [v[key] for d, v in hist.items()
            if key in v and (today - timedelta(days=days)).isoformat() <= d < today.isoformat()]
    return (min(vals) if vals else None), len(vals)


def series(hist, key, days=30):
    today = tw_today()
    return [(d, v[key]) for d, v in sorted(hist.items())
            if key in v and d >= (today - timedelta(days=days)).isoformat()]


def sparkline(points, threshold):
    """單一序列走勢小圖：2px 線、末點加圓點、門檻虛線，滑過點可看數值。"""
    if len(points) < 2:
        return '<div class="spark-empty">走勢累積中…</div>'
    w, h, pad = 220, 44, 6
    vals = [p[1] for p in points] + [threshold]
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) or 1
    def xy(i, v):
        return pad + i * (w - 2 * pad) / (len(points) - 1), h - pad - (v - lo) * (h - 2 * pad) / rng
    pts = [xy(i, v) for i, (_, v) in enumerate(points)]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    ty = xy(0, threshold)[1]
    hits = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="transparent"><title>{d[5:].replace("-", "/")}  NT${v:,}</title></circle>'
        for (x, y), (d, v) in zip(pts, points))
    lx, ly = pts[-1]
    low = min(p[1] for p in points)
    return (f'<svg class="spark" viewBox="0 0 {w} {h}" role="img" aria-label="近 30 天最低價走勢，最低 NT${low:,}">'
            f'<line x1="{pad}" x2="{w - pad}" y1="{ty:.1f}" y2="{ty:.1f}" class="thr"/>'
            f'<polyline points="{poly}" class="ln"/>'
            f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4" class="dot"/>{hits}</svg>'
            f'<div class="spark-cap">近 30 天最低 NT${low:,}・虛線為門檻</div>')


def weekly_summary(cfg, hist, budget):
    today = tw_today()
    lines = ["🗓 每週機票摘要（近 7 天各航線最低價，每人來回含行李）", ""]
    rows = []
    for o in cfg["origins"]:
        for d, dest in cfg["destinations"].items():
            key = f"{o}-{d}"
            low, n = recent_low(hist, key, 7)
            today_v = (hist.get(today.isoformat()) or {}).get(key)
            vals = [v for v in (low, today_v) if v]
            if not vals:
                continue
            v = min(vals)
            gap = v - dest["max_price"]
            mark = "✅ 已低於門檻" if gap <= 0 else f"差 {gap:,}"
            rows.append((gap, f"{ORIGIN_NAME.get(o, o)}→{dest['name']}：NT${v:,}（{mark}）"))
    lines += [r for _, r in sorted(rows)] or ["本週沒有符合條件的資料"]
    lines += ["", f"SerpApi 本月已用 {budget['used']} 次", "巡邏員運作正常 ✿"]
    return "\n".join(lines)


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def run(cfg, dry):
    state = load_json(STATE_PATH, {})
    tp_token = os.environ["TRAVELPAYOUTS_TOKEN"]
    serp_key = os.environ.get("SERPAPI_KEY", "")
    today = tw_today().isoformat()
    this_month = today[:7]
    budget = state.get("_serpapi") or {}
    if budget.get("month") != this_month:
        budget = {"month": this_month, "used": 0}
    limit = cfg.get("serpapi_monthly_limit", 240)
    alerts = []

    candidates = scan_travelpayouts(cfg, tp_token)
    if scan_travelpayouts.calls and scan_travelpayouts.fails == scan_travelpayouts.calls:
        alerts.append("Travelpayouts 全部查詢失敗，可能是 token 失效或服務異常")

    # 3. 閒置額度抽查 Google 即時價（保留 1/3 額度給確認與住宿）
    n = cfg.get("serpapi_samples_per_run", 1)
    if serp_key and budget["used"] + n <= limit * 2 // 3:
        live, used = sample_live(cfg, serp_key, candidates, state, n)
        budget["used"] += used
        candidates += live

    best_all = pick_best_per_route(candidates)
    hist = update_history(best_all)

    # 低於門檻，或比近 30 天最低再便宜 10% 以上（創新低）
    eligible = []
    for c in best_all:
        key = f"{c['origin']}-{c['dest']}"
        low, ndays = recent_low(hist, key, 30)
        if c["price"] <= c["max_price"]:
            eligible.append((c, "threshold", low))
        elif low and ndays >= cfg.get("new_low_min_days", 7) and c["price"] <= low * (1 - cfg.get("new_low_drop", 0.1)):
            eligible.append((c, "low", low))
    print(f"通過日期與時段條件 {len(candidates)} 筆，可通知航線 {len(eligible)} 條")

    messages = []
    confirmed = 0
    for c, reason, low in eligible:
        key = f"{c['origin']}-{c['dest']}" + ("" if reason == "threshold" else "-low")
        last = state.get(key)
        # 已經通知（或確認過已漲價）且還沒變更便宜就跳過，14 天後重新檢查
        if last and c["price"] >= last["price"] and last.get("date", "") >= (tw_today() - timedelta(days=14)).isoformat():
            continue
        limit_price = c["max_price"] if reason == "threshold" else int(low * (1 - cfg.get("new_low_drop", 0.1)))
        flight = hotel = None
        if c.get("live"):
            flight = {k: c[k] for k in ("fare", "bag", "price", "airline", "dep_time")}
            flight["url"] = c["link"]
        if serp_key and confirmed < cfg["max_confirmations_per_run"] and budget["used"] + 2 <= limit:
            confirmed += 1
            if not flight:
                budget["used"] += 1
                try:
                    flight = serpapi_flight(c, cfg, serp_key)
                except Exception as e:
                    print(f"[警告] SerpApi 機票 {key} 失敗：{e}")
                # 即時價已超過標準就不通知（快取價過期），記下來避免重複查
                if flight and flight["price"] > limit_price:
                    print(f"{key} 即時價 {flight['price']} 已超過 {limit_price}，略過")
                    state[key] = {"price": c["price"], "date": today, "stale": True}
                    continue
            budget["used"] += 1
            try:
                hotel = serpapi_hotel(c, cfg, serp_key)
            except Exception as e:
                print(f"[警告] SerpApi 飯店 {key} 失敗：{e}")
        text, pp = build_message(c, flight, hotel, cfg["adults"], cfg)
        if reason == "low":
            drop = round((1 - pp / low) * 100)
            text = f"📉 創新低！比近 30 天最低 NT${low:,} 再便宜 {drop}%\n" + text
        messages.append(text)
        state[key] = {"price": min(pp, c["price"]), "date": today}
    state["_serpapi"] = budget
    print(f"SerpApi 本月已用約 {budget['used']} / {limit} 次")

    # 1. 每週日晚上摘要
    now = datetime.now(TW_TZ)
    weekly = None
    if now.weekday() == 6 and now.hour >= 18 and state.get("_weekly") != today:
        weekly = weekly_summary(cfg, hist, budget)
        state["_weekly"] = today

    if dry:
        print("\n\n".join(messages) or "今天沒有新的便宜機票")
        if weekly:
            print(weekly)
        print("警報：", alerts)
        return
    month_table = monthly_lows(candidates)
    write_report(cfg, best_all, messages, month_table)
    write_html(cfg, best_all, messages, month_table, hist)
    with open(HISTORY_PATH, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False, indent=1)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    if alerts:
        send_telegram("⚠️ 機票巡邏員警報\n" + "\n".join(alerts))
    if messages:
        body = "🔔 便宜機票巡邏報告\n\n" + "\n\n".join(messages)
        print(body)
        send_telegram(body)
    else:
        print("今天沒有新的便宜機票")
    if weekly:
        send_telegram(weekly)


def main():
    args = sys.argv[1:]
    if "--test" in args:
        send_telegram("✅ 機票巡邏員測試成功！之後有便宜機票會在這裡通知你。")
        print("測試訊息已送出")
        return
    cfg = load_json(CONFIG_PATH, None)
    try:
        run(cfg, "--dry-run" in args)
    except Exception as e:
        # 2. 出錯警報
        try:
            send_telegram(f"⚠️ 機票巡邏員執行失敗\n{type(e).__name__}: {e}\n請到 GitHub Actions 查看紀錄")
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
