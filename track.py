"""快递追踪 (Telegram 控制)。
在 Telegram 里给你的机器人发:
  /track 单号 [备注]    开始追踪        例: /track SPXMY012345678901 买的iPhone
  直接发一个单号         等同于 /track
  /list                 看追踪中的包裹
  /untrack 单号         不再追踪
  /help                 帮助
本脚本由 GitHub Actions 每20分钟运行一次: 读取新消息 -> 逐个查询物流 -> 状态变了就推送，签收后自动停止追踪。
只响应 TG_CHAT 这个聊天里的消息，别人给机器人发消息会被忽略。

调试: python track.py --probe 单号   (只查询并打印抓到的内容，不读 Telegram，不改状态)
"""
import hashlib, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request

import monitor as M
from playwright.sync_api import sync_playwright

STATE_FILE = "tracking.json"
TG_TOKEN, TG_CHAT = M.TELEGRAM_TOKEN, M.TELEGRAM_CHAT
GIVE_UP_DAYS = 5        # 单号追踪了这么多天还从没查到过任何信息 -> 放弃并提醒
MAX_AGE_DAYS = 45       # 追踪满这么多天自动停止
SKIP_HOSTS = ("google", "facebook", "doubleclick", "analytics", "gtag", "hotjar", "sentry", "clarity", "tiktok", "baidu")

# 按单号前缀猜快递公司 -> 官方查询页。猜不出的用 17TRACK 网页版(自动识别快递)。
# 注意: 这些页面格式没有实测过，用 --probe 能看到抓到了什么，不对的话改这里。
CARRIERS = [
    (r"^SPX", "Shopee Express", "https://spx.com.my/track?{n}"),
    (r"^\d{16}$", "DHL eCommerce", "https://www.dhl.com/my-en/home/tracking/tracking-ecommerce.html?tracking-id={n}"),
    (r"^\d{10}$", "DHL Express", "https://www.dhl.com/my-en/home/tracking/tracking-express.html?submit=1&tracking-id={n}"),
    (r"^NV", "Ninja Van", "https://www.ninjavan.co/en-my/tracking?id={n}"),
]
FALLBACK = ("17TRACK 自动识别", "https://t.17track.net/en#nums={n}")


def carrier_for(number):
    for pat, name, url in CARRIERS:
        if re.search(pat, number):
            return name, url.format(n=urllib.parse.quote(number))
    return FALLBACK[0], FALLBACK[1].format(n=urllib.parse.quote(number))


# ---------------- Telegram ----------------
def tg(method, **params):
    data = urllib.parse.urlencode(params).encode()
    r = urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data, timeout=30)
    return json.load(r)


def reply(text):
    try:
        tg("sendMessage", chat_id=TG_CHAT, text=text)
    except Exception as e:
        print("发送失败:", e)


def looks_like_number(s):
    return bool(re.fullmatch(r"[A-Za-z0-9]{8,30}", s)) and bool(re.search(r"\d", s))


def poll_commands(state):
    """读取新消息并更新追踪列表，返回给用户的回复(已发送)。只信任 TG_CHAT。"""
    try:
        res = tg("getUpdates", offset=state.get("offset", 0), timeout=0)
    except Exception as e:
        print("读取Telegram消息失败:", e)
        return
    for u in res.get("result", []):
        state["offset"] = max(state.get("offset", 0), u["update_id"] + 1)
        msg = u.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(TG_CHAT):
            continue
        text = (msg.get("text") or "").strip()
        if not text:
            continue
        parts = text.replace("\u3000", " ").split()
        cmd = parts[0].lower().split("@")[0]
        items = state.setdefault("items", {})
        if cmd in ("/start", "/help"):
            reply("快递追踪用法:\n/track 单号 [备注]  开始追踪\n直接发单号也行\n/list  查看追踪中的包裹\n/untrack 单号  停止追踪\n"
                  "状态变化时我会通知你，签收后自动停止。")
        elif cmd in ("/track", "/add") or looks_like_number(parts[0]):
            args = parts[1:] if cmd in ("/track", "/add") else parts
            if not args or not looks_like_number(args[0]):
                reply("单号格式不对，例: /track SPXMY012345678901 备注")
                continue
            number = args[0].upper()
            label = " ".join(args[1:])[:40]
            if number in items:
                reply(f"{number} 已经在追踪了")
            else:
                items[number] = {"label": label, "carrier": carrier_for(number)[0], "added": time.time(), "found": False,
                                 "sig": "", "raw": "", "status": "", "event": ""}
                reply(f"已加入追踪: {number} {label}\n识别为: {items[number]['carrier']}，马上查一次，之后状态变化会通知你")
        elif cmd == "/list":
            if not items:
                reply("目前没有在追踪的包裹")
            else:
                reply("追踪中:\n" + "\n".join(f"• {n} {v['label']}\n  {v['status'] or '尚无信息'} {v['event'][:60]}" for n, v in items.items()))
        elif cmd == "/untrack":
            n = (parts[1].upper() if len(parts) > 1 else "")
            if items.pop(n, None):
                reply(f"已停止追踪 {n}")
            else:
                reply("没找到这个单号，用 /list 看看")


