"""
三合一捡漏监控: Amazon SG + Shopee MY + Lazada MY
- 本地电脑: 循环运行，Shopee/Lazada 需要先登录一次(HEADLESS=False 弹出浏览器登录)
- GitHub Actions: 设 CI_MODE=1，只跑一轮就退出，建议只开 amazon

环境变量(都可选):
  PLATFORMS  默认 "amazon,shopee,lazada"
  KEYWORDS_HIGH / KEYWORDS_LOW  高单价(手机/游戏机/电器)与低价位品牌货的关键词(具体品牌+型号)
  MAX_RUN_MIN  CI 模式下单次最多跑多少分钟(默认25)，关键词每次随机打乱，轮流覆盖
  BRANDS     品牌白名单，标题必须含其中一个才会被考虑
  DEAL_* / ERROR_*  两档阈值 (MIN_DISCOUNT / MIN_MARKET)；REF_RATIO 原价佐证比例
  TG_TOKEN / TG_CHAT  Telegram 通知
"""
import csv, json, os, re, statistics, time, urllib.error, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

# ================= 配置 =================
CI = os.getenv("CI_MODE") == "1"
PLATFORMS = [p.strip() for p in os.getenv("PLATFORMS", "amazon,lazada,switch,machines,urbanrepublic,senheng,mudah,zalora").split(",") if p.strip()]
AMAZON_DOMAIN = "amazon.sg"       # 价格 S$
SHOPEE_DOMAIN = "shopee.com.my"   # 价格 RM
LAZADA_DOMAIN = "lazada.com.my"   # 价格 RM


def _kw(name, default):
    return [k.strip() for k in os.getenv(name, default).split(",") if k.strip()]


def _f(name, default):
    return float(os.getenv(name, default))


# 只盯高单价品牌货。关键词要具体(品牌+型号)，同一个关键词搜到的才是「同一类商品」，中位价才有意义
# 高单价: 手机 / 游戏机(含掌机) / 电器与数码；低价位: 品牌小件。关键词要具体(品牌+型号)，同关键词搜到的才是「同一类商品」
KEYWORDS_HIGH = _kw("KEYWORDS_HIGH",
    "iphone 17,iphone 16,samsung galaxy s25,samsung galaxy z,xiaomi 15,google pixel,"
    "nintendo switch 2,nintendo switch oled,ps5 slim,playstation portal,xbox series x,steam deck,rog ally,legion go,meta quest,"
    "samsung tv,lg oled,sony bravia,philips air fryer,dyson v15,dyson airwrap,roborock,dreame,"
    "macbook air,ipad,apple watch,airpods pro,sony wh-1000xm5,bose quietcomfort,gopro hero,dji osmo,dji mini")
KEYWORDS_LOW = _kw("KEYWORDS_LOW",
    "anker power bank,anker charger,baseus charger,ugreen charger,xiaomi redmi buds,xiaomi smart band,"
    "jbl go,jbl flip,logitech mouse,logitech keyboard,sandisk ssd,kingston ssd,tp-link router,philips shaver,tefal air fryer")
KEYWORDS_FASHION = _kw("KEYWORDS_FASHION",
    "gucci,prada,louis vuitton,burberry,versace,coach,michael kors,kate spade,tory burch,"
    "ralph lauren,calvin klein,tommy hilfiger,longchamp,furla,nike,adidas,new balance")
TIERS = [{"name": "高单价", "keywords": KEYWORDS_HIGH, "min_market": _f("HIGH_MIN_MARKET", "100"), "kind": "std"},
         {"name": "低价位品牌", "keywords": KEYWORDS_LOW, "min_market": _f("LOW_MIN_MARKET", "20"), "kind": "std"},
         {"name": "品牌服饰", "keywords": KEYWORDS_FASHION, "min_market": _f("FASHION_MIN_PRICE", "100"), "kind": "fashion"}]
# 服饰没有「同款中位价」可比(同一品牌什么价位都有)，改为对比商品自己标注的原价
FASHION_ERROR = _f("FASHION_ERROR_DISCOUNT", "0.85")
FASHION_OFFER = _f("FASHION_OFFER_DISCOUNT", "0.60")
# 有些零售站只卖特定品牌，其余关键词跳过(省时间)
PLATFORM_KW = {
    "switch": r"iphone|ipad|macbook|apple|airpods",
    "machines": r"iphone|ipad|macbook|apple|airpods",
    "urbanrepublic": r"iphone|ipad|macbook|apple|airpods|samsung galaxy|xiaomi|pixel|dji|gopro|sony wh|bose|jbl|anker|baseus|ugreen|redmi|logitech",
}
MAX_RUN_MIN = _f("MAX_RUN_MIN", "25")
# 估价方式: cluster = 取「最多人卖的那个价位」(±10%内聚成一堆，堆里的中位价)；median = 所有同款的中位数
PRICE_BASIS = os.getenv("PRICE_BASIS", "cluster")
# 二手转卖(只对二手站生效): 买入价 <= 常见价*(1-FLIP_MIN_DISCOUNT)才进候选；预计利润和利润率达标才推送
FLIP_MIN_DISCOUNT = _f("FLIP_MIN_DISCOUNT", "0.20")
FLIP_MIN_PROFIT = _f("FLIP_MIN_PROFIT", "80")      # 预计利润至少 RM
FLIP_MIN_MARGIN = _f("FLIP_MIN_MARGIN", "0.25")    # 利润率(利润/买入价)至少
RESALE_FEE = _f("RESALE_FEE_PCT", "3") / 100.0     # 转卖平台/支付手续费
RESALE_COST = _f("RESALE_COST_RM", "15")           # 运费/包装/杂费
AI_WEB = os.getenv("AI_WEB", "1") != "0"           # 让AI联网查官方售价(仅 Gemini，可能受额度限制)
BRANDS = _kw("BRANDS", "apple,iphone,ipad,macbook,airpods,samsung,sony,playstation,nintendo,xbox,microsoft,"
             "dyson,bose,jbl,anker,gopro,dji,canon,nikon,fujifilm,logitech,razer,asus,lenovo,hp,dell,acer,msi,"
             "lg,philips,xiaomi,redmi,poco,huawei,honor,oppo,vivo,realme,google,pixel,garmin,fitbit,steam,valve,panasonic,"
             "sennheiser,beats,marshall,meta,quest,roborock,dreame,ecovacs,daikin,tefal,ninja,delonghi,baseus,ugreen,"
             "sandisk,kingston,tp-link,tplink,hyperx,rog,legion,nespresso,tcl,hisense,"
             "gucci,prada,louis vuitton,burberry,versace,coach,michael kors,kate spade,tory burch,ralph lauren,"
             "calvin klein,tommy hilfiger,longchamp,furla,nike,adidas,new balance")