# ---------------- 抓取 + 解析 ----------------
def fetch_raw(page, number):
    """打开快递公司的查询页，收集页面发出的 JSON 响应和页面文字"""
    name, url = carrier_for(number)
    key = os.environ.get("DHL_API_KEY", "").strip()
    if name.startswith("DHL") and key:   # DHL 官方免费追踪 API（官网页面在云端是空白的）
        api = "https://api-eu.dhl.com/track/shipments?trackingNumber=" + urllib.parse.quote(number)
        try:
            req = urllib.request.Request(api, headers={"DHL-API-Key": key, "Accept": "application/json"})
            body = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            body = "" if e.code == 404 else None
            print("  DHL API", e.code)
            if body is None:
                return {"carrier": name, "url": api, "json": [], "text": "", "error": True}
            return {"carrier": name, "url": api, "json": [], "text": "DHL API: tracking number not found"}
        except Exception as e:
            print("  DHL API 失败:", str(e)[:80])
            return {"carrier": name, "url": api, "json": [], "text": "", "error": True}
        return {"carrier": name, "url": api, "json": [{"url": api, "body": body[:6000]}], "text": ""}
    got = []

    def on_resp(resp):
        try:
            if "json" not in (resp.headers.get("content-type") or "") or any(h in resp.url for h in SKIP_HOSTS):
                return
            body = resp.text()
            if 20 < len(body) < 300000:
                got.append({"url": resp.url[:160], "body": body[:6000]})
        except Exception:
            pass

    page.on("response", on_resp)
    text = ""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(7000)
        text = page.inner_text("body")[:3000]
    except Exception as e:
        print("  打开失败:", url, str(e)[:80])
    page.remove_listener("response", on_resp)
    return {"carrier": name, "url": url, "json": got[:8], "text": text}


def raw_hash(raw):
    blob = json.dumps(raw["json"], sort_keys=True, ensure_ascii=False) + re.sub(r"\s+", " ", raw["text"])
    return hashlib.sha1(blob.encode()).hexdigest()


def ai_parse(number, raw):
    prompt = f"""Below is data captured from a parcel-tracking web page for tracking number {number} (carrier page: {raw['url']}).
It contains JSON responses the page loaded and the visible page text. Extract the CURRENT shipment status.
Answer ONLY with JSON:
{{"found": true/false,  // false if the page says the number is invalid / not found / no information yet
 "status": "delivered|out_for_delivery|in_transit|pending|exception|unknown",
 "latest_event": "the newest event, short, in Chinese (keep place names as written)",
 "time": "time of that newest event as written, or empty",
 "location": "place of that event or empty"}}
Do not invent anything that is not in the data.

JSON responses:
{json.dumps(raw['json'], ensure_ascii=False)[:9000]}

Visible page text:
{raw['text'][:2500]}"""
    out = M._parse_json(M._ai_call(prompt))
    time.sleep(4)
    return out if isinstance(out, dict) else None


def heuristic_parse(raw):
    """没有AI时的粗略解析: 在JSON里找带时间字段的事件列表，取时间最新的一条"""
    events = []

    def walk(o):
        if isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            keys = {k.lower(): k for k in o}
            tk = next((keys[k] for k in keys if k in ("time", "timestamp", "datetime", "date", "update_time", "scantime", "createtime")), None)
            mk = next((keys[k] for k in keys if k in ("message", "description", "desc", "status", "content", "event", "context", "tracking_name")), None)
            if tk and mk and isinstance(o[mk], str):
                events.append((str(o[tk]), o[mk], str(o.get("location", ""))))
            for v in o.values():
                walk(v)

    for j in raw["json"]:
        try:
            walk(json.loads(j["body"]))
        except Exception:
            pass
    if not events:
        return {"found": False, "status": "unknown", "latest_event": "", "time": "", "location": ""}
    t, msg, loc = max(events, key=lambda e: e[0])
    st = "delivered" if re.search(r"deliver(ed)?|签收|已送达|sampai", msg, re.I) and not re.search(r"out for|派送中", msg, re.I) else "in_transit"
    return {"found": True, "status": st, "latest_event": msg[:100], "time": t, "location": loc}


STATUS_ZH = {"delivered": "✅已签收", "out_for_delivery": "🚚派送中", "in_transit": "📦运输中", "pending": "🕓待揽收/信息未更新",
             "exception": "⚠️异常", "unknown": "状态未知"}


def check(page, number, item, use_ai=True):
    raw = fetch_raw(page, number)
    if raw.get("error"):
        return None  # API 临时出错/未配置，下一轮再试
    h = raw_hash(raw)
    if h == item.get("raw") and item.get("found"):
        return None  # 页面内容没变，不重复分析
    parsed = None
    if use_ai and M.AI_PROVIDER:
        try:
            parsed = ai_parse(number, raw)
        except Exception as e:
            print("  AI解析失败，改用粗略解析:", str(e)[:80])
    if parsed is None:
        parsed = heuristic_parse(raw)
    item["raw"] = h
    return parsed


def process(page, state, use_ai=True):
    now = time.time()
    for number in list(state.get("items", {})):
        item = state["items"][number]
        age_days = (now - item["added"]) / 86400
        if age_days > MAX_AGE_DAYS:
            reply(f"📦 {number} {item['label']} 追踪已超过{MAX_AGE_DAYS}天，自动停止。")
            del state["items"][number]
            continue
        print("查询", number, carrier_for(number)[0])
        try:
            p = check(page, number, item, use_ai)
        except Exception as e:
            print("  出错:", str(e)[:100])
            continue
        if p is None:
            continue
        if not p.get("found"):
            if not item.get("found") and age_days > GIVE_UP_DAYS:
                reply(f"📦 {number} {item['label']} 追踪{GIVE_UP_DAYS}天仍查不到任何信息，先停止。单号可能写错或快递公司没识别，"
                      f"可用 /track 重新添加。")
                del state["items"][number]
            continue
        status = p.get("status", "unknown")
        sig = f"{status}|{p.get('latest_event','')}|{p.get('time','')}"
        if sig == item.get("sig"):
            continue
        first = not item.get("found")
        item.update(found=True, sig=sig, status=STATUS_ZH.get(status, status), event=p.get("latest_event", ""))
        loc = f" @ {p['location']}" if p.get("location") else ""
        reply(f"📦 {number} {item['label']}\n{item['carrier']}\n{STATUS_ZH.get(status, status)}\n"
              f"{p.get('latest_event','')}{loc}\n{p.get('time','')}" + ("\n(首次查到)" if first else ""))
        if status == "delivered":
            reply(f"✅ {number} 已签收，停止追踪。")
            del state["items"][number]


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            pass
    return {"offset": 0, "items": {}}


def main():
    if "--probe" in sys.argv:
        number = sys.argv[sys.argv.index("--probe") + 1]
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            page = b.new_context(locale="en-MY").new_page()
            raw = fetch_raw(page, number)
            print("PROBE carrier:", raw["carrier"], "| url:", raw["url"])
            for j in raw["json"]:
                print("PROBE json:", j["url"], "|", j["body"][:500].replace("\n", " "))
            print("PROBE text:", re.sub(r"\s+", " ", raw["text"])[:600])
            print("PROBE heuristic:", heuristic_parse(raw))
            if M.AI_PROVIDER:
                try:
                    print("PROBE ai:", ai_parse(number, raw))
                except Exception as e:
                    print("PROBE ai失败:", e)
            b.close()
        return
    if not (TG_TOKEN and TG_CHAT):
        print("没有设置 TG_TOKEN / TG_CHAT，无法使用快递追踪")
        return
    state = load_state()
    poll_commands(state)
    if state["items"]:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            page = b.new_context(locale="en-MY", viewport={"width": 1280, "height": 900}).new_page()
            process(page, state)
            b.close()
    json.dump(state, open(STATE_FILE, "w"), ensure_ascii=False)
    print("追踪中:", len(state["items"]))


if __name__ == "__main__":
    main()