MIN_MATCH = int(_f("MIN_MATCH", "5"))   # 同款(含关键词+品牌)的商品至少要有这么多个，才算得出可靠的中位价
REF_RATIO = _f("REF_RATIO", "0.5")      # 商品自己的原价必须 >= 市场中位价的这个比例，否则是另一类商品/配件
# 两档(严的在前): 价格错误 / 普通优惠；同一个商品只按最严的一档推送
PROFILES = [
    {"name": "价格错误", "title": "PRICE ERROR", "icon": "🚨",
     "min_discount": _f("ERROR_MIN_DISCOUNT", "0.70"), "abs_low": 0,
     "ref_ratio": REF_RATIO},
    {"name": "普通优惠", "title": "OFFER", "icon": "🔥",
     "min_discount": _f("DEAL_MIN_DISCOUNT", "0.55"), "abs_low": 0,
     "ref_ratio": REF_RATIO},
]
MAX_DETAIL_CHECKS = 10            # 每个平台每个关键词最多进多少个商品页
INTERVAL_MIN = 20                 # 本地循环间隔(分钟)
HEADLESS = True if CI else False
PROFILE_DIR = "./browser_profile" # 本地保存登录状态
TELEGRAM_TOKEN = os.getenv("TG_TOKEN", "")
TELEGRAM_CHAT = os.getenv("TG_CHAT", "")
# 强配件词: 标题出现就当配件(关键词本身含该词则豁免)
ACCESSORY_WORDS = ["lid", "cover", "cap only", "spare", "replacement", "sticker", "strap", "gasket",
                   "ring", "compatible with", "compatible", "refill", "case", "protector", "tempered", "skin",
                   "pouch", "holder", "adapter only", "accessories", "accessory", "mount", "mounting",
                   "bracket", "tripod", "selfie", "housing", "filter", "lens cap", "memory card", "sd card",
                   "microsd", "backpack", "sleeve", "carrying", "grip", "handle", "clamp", "suction",
                   "ear tips", "earpads", "ear pads", "silicone", "keycap", "decal", "wrap",
                   "game", "games", "cartridge", "dlc", "amiibo", "eshop", "gift card", "voucher", "gun",
                   "盖", "配件", "贴纸", "替换", "单拍", "补差", "邮费", "运费", "postage", "shipping fee"]
# 弱配件词: 很多主商品也会带(如"充电宝自带线")，只在标题前6个词里出现才算配件
WEAK_ACCESSORY_WORDS = ["cable", "charger", "adapter", "battery", "batteries", "stand", "band", "clip",
                        "pad", "pads", "tips", "remote", "dock", "bag", "controller", "charging", "kit"]
SEEN_FILE, CSV_FILE, HISTORY_FILE = "seen.json", "deals.csv", "history.json"
ALERT_TTL = float(os.getenv("ALERT_TTL_HOURS", "24")) * 3600  # 同一商品推送后，多久内不再重复推送
CHECK_TTL = 6 * 3600                                         # 检查过但没达标的商品，多久后再复查
# =======================================


def notify(msg):
    print(msg)
    if TELEGRAM_TOKEN and TELEGRAM_CHAT:
        try:
            data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT, "text": msg}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data, timeout=10)
        except Exception as e:
            print("telegram失败:", e)


def find_key(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def to_price(text):
    if not text:
        return None
    m = re.search(r"(\d[\d,]*\.?\d*)", text.replace("\xa0", " "))
    return float(m.group(1).replace(",", "")) if m else None


def is_accessory(name, kw=""):
    """判断标题是不是配件/周边，不是关键词指的主商品。关键词里本来就有的词不算(搜 'phone case' 时 case 不是配件)"""
    n, k = (name or "").lower(), (kw or "").lower()
    n = n.replace("charging case", " ")  # AirPods 自带的充电盒是主商品的一部分，不算配件
    ktoks = re.findall(r"[a-z0-9]+", k)
    # 规则1: "for / compatible with ... <品牌词>" 说明是给该品牌配套的东西
    if ktoks:
        brand = re.escape(ktoks[0])
        if re.search(r"\b(for|fits?|compatible with|suitable for|replacement for|designed for)\s+"
                     r"(?:the\s+|new\s+|all\s+)?(?:\w+\s+){0,2}?" + brand + r"\b", n):
            return True
    # 规则2: 强配件词
    for w in ACCESSORY_WORDS:
        if w in k:
            continue
        if w.isascii():
            if re.search(r"\b" + re.escape(w) + r"\b", n):
                return True
        elif w in n:
            return True
    # 规则3: 弱配件词只看标题前6个词
    head = " ".join(re.findall(r"[a-z0-9]+", n)[:6])
    for w in WEAK_ACCESSORY_WORDS:
        if w not in k and re.search(r"\b" + re.escape(w) + r"\b", head):
            return True
    return False


def _has(tok, text):
    return re.search(r"(?<![a-z0-9])" + re.escape(tok) + r"(?![a-z0-9])", text) is not None


ALIASES = [("playstation 5", "ps5"), ("playstation5", "ps5"), ("ps 5", "ps5"),
           ("wh1000xm", "wh-1000xm"), ("wh 1000xm", "wh-1000xm"), ("nintendo switch2", "nintendo switch 2"),
           ("galaxy z flip", "galaxy z flip"), ("macbook-air", "macbook air")]


def norm_title(name):
    n = (name or "").lower()
    for a, b in ALIASES:
        n = n.replace(a, b)
    return n


def relevant(name, kw):
    """标题必须完整包含关键词里的每个词(按词匹配，'iphone 16' 不会匹配 'iphone 160')；认常见别名(PlayStation 5=PS5)"""
    n = norm_title(name)
    return all(_has(t, n) for t in re.findall(r"[a-z0-9]+", kw.lower()))


def brand_ok(name):
    """标题必须含白名单里的大品牌，杂牌直接不看"""
    n = (name or "").lower()
    return any(_has(b, n) for b in BRANDS)


def capture(page, url, pattern, wait_ms=5000, scroll=True):
    got = []

    def on_resp(resp):
        if pattern in resp.url:
            try:
                got.append(resp.json())
            except Exception:
                pass

    page.on("response", on_resp)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(wait_ms)
        if scroll:
            for _ in range(3):
                page.mouse.wheel(0, 2500)
                page.wait_for_timeout(1200)
    except Exception as e:
        print("打开失败:", url, e)
    page.remove_listener("response", on_resp)
    return got


def amazon_captcha(page):
    try:
        html = page.content().lower()
        return "enter the characters you see below" in html or "/captcha/" in html
    except Exception:
        return False


def amazon_goto(page, url):
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
    except Exception as e:
        print("打开失败:", url, e)
        return False
    if amazon_captcha(page):
        if CI:
            print("Amazon 验证码，本轮跳过")
            return False
        notify("⚠️ Amazon 出现验证码，请在浏览器里手动通过(最多等5分钟)")
        for _ in range(60):
            time.sleep(5)
            if not amazon_captcha(page):
                return True
        return False
    return True


# ---------------- Amazon ----------------
def amazon_search_page(page, kw, sort=None, extra=False):
    url = f"https://www.{AMAZON_DOMAIN}/s?k={urllib.parse.quote(kw)}"
    if sort:
        url += f"&s={sort}"
    if not amazon_goto(page, url):
        return []
    items = []
    for card in page.query_selector_all('div[data-component-type="s-search-result"]'):
        asin = card.get_attribute("data-asin")
        price_el = card.query_selector(".a-price:not(.a-text-price) .a-offscreen")
        price = to_price(price_el.inner_text() if price_el else "")
        if not asin or price is None:
            continue
        t = card.query_selector("h2")
        was_el = card.query_selector(".a-price.a-text-price .a-offscreen")
        items.append({"id": f"az{asin}", "name": t.inner_text().strip() if t else "",
                      "list_price": price, "was": to_price(was_el.inner_text() if was_el else ""),
                      "url": f"https://www.{AMAZON_DOMAIN}/dp/{asin}", "asin": asin, "platform": "Amazon SG",
                      "extra": extra})
    return items


def amazon_search(page, kw):
    """先按相关度搜(用来算市场中位价)，再按价格从低到高搜(只作候选，专门捞价格错误)"""
    items = amazon_search_page(page, kw)
    seen_ids = {i["id"] for i in items}
    for it in amazon_search_page(page, kw, sort="price-asc-rank", extra=True):
        if it["id"] not in seen_ids:
            items.append(it)
            seen_ids.add(it["id"])
    return items


def amazon_detail(page, item):
    """返回 (价格, 备注)"""
    if not amazon_goto(page, item["url"]):
        return None, "验证码/打开失败"
    txt = page.inner_text("body").lower()
    if "currently unavailable" in txt or "no featured offers" in txt:
        return None, "无库存/无buy box"
    el = (page.query_selector("#corePrice_feature_div .a-price .a-offscreen")
          or page.query_selector("#corePriceDisplay_desktop_feature_div .a-price .a-offscreen")
          or page.query_selector("#price_inside_buybox"))
    price = to_price(el.inner_text() if el else "")
    if price is None:
        return None, "读不到价格"
    notes = []
    t = page.query_selector("#productTitle")
    if is_accessory(t.inner_text() if t else item["name"], item.get("kw", "")):
        notes.append("疑似配件")
    seller = page.query_selector("#merchantInfoFeature_feature_div, #merchant-info")
    if seller:
        notes.append("卖家: " + seller.inner_text().strip().replace("\n", " ")[:80])
    if page.query_selector("#twister, #variation_size_name, #variation_color_name"):
        notes.append("有多个规格，请确认所选规格价格")
    cart = f"https://www.{AMAZON_DOMAIN}/gp/aws/cart/add.html?ASIN.1={item['asin']}&Quantity.1=1"
    notes.append(f"加购: {cart}")
    return price, "；".join(notes)


# ---------------- Shopee ----------------
def shopee_search(page, kw):
    url = f"https://{SHOPEE_DOMAIN}/search?keyword={urllib.parse.quote(kw)}&sortBy=relevancy"
    items = []
    for js in capture(page, url, "search_items"):
        for it in (js.get("items") or find_key(js, "items") or []):
            b = it.get("item_basic", it)
            if not b.get("itemid"):
                continue
            items.append({"id": f"sp{b['shopid']}_{b['itemid']}", "name": b.get("name", ""),
                          "list_price": (b.get("price_min") or b.get("price") or 0) / 100000,
                          "was": ((b.get("price_max_before_discount") or b.get("price_before_discount") or 0) / 100000) or None,
                          "url": f"https://{SHOPEE_DOMAIN}/product/{b['shopid']}/{b['itemid']}",
                          "platform": "Shopee MY"})
    return items


def models_real_price(models):
    """多规格商品无法确定你会买哪一个规格，所以按「最贵的在售主商品规格」来判断:
    只有连最贵的规格都明显低于同款市场价，才算优惠/错价；只有某个规格便宜的一律不推。
    返回 (用于判断的价格, 备注)。售罄规格不算能买，但用来判断这个链接的主商品价格水平。"""
    valid = [m for m in models if m["price"] is not None and m["price"] > 0]
    if not valid:
        return None, "无规格数据"
    in_stock = [m for m in valid if m["stock"] > 0]
    if not in_stock:
        return None, "全部规格售罄"
    main = [m for m in in_stock if not is_accessory(m["name"])]
    if not main:
        return None, "在售规格均疑似配件"
    ref_max = max(m["price"] for m in valid)  # 含售罄规格
    lo, hi = min(m["price"] for m in main), max(m["price"] for m in main)
    if len(valid) >= 2 and lo < ref_max / 3:
        return None, "规格混合(价差>3倍，疑似含配件/不同商品)，已跳过"
    if len(main) == 1:
        return hi, ""
    return hi, f"共{len(main)}个在售规格，价格 {lo:.0f}–{hi:.0f}，按最贵规格判断(无论选哪个都不贵于此)"


def shopee_detail(page, item):
    for js in capture(page, item["url"], "pdp/get_pc", wait_ms=4500, scroll=False):
        models = find_key(js, "models")
        if models:
            return models_real_price([{"name": m.get("name", ""), "price": (m.get("price") or 0) / 100000,
                                       "stock": m.get("stock", 0) or m.get("normal_stock", 0) or 0}
                                      for m in models])
        price = find_key(js, "price")
        if price is not None:
            return price / 100000, ""
    return None, "读不到详情"


# ---------------- Lazada ----------------
def lazada_search(page, kw):
    url = f"https://www.{LAZADA_DOMAIN}/catalog/?ajax=true&q={urllib.parse.quote(kw)}"
    items = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        data = json.loads(page.inner_text("body"))
    except Exception as e:
        print("Lazada搜索失败(可能触发验证码):", e)
        return items
    for it in (data.get("mods", {}).get("listItems") or []):
        try:
            link = it["itemUrl"]
            items.append({"id": f"lz{it.get('itemId') or link}", "name": it.get("name", ""),
                          "list_price": float(it.get("price") or 0), "was": to_price(str(it.get("originalPrice") or "")),
                          "url": ("https:" + link) if link.startswith("//") else link,
                          "platform": "Lazada MY"})
        except Exception:
            continue
    return items


def sale_price(pr):
    """Lazada sku 的 price 字段: 优先 salePrice(售价)；取不到就取里面所有数值的最小值(售价 <= 原价)"""
    if not isinstance(pr, dict):
        return None
    sp = pr.get("salePrice")
    if isinstance(sp, dict):
        v = sp.get("value")
        if v is None:
            v = to_price(str(sp.get("text") or ""))
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    vals = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "value":
                    try:
                        vals.append(float(v))
                    except (TypeError, ValueError):
                        pass
                else:
                    walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(pr)
    return min(vals) if vals else None


def lazada_detail(page, item):
    try:
        page.goto(item["url"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)
        skus = find_key(page.evaluate("window.__moduleData__"), "skuInfos") or {}
        out = []
        for sid, s in skus.items():
            if sid == "0" and len(skus) > 1:
                continue
            out.append({"name": s.get("skuName") or s.get("name") or "",
                        "price": sale_price(s.get("price")),
                        "stock": s.get("stock") if s.get("stock") is not None else 1})
        return models_real_price(out)
    except Exception as e:
        return None, f"详情失败: {e}"


# ================= 马来西亚零售站 / 二手 / 服饰 =================
RETAIL = {
    "switch": {"label": "Switch MY", "url": "https://shop.switch.com.my/search?q={q}", "base": "https://shop.switch.com.my",
               "link": "a[href*='/products/']", "shopify": True},
    "machines": {"label": "Machines MY", "url": "https://www.machines.com.my/search?q={q}", "base": "https://www.machines.com.my",
                 "link": "a[href*='/products/']", "shopify": True},
    "urbanrepublic": {"label": "Urban Republic MY", "url": "https://shop.urbanrepublic.com.my/search?q={q}",
                      "base": "https://shop.urbanrepublic.com.my", "link": "a[href*='/products/']", "shopify": True},
    "senheng": {"label": "Senheng MY", "url": "https://www.senheng.com.my/?s={q}&post_type=product",
                "base": "https://www.senheng.com.my", "link": "a.product-image-link"},
    "mudah": {"label": "Mudah MY(二手)", "url": "https://www.mudah.my/malaysia/all?q={q}", "base": "https://www.mudah.my",
              "link": "a[href*='.htm']", "used": True},
    "zalora": {"label": "Zalora MY", "url": "https://www.zalora.com.my/c?q={q}", "base": "https://www.zalora.com.my",
               "link": "a[data-test-id='productLink']", "fashion": True},
}

CARD_JS = """(sel) => {
  const out = []; const seen = new Set();
  for (const a of document.querySelectorAll(sel)) {
    const href = a.getAttribute('href') || '';
    if (!href || href === '#') continue;
    let el = a;
    for (let i = 0; i < 6 && el.parentElement; i++) {
      const p = el.parentElement;
      const hs = new Set([...p.querySelectorAll(sel)].map(x => (x.getAttribute('href') || '').split('?')[0]));
      if (hs.size > 1) break; el = p;
    }
    const key = href.split('?')[0]; if (seen.has(key)) continue; seen.add(key);
    const img = el.querySelector('img');
    out.push({href: href, text: (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 500),
              alt: img ? (img.getAttribute('alt') || '') : '', title: a.getAttribute('title') || a.getAttribute('aria-label') || ''});
  }
  return out;
}"""

_NOISE_PRICE = [r"(?:up\s+to\s+|save\s+)?RM\s?[\d,.]+\s*off",                       # 'Up to RM850 off'
                r"(?:or\s+)?RM\s?[\d,.]+\s*(?:/\s*mo\.?|per\s+month|a\s+month|x\s*\d+|for\s+\d+\s*(?:mo\w*|months?))",  # 分期
                r"(?:free\s+gift|worth|bonus|cashback|rebate|voucher)[^R]{0,20}RM\s?[\d,.]+"]
_NOISE_NAME = [r"\b(?:Sale|Regular)\s+price\b",
               r"\b(?:SALE|AD|NEW|HOT|FEATURED|Sold\s+Out|Find\s+Similar|Shop\s+models|Quick\s+view|Add\s+to\s+cart)\b",
               r"\b\d\.\d\b", r"\d+\s*%\s*off", r"No\s+min\.?\s+spend\.?", r"\bFrom\b", r"\bFree\s+gift\b",
               r"\*?T&C[^.]*\.?", r"Min\.\s+spend\s+required\.?", r"Free\s+shipping"]
_AMT = r"RM\s?(\d[\d,]*(?:\.\d{1,2})?)"


def _num(x):
    try:
        return float(x.replace(",", ""))
    except Exception:
        return None


def parse_card(text):
    """从卡片文字里取 (现价, 原价)。先去掉分期/省多少/赠品这类干扰金额。
    区间价(RM a – RM b)取最贵；Sale/Regular 写明的按字面；其余取前两个金额，较低的是现价、较高的是原价。"""
    t = " " + (text or "") + " "
    for p in _NOISE_PRICE:
        t = re.sub(p, " ", t, flags=re.I)
    m = re.search(_AMT + r"\s*[–—-]\s*" + _AMT, t, re.I)
    if m:
        return max(_num(m.group(1)), _num(m.group(2))), None
    low = t.lower()
    if "sale price" in low and "regular price" in low:
        sp = re.search(r"sale\s+price[^R]*" + _AMT, t, re.I)
        rp = re.search(r"regular\s+price[^R]*" + _AMT, t, re.I)
        if sp:
            return _num(sp.group(1)), (_num(rp.group(1)) if rp else None)
    amts = [_num(x) for x in re.findall(_AMT, t, re.I)]
    amts = [a for a in amts if a]
    if not amts:
        return None, None
    if len(amts) >= 2 and amts[0] != amts[1] and max(amts[:2]) <= 10 * min(amts[:2]):
        return min(amts[:2]), max(amts[:2])
    return amts[0], None


def card_name(text, alt="", title=""):
    t = " " + (text or "") + " "
    for p in _NOISE_PRICE:
        t = re.sub(p, " ", t, flags=re.I)
    ms = list(re.finditer(_AMT, t, re.I))
    pre = t[:ms[0].start()] if ms else t
    tail = t[ms[-1].end():] if ms else ""
    def clean(x):
        for p in _NOISE_NAME:
            x = re.sub(p, " ", x, flags=re.I)
        return re.sub(r"[\s\-–—|]+", " ", x).strip(" -–—|")
    pre, tail = clean(pre), clean(tail)
    for cand in (pre, tail, (title or "").strip(), re.sub(r"^feature ad\s+", "", alt or "", flags=re.I).strip()):
        if len(cand) >= 4:
            return cand[:140]
    return ""


def retail_search(page, site, kw):
    cfg = RETAIL[site]
    url = cfg["url"].format(q=urllib.parse.quote_plus(kw))
    items = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(4500)
        for _ in range(3):
            page.mouse.wheel(0, 2500)
            page.wait_for_timeout(900)
        cards = page.evaluate(CARD_JS, cfg["link"])
    except Exception as e:
        print(f"[{site}] 搜索页打开失败:", str(e)[:100])
        return items
    for c in cards:
        price, was = parse_card(c["text"])
        name = card_name(c["text"], c.get("alt", ""), c.get("title", ""))
        if not price or not name:
            continue
        href = c["href"]
        full = href if href.startswith("http") else cfg["base"] + (href if href.startswith("/") else "/" + href)
        clean_url = full.split("?")[0].split("#")[0] if (cfg.get("shopify") or "senheng" in site) else full
        items.append({"id": f"{site}:{clean_url}", "name": name, "list_price": price, "was": was,
                      "url": clean_url, "platform": cfg["label"], "site": site})
    if items:
        s0 = items[0]
        print(f"[{site}] '{kw}' 解析到 {len(items)} 个商品，例: {s0['name'][:40]} | {s0['list_price']} | 原价 {s0['was']}")
    else:
        print(f"[{site}] '{kw}' 没解析到商品(页面结构可能变了或被拦)")
    return items


def retail_detail(page, item):
    """Shopify 站点读 /products/xxx.js 拿所有规格的价格(分)，按最贵在售规格判断；其余站点用搜索卡片价"""
    cfg = RETAIL[item["site"]]
    if not cfg.get("shopify"):
        return item["list_price"], ""
    try:
        data = page.evaluate("async (u) => { const r = await fetch(u); if (!r.ok) return null; return await r.json(); }",
                             item["url"] + ".js")
    except Exception as e:
        data = None
    if not data or not data.get("variants"):
        return item["list_price"], "未能读取规格，按搜索页价格"
    models = [{"name": v.get("title") or "", "price": (v.get("price") or 0) / 100.0,
               "stock": 1 if v.get("available", True) else 0} for v in data["variants"]]
    comp = [(v.get("compare_at_price") or 0) / 100.0 for v in data["variants"] if v.get("compare_at_price")]
    if comp and not item.get("was"):
        item["was"] = max(comp)
    return models_real_price(models)


def _retail_pair(site):
    return (lambda page, kw, _s=site: retail_search(page, _s, kw)), retail_detail


ADAPTERS = {"amazon": (amazon_search, amazon_detail),
            "shopee": (shopee_search, shopee_detail),
            "lazada": (lazada_search, lazada_detail)}
for _site in RETAIL:
    ADAPTERS[_site] = _retail_pair(_site)


# ---------------- 主流程 ----------------
def load_seen():
    """seen: {商品id: {"t": 时间戳, "a": 是否已推送}}"""
    if not os.path.exists(SEEN_FILE):
        return {}
    data = json.load(open(SEEN_FILE))
    if isinstance(data, list):  # 兼容旧格式
        return {i: {"t": time.time(), "a": False} for i in data}
    return data


def is_seen(seen, item_id):
    e = seen.get(item_id)
    if not e:
        return False
    return time.time() - e["t"] < (ALERT_TTL if e["a"] else CHECK_TTL)


def mark(seen, item_id, alerted):
    seen[item_id] = {"t": time.time(), "a": alerted}


def save_seen(seen):
    cutoff = time.time() - max(ALERT_TTL, CHECK_TTL) * 2
    for k in [k for k, e in seen.items() if e["t"] < cutoff]:
        del seen[k]
    json.dump(seen, open(SEEN_FILE, "w"))


HISTORY = {}  # {商品id: {"min": 最低价, "min_t": 时间, "first": 首次记录时间, "last": 最近记录时间, "n": 记录次数}}


def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            return json.load(open(HISTORY_FILE))
        except Exception:
            return {}
    return {}


def record_price(item_id, price):
    if price is None or price < 0:
        return
    now = time.time()
    e = HISTORY.get(item_id)
    if not e:
        HISTORY[item_id] = {"min": price, "min_t": now, "first": now, "last": now, "n": 1}
        return
    e["n"] += 1
    e["last"] = now
    if price < e["min"]:
        e["min"], e["min_t"] = price, now


def save_history():
    cutoff = time.time() - 60 * 86400  # 60天没出现过的商品清掉
    for k in [k for k, e in HISTORY.items() if e["last"] < cutoff]:
        del HISTORY[k]
    json.dump(HISTORY, open(HISTORY_FILE, "w"))


def history_line(info, price):
    """info 是本轮扫描前的历史快照"""
    if not info:
        return "历史最低: 首次记录，暂无历史"
    days = int((time.time() - info["first"]) / 86400)
    txt = f"历史最低(自记录{days}天/{info['n']}次): {info['min']:.2f}"
    if price < info["min"]:
        txt += " ← 🆕这次是新低"
    return txt


def save_deal(row):
    if CI:
        return
    new = not os.path.exists(CSV_FILE)
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "platform", "name", "price", "market_median", "discount", "note", "url"])
        w.writerow(row)


def ref_check(item, market, cfg):
    """商品自己的原价应该接近市场水平；原价本身就远低于市场中位价 = 另一类商品/配件，不是错价"""
    ratio = cfg.get("ref_ratio", 0)
    if not ratio:
        return True, ""
    was = item.get("was")
    if not was:
        return True, "无原价佐证，请人工确认"
    if was < market * ratio:
        return False, f"原价{was:.0f}远低于市场中位价{market:.0f}，属另一类商品/配件"
    return True, ""


def classify(price, market):
    """按最严的一档归类；都不满足返回 (None, 折扣)"""
    disc = 1 - price / market
    for cfg in PROFILES:
        if disc >= cfg["min_discount"] or (cfg["abs_low"] and price <= cfg["abs_low"]):
            return cfg, disc
    return None, disc


# ================= AI 核验 (可选: 配了 API key 才启用) =================
AI_PROVIDER = "gemini" if os.getenv("GEMINI_API_KEY") else ("anthropic" if os.getenv("ANTHROPIC_API_KEY") else "")
AI_MODEL = os.getenv("AI_MODEL", "gemini-flash-lite-latest" if AI_PROVIDER == "gemini" else "claude-haiku-5-5")
AI_MAX_CALLS = int(_f("AI_MAX_CALLS", "20"))   # 每次运行最多核验多少个(控制额度)
AI_CACHE_FILE = "ai_cache.json"
AI_CACHE = {}
_ai_calls = 0


def load_ai_cache():
    if os.path.exists(AI_CACHE_FILE):
        try:
            AI_CACHE.update(json.load(open(AI_CACHE_FILE)))
        except Exception:
            pass


def save_ai_cache():
    cutoff = time.time() - 2 * 86400
    for k in [k for k, v in AI_CACHE.items() if v["t"] < cutoff]:
        del AI_CACHE[k]
    json.dump(AI_CACHE, open(AI_CACHE_FILE, "w"), ensure_ascii=False)


def _ai_call(prompt):
    """调用大模型，返回文本。Gemini(有免费额度) 或 Anthropic。"""
    if AI_PROVIDER == "gemini":
        body = {"contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{AI_MODEL}:generateContent",
            json.dumps(body).encode(), {"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
        data = json.load(urllib.request.urlopen(req, timeout=60))
        return data["candidates"][0]["content"]["parts"][0]["text"]
    body = {"model": AI_MODEL, "max_tokens": 700, "temperature": 0, "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                                  "anthropic-version": "2023-06-01"})
    data = json.load(urllib.request.urlopen(req, timeout=60))
    return data["content"][0]["text"]


def _parse_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0)) if m else None


def ai_prompt(item, price, refs):
    lines = "\n".join(f"{i}: {r['name'][:90]} — RM{r['list_price']:.0f}" for i, r in enumerate(refs))
    return f"""You verify price alerts for an online-shopping deal monitor in Malaysia. Be strict and literal; never guess.
Candidate listing: "{item['name'][:160]}" — RM{price:.2f} on {item['platform']}.
Reference listings from the same search (index: title — price):
{lines}

Answer ONLY with JSON:
{{"is_main_product": true/false,   // false if accessory, case, part, dummy/fake/replica/display model, broken/for parts (e.g. Malay "rosak"), rental ("sewa"), iCloud/Google/network locked or IMEI blacklisted, deposit/booking-only listing, bundle sold without the main item, or the title doesn't clearly name the real product
 "problem": "none|accessory|dummy_or_fake|broken_or_parts|rental|locked_or_blacklisted|deposit_only|unclear",
 "condition": "new|used|refurbished|unknown",
 "model": "brand + exact model + key spec (storage/size/wattage/generation)",
 "same_model_indices": [indices of reference listings that are the EXACT same model AND same key spec AND same condition as the candidate],
 "typical_price_rm": number or null,   // your rough guess of the usual Malaysian price for this exact item; may be wrong
 "reason": "one short sentence in Chinese"}}"""


def ai_verify(item, price, core, cfg_min_discount):
    """返回 None(没启用) / {"ok","why","market","n","model","typ","cond"} / {"error":...}"""
    global _ai_calls
    if not AI_PROVIDER:
        return None
    key = item["id"]
    c = AI_CACHE.get(key)
    if c and abs(c["price"] - price) < 0.5 and time.time() - c["t"] < 86400:
        return c["res"]
    if _ai_calls >= AI_MAX_CALLS:
        return {"error": "本次运行AI核验额度用完"}
    refs = [r for r in core if r["id"] != key]
    toks = lambda x: set(re.findall(r"[a-z0-9]+", norm_title(x)))
    mine = toks(item["name"])
    # 按标题相似度挑最像的40个(同型号的才会排在前面)，让AI更容易凑够同款
    refs.sort(key=lambda r: (-len(mine & toks(r["name"])) / max(1, len(mine | toks(r["name"]))), r["list_price"]))
    refs = refs[:40]
    _ai_calls += 1
    try:
        for attempt in (1, 2):
            try:
                reply = _ai_call(ai_prompt(item, price, refs))
                break
            except urllib.error.HTTPError as e:
                if attempt == 2 or e.code not in (429, 500, 502, 503, 504):
                    raise
                time.sleep(8)
        out = _parse_json(reply)
        time.sleep(4)  # 免费额度有每分钟次数限制
        if not isinstance(out, dict):
            raise ValueError("返回不是JSON")
        idx = [i for i in out.get("same_model_indices", []) if isinstance(i, int) and 0 <= i < len(refs)]
        prices = sorted(refs[i]["list_price"] for i in idx)
        res = {"model": str(out.get("model", ""))[:80], "cond": out.get("condition", "unknown"),
               "typ": out.get("typical_price_rm"), "n": len(prices), "market": None, "ok": False,
               "why": str(out.get("reason", ""))[:80]}
        if not out.get("is_main_product", False):
            res["why"] = f"AI判定非主商品({out.get('problem', '')}): {res['why']}"
        elif len(prices) < 3:
            res["why"] = f"AI找到的同型号同规格参照不足3个({len(prices)}个)，无法可靠比价"
        else:
            cp, share, ncl = market_price(prices)
            res.update(market=cp, share=share, ncl=ncl)
            if ncl < 3 or share < 0.4:
                res["why"] = f"同款价格太分散(最常见价位RM{cp:.0f}只占{share:.0%}/{ncl}个)，无法可靠估价"
            else:
                res["ok"] = (1 - price / cp) >= cfg_min_discount
                if not res["ok"]:
                    res["why"] = f"按AI确认的同款常见价{cp:.0f}，折扣不够"
    except Exception as e:
        return {"error": f"AI核验失败: {str(e)[:80]}"}
    AI_CACHE[key] = {"t": time.time(), "price": price, "res": res}
    return res


def consensus_price(prices, tol=0.10):
    """最多人卖的价位: 以每个价格为中心看 ±tol 范围内有多少个，取最多的那一堆(并列取低价那堆，保守)，堆里的中位价。
    例: 100个同款里80个在80元上下、20个在100元 -> 80。返回 (价格, 该堆占比, 该堆个数)"""
    ps = sorted(p for p in prices if p and p > 0)
    if not ps:
        return None, 0.0, 0
    best = None
    for c in ps:
        members = [p for p in ps if c * (1 - tol) <= p <= c * (1 + tol)]
        key = (len(members), -c)
        if best is None or key > best[0]:
            best = (key, members)
    mem = best[1]
    return statistics.median(mem), len(mem) / len(ps), len(mem)


def market_price(prices):
    if PRICE_BASIS == "median":
        ps = [p for p in prices if p > 0]
        return statistics.median(ps), 1.0, len(ps)
    return consensus_price(prices)


def flip_calc(buy, resale, official):
    """返回 (预计转卖价, 预计利润, 利润率, 备注)。官方价可信时(不低于常见价的一半)，二手转卖价最多按官方价的90%算"""
    note = ""
    if official and official >= resale * 0.5:
        cap = official * 0.9
        if resale > cap:
            resale, note = cap, f"二手常见价高于官方价的9成，转卖价按官方价9成RM{cap:.0f}保守估算"
    elif official:
        note = f"AI查到的官方价RM{official:.0f}明显低于二手常见价，可能查错，未采用"
    profit = resale * (1 - RESALE_FEE) - RESALE_COST - buy
    return resale, profit, (profit / buy if buy else 0), note


def official_price(model):
    """让AI联网(Google Search grounding)查这个型号在马来西亚的官方售价。返回 (价格RM或None, 来源链接, 备注)。
    只有 Gemini 支持；失败返回 (None,'','')；结果缓存7天"""
    global _ai_calls
    if not (AI_PROVIDER == "gemini" and AI_WEB and model):
        return None, "", ""
    key = "official:" + model.lower()
    c = AI_CACHE.get(key)
    if c and time.time() - c["t"] < 7 * 86400:
        return c["res"]
    if _ai_calls >= AI_MAX_CALLS:
        return None, "", ""
    _ai_calls += 1
    prompt = (f"Use web search. Find the official retail (launch/list) price in Malaysian Ringgit (RM) of this exact product: {model}. "
              "Prefer the brand's official Malaysian website or a major authorized Malaysian retailer. If it is not sold officially in Malaysia, "
              "convert nothing: return null. Reply ONLY with JSON: "
              '{"official_price_rm": number or null, "source_url": "url or empty", "note": "short note in Chinese"}')
    try:
        body = {"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
                "generationConfig": {"temperature": 0}}
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{AI_MODEL}:generateContent",
            json.dumps(body).encode(), {"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
        data = json.load(urllib.request.urlopen(req, timeout=90))
        cand = data["candidates"][0]
        text = "".join(p.get("text", "") for p in cand["content"]["parts"])
        out = _parse_json(text) or {}
        src = out.get("source_url") or ""
        if not src:
            chunks = (cand.get("groundingMetadata") or {}).get("groundingChunks") or []
            src = next((c2["web"]["uri"] for c2 in chunks if c2.get("web", {}).get("uri")), "")
        price = out.get("official_price_rm")
        res = (float(price) if isinstance(price, (int, float)) and price > 0 else None, src, str(out.get("note", ""))[:60])
        time.sleep(4)
    except Exception as e:
        print("  官方价查询失败:", str(e)[:80])
        return None, "", ""
    AI_CACHE[key] = {"t": time.time(), "res": list(res), "price": 0}
    return res


def flip_alert(it, price, market, share, ncl, core, note, prior, seen, kw):
    """二手转卖: 买入价明显低于同款最常见价 -> 算预计利润。返回是否已推送"""
    disc = 1 - price / market
    if disc < FLIP_MIN_DISCOUNT:
        return False
    model = kw
    ai = ai_verify(it, price, core, FLIP_MIN_DISCOUNT)
    if ai is not None:
        if "error" in ai:
            print("  AI不可用，先不推，下一轮重试:", it["name"][:36], "-", ai["error"])
            seen.pop(it["id"], None)
            return False
        elif not ai["ok"]:
            print("  AI否决:", it["name"][:40], "-", ai["why"])
            return False
        else:
            market, share, ncl, model = ai["market"], ai["share"], ai["ncl"], ai["model"] or kw
            disc = 1 - price / market
            note = (note + "; " if note else "") + f"AI核验✅ {ai['model']} | {ai['cond']}"
    else:
        note = (note + "; " if note else "") + "未经AI核验(没配API key)，型号可能对不上"
    official, src, onote = official_price(model) if ai and "error" not in ai else (None, "", "")
    resale, profit, margin, cap_note = flip_calc(price, market, official)
    if profit < FLIP_MIN_PROFIT or margin < FLIP_MIN_MARGIN:
        print(f"  利润不够: {it['name'][:36]} 买{price:.0f} 预计利润{profit:.0f}({margin:.0%})")
        return False
    if disc >= 0.70:
        note = (note + "; " if note else "") + "低得异常，疑似占位价/骗局/故障机，务必当面验货"
    off = f"官方售价(AI联网查): RM{official:.0f}  来源: {src or '无'}" if official else "官方售价: 未查到(没启用联网或查询失败)"
    if cap_note:
        note = (note + "; " if note else "") + cap_note
    notify(f"💰 FLIP | {it['platform']}\n{it['name'][:80]}\n"
           f"买入 RM{price:.0f} | 同款二手最常见价 RM{market:.0f}（{ncl}个集中在此价位，占同款{share:.0%}）\n"
           f"{off}\n"
           f"预计转卖 RM{resale:.0f}，扣手续费{RESALE_FEE:.0%}和杂费RM{RESALE_COST:.0f}后，预计利润 RM{profit:.0f}（{margin:.0%}）\n"
           f"{history_line(prior.get(it['id']), price)}\n{note}\n{it['url']}")
    mark(seen, it["id"], True)
    save_deal([time.strftime("%F %T"), it["platform"], it["name"], round(price, 2), round(market, 2),
               f"利润{profit:.0f}", note, it["url"]])
    return True


def scan(page, platform, kw, seen, min_market):
    used = RETAIL.get(platform, {}).get('used', False)
    search, detail = ADAPTERS[platform]
    items = [i for i in search(page, kw) if i["list_price"] is not None]
    prior = {i["id"]: dict(HISTORY[i["id"]]) for i in items if i["id"] in HISTORY}  # 本轮前的历史快照
    if platform == "amazon":  # Amazon 搜索页价格可靠，全部记录；Shopee/Lazada 只记录进详情页核实过的价格
        for i in items:
            record_price(i["id"], i["list_price"])
    # 「同款」= 标题含完整关键词 + 大品牌 + 不是配件；中位价只用同款算(排序价格最低的额外结果不参与)
    same = [i for i in items if relevant(i["name"], kw) and brand_ok(i["name"])
            and not is_accessory(i["name"], kw)]
    core = [i for i in same if not i.get("extra") and i["list_price"] > 0]
    if len(core) < MIN_MATCH:
        print(f"[{platform}] '{kw}' 同款品牌商品太少({len(core)}/{MIN_MATCH})，无法可靠比价，跳过")
        return
    market, share, ncl = market_price([i["list_price"] for i in core])
    loosest = PROFILES[-1]
    for cfg in PROFILES:
        if cfg["min_discount"] < loosest["min_discount"]:
            loosest = cfg
    if market < min_market:
        print(f"[{platform}] '{kw}' 同款常见价 {market:.2f} 太低，跳过")
        return
    base_note = "" if share >= 0.5 else f"同款价格较分散(最常见价位只占{share:.0%})"
    cands = []
    for i in same:
        if is_seen(seen, i["id"]):
            continue
        if used:  # 二手: 只看价格比常见价低多少，没有「原价」可比
            if i["list_price"] <= market * (1 - FLIP_MIN_DISCOUNT):
                cands.append(i)
            continue
        if not ref_check(i, market, loosest)[0]:
            continue
        shown = (1 - i["list_price"] / i["was"]) if i.get("was") else 0
        if i["list_price"] <= market * (1 - loosest["min_discount"]) or shown >= loosest["min_discount"]:
            cands.append(i)
    cands.sort(key=lambda i: i["list_price"] - market)  # 省得最多(绝对金额)的先核验，便宜的杂物排后面
    print(f"[{platform}] '{kw}' 同款{len(core)}个，常见价 {market:.2f}(占{share:.0%})，候选 {len(cands)} 个")
    for it in cands[:MAX_DETAIL_CHECKS]:
        it["kw"] = kw
        price, note = detail(page, it)
        mark(seen, it["id"], False)
        if price is None:
            print("  跳过:", it["name"][:40], "-", note)
            continue
        if used and price <= max(10, 0.03 * market):
            print("  跳过(二手占位价):", it["name"][:40], price)
            continue
        if base_note:
            note = (note + "; " if note else "") + base_note
        if it["id"] not in prior and it["id"] in HISTORY and platform != "amazon":
            prior[it["id"]] = dict(HISTORY[it["id"]])
        record_price(it["id"], price)
        if used:
            note = (note + "; " if note else "") + "二手/个人卖家，务必当面验货再付款"
            flip_alert(it, price, market, share, ncl, core, note, prior, seen, kw)
            time.sleep(2)
            continue
        mkt = market  # 每个商品单独用自己的同款价，不互相影响
        cfg, disc = classify(price, mkt)
        if cfg:
            ok, ref_note = ref_check(it, mkt, cfg)
            if not ok:
                print("  跳过:", it["name"][:40], "-", ref_note)
                continue
            if ref_note:
                note = (note + "; " if note else "") + ref_note
            ai = ai_verify(it, price, core, loosest["min_discount"])
            if ai is not None:
                if "error" in ai:
                    print("  AI不可用，先不推，下一轮重试:", it["name"][:36], "-", ai["error"])
                    seen.pop(it["id"], None)
                    continue
                elif not ai["ok"]:
                    print("  AI否决:", it["name"][:40], "-", ai["why"])
                    continue
                else:  # 用AI确认的同款常见价重新分档
                    mkt = ai["market"]
                    cfg, disc = classify(price, mkt)
                    if not cfg:
                        print("  AI复核后折扣不够:", it["name"][:40])
                        continue
                    typ = f"，AI估价约{ai['typ']:.0f}(仅供参考，可能不准)" if isinstance(ai.get("typ"), (int, float)) else ""
                    note = (note + "; " if note else "") + f"AI核验✅ {ai['model']} | {ai['cond']} | 同款{ai['n']}个{typ}"
            notify(f"{cfg['icon']} {cfg['title']} | {it['platform']}\n{it['name'][:80]}\n"
                   f"价格 {price:.2f} (同款常见价 {mkt:.2f}，便宜 {disc:.0%})\n"
                   f"{history_line(prior.get(it['id']), price)}\n"
                   f"{note}\n{it['url']}")
            mark(seen, it["id"], True)
            save_deal([time.strftime("%F %T"), it["platform"], it["name"], round(price, 2),
                       round(mkt, 2), f"{disc:.0%}", note, it["url"]])
        time.sleep(2)


def scan_fashion(page, platform, kw, seen, min_price):
    """品牌服饰: 没有同款可比，只看商品自己标的原价与现价的差距；要求原价 >= min_price(只看贵价款)"""
    search, detail = ADAPTERS[platform]
    items = [i for i in search(page, kw) if i["list_price"]]
    same = [i for i in items if relevant(i["name"], kw) and brand_ok(i["name"])]
    cands = [i for i in same if i.get("was") and i["was"] >= min_price and not is_seen(seen, i["id"])
             and 1 - i["list_price"] / i["was"] >= FASHION_OFFER]
    cands.sort(key=lambda i: i["list_price"] / i["was"])
    print(f"[{platform}] '{kw}' 品牌款{len(same)}个，折扣达标候选 {len(cands)} 个")
    for it in cands[:MAX_DETAIL_CHECKS]:
        mark(seen, it["id"], False)
        disc = 1 - it["list_price"] / it["was"]
        record_price(it["id"], it["list_price"])
        if disc >= FASHION_ERROR:
            head, icon = "PRICE ERROR", "🚨"
        else:
            head, icon = "OFFER", "🔥"
        notify(f"{icon} {head} | {it['platform']} | 品牌服饰\n{it['name'][:80]}\n"
               f"现价 {it['list_price']:.2f} / 标注原价 {it['was']:.2f}，折扣 {disc:.0%}\n"
               f"对比的是商家标注的原价，不是同款市场价，原价可能虚高，请自行核对\n{it['url']}")
        mark(seen, it["id"], True)
        save_deal([time.strftime("%F %T"), it["platform"], it["name"], round(it["list_price"], 2),
                   round(it["was"], 2), f"{disc:.0%}", "品牌服饰(对比原价)", it["url"]])


def allowed(platform, kw, tier):
    """这个平台要不要扫这个关键词"""
    if tier["kind"] == "fashion":
        return RETAIL.get(platform, {}).get("fashion", False)
    if RETAIL.get(platform, {}).get("fashion"):
        return False
    if RETAIL.get(platform, {}).get("used") and tier["name"] != "高单价":
        return False  # 二手站只看高单价
    pat = PLATFORM_KW.get(platform)
    return not pat or re.search(pat, kw)


def run_round(page, seen):
    import random
    t0 = time.time()
    jobs = [(kw, t) for t in TIERS for kw in t["keywords"]]
    random.shuffle(jobs)  # 每次随机顺序，时间不够时不同关键词轮流被覆盖
    done = 0
    for kw, tier in jobs:
        if CI and time.time() - t0 > MAX_RUN_MIN * 60:
            print(f"已达单次运行上限 {MAX_RUN_MIN:.0f} 分钟，本次完成 {done}/{len(jobs)} 个关键词，其余下次再扫")
            break
        for platform in PLATFORMS:
            if platform not in ADAPTERS:
                print("未知平台:", platform)
                continue
            if not allowed(platform, kw, tier):
                continue
            try:
                if tier["kind"] == "fashion":
                    scan_fashion(page, platform, kw, seen, tier["min_market"])
                else:
                    scan(page, platform, kw, seen, tier["min_market"])
            except Exception as e:
                print("出错:", platform, kw, e)
            save_seen(seen)
            save_history()
            save_ai_cache()
            time.sleep(4)
        done += 1


def main():
    seen = load_seen()
    HISTORY.update(load_history())
    load_ai_cache()
    print(f"AI核验: {'已启用 ' + AI_PROVIDER + ' / ' + AI_MODEL if AI_PROVIDER else '未启用(没配API key)'}")
    locale = "en-SG" if PLATFORMS == ["amazon"] else "en-MY"
    with sync_playwright() as p:
        if CI:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(locale=locale, viewport={"width": 1280, "height": 900})
        else:
            ctx = p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=HEADLESS, viewport={"width": 1280, "height": 900}, locale=locale)
        page = ctx.new_page()
        if CI:
            run_round(page, seen)
            return
        while True:
            run_round(page, seen)
            print(f"本轮结束，{INTERVAL_MIN} 分钟后再扫")
            time.sleep(INTERVAL_MIN * 60)


if __name__ == "__main__":
    main()
