"""Stock scanner: finds US stocks jumping with unusual volume and sends Telegram alerts.

Runs from GitHub Actions every 5 minutes. Reads config.json, writes data/latest.json and
data/alerts.json. Data comes from TradingView's public screener endpoint.
"""
import html
import json
import os
import subprocess
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
NY = ZoneInfo("America/New_York")
SCAN_URL = "https://scanner.tradingview.com/america/scan"
COLS = ["name", "description", "close", "change", "volume", "relative_volume_10d_calc",
        "exchange", "price_52_week_high", "Value.Traded", "high",
        "premarket_change", "premarket_close", "premarket_volume", "average_volume_10d_calc", "open", "VWAP", "premarket_gap"]
# TradingView's public data runs about 15 minutes behind (measured on 2026-12-21). For the first
# minutes of a session its fields still describe the previous one, so the session is picked by data time.
DATA_DELAY = timedelta(minutes=17)
# NYSE calendar. Add the next year's dates every December.
HOLIDAYS = {"2026-12-25", "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18",
            "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"}
HALF_DAYS = {"2026-12-24", "2027-11-26"}  # the market closes at 13:00
TRACK_DAYS = 30  # keep updating price after an alert for this many days


def load(path, default):
    try:
        return json.loads((ROOT / path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path, data):
    (ROOT / path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def trading_day(day):
    return day.weekday() < 5 and day.isoformat() not in HOLIDAYS


def close_hour(day):
    return 13 if day.isoformat() in HALF_DAYS else 16


def next_premarket(now):
    """When the next pre-market session starts."""
    start = now.replace(hour=4, minute=0, second=0, microsecond=0)
    while start <= now or not trading_day(start.date()):
        start += timedelta(days=1)
    return start


def session(now):
    """Which US session is open now: 'pre', 'reg', 'post' or None."""
    if not trading_day(now.date()):
        return None
    close = close_hour(now.date()) * 60
    m = now.hour * 60 + now.minute
    if 4 * 60 <= m < 9 * 60 + 30:
        return "pre"
    if 9 * 60 + 30 <= m < close:
        return "reg"
    if close <= m < close + 4 * 60:
        return "post"
    return None


def early_min(crit):
    return min(crit.get("minChangeEarly") or 10, crit["minChange"])


def screen(crit, sess):
    chg = "premarket_change" if sess == "pre" else "change"
    flt = [
        # "dr" = foreign companies traded as depositary shares (ADR), such as NWGL and EH
        {"left": "type", "operation": "in_range", "right": ["stock", "dr"]},
        {"left": "exchange", "operation": "in_range", "right": ["NYSE", "NASDAQ", "AMEX"]},
        {"left": chg, "operation": "egreater", "right": early_min(crit)},
    ]
    price = "premarket_close" if sess == "pre" else "close"
    if crit.get("minPrice"):
        flt.append({"left": price, "operation": "egreater", "right": crit["minPrice"]})
    if crit.get("maxPrice"):
        flt.append({"left": price, "operation": "eless", "right": crit["maxPrice"]})
    if sess == "pre" and crit.get("minPreVolume"):
        flt.append({"left": "premarket_volume", "operation": "egreater", "right": crit["minPreVolume"]})
    if sess != "pre":  # volume filters are meaningless before the open
        if crit.get("minVolume"):
            flt.append({"left": "volume", "operation": "egreater", "right": crit["minVolume"]})
        if crit.get("minDollarVol"):
            flt.append({"left": "Value.Traded", "operation": "egreater", "right": crit["minDollarVol"]})
    body = {"filter": flt, "markets": ["america"], "options": {"lang": "en"}, "columns": COLS,
            "sort": {"sortBy": chg, "sortOrder": "desc"}, "range": [0, int(crit.get("limit") or 50)]}
    rows = []
    for item in post(SCAN_URL, body).get("data", []):
        r = dict(zip(COLS, item["d"]))
        r["symbol"] = item["s"]
        if sess == "pre":
            r["change"], r["close"], r["volume"] = r["premarket_change"], r["premarket_close"] or r["close"], r["premarket_volume"]
        avg = r.get("average_volume_10d_calc") or 0
        r["volRatio"] = (r["volume"] or 0) / avg if avg else None
        if sess != "pre" and crit.get("minRelVol") and (r["volRatio"] or 0) < crit["minRelVol"]:
            continue
        r["stage"] = "full" if (r["change"] or 0) >= crit["minChange"] else "early"
        # an early alert needs stronger volume before the open
        if sess == "pre" and r["stage"] == "early" and (r["volume"] or 0) < 2 * (crit.get("minPreVolume") or 50000):
            continue
        rows.append(r)
    return rows


def quotes(symbols, sess):
    """Last price of each symbol, from the field that belongs to the session the data describes."""
    if not symbols:
        return {}
    body = {"symbols": {"tickers": symbols}, "columns": ["close", "high", "premarket_close", "postmarket_close"]}
    out = {}
    for item in post(SCAN_URL, body).get("data", []):
        close, high, pre, post_ = item["d"]
        last = {"pre": pre, "post": post_}.get(sess) or close
        out[item["s"]] = {"close": close, "high": high, "last": last}
    return out


def bars(ticker, now):
    """Today's 5-minute candles from Yahoo Finance, [[unix, open, high, low, close], ...], and the
    live quote taken from them (None when the stock has not traded today)."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=5m&range=1d&includePrePost=true"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read())["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        out = []
        for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"]):
            if None not in (o, h, l, c):
                out.append([t, round(o, 4), round(h, 4), round(l, 4), round(c, 4)])
        return out[-120:], live_quote(out, res["meta"], now)
    except Exception as e:
        print("bars error", ticker, type(e).__name__)
        return [], None


def live_quote(candles, meta, now):
    """Price, change from the previous close and today's opening price, from Yahoo's candles."""
    prev = meta.get("chartPreviousClose")
    traded = meta.get("regularMarketTime")
    if traded and datetime.fromtimestamp(traded, NY).date() < now.date():
        # until today's open, Yahoo's "previous close" is one day too old and the last close is the market price
        prev = meta.get("regularMarketPrice")
    if not candles or not prev or datetime.fromtimestamp(candles[-1][0], NY).date() != now.date():
        return None
    start = now.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
    price = candles[-1][4]
    return {"price": price, "change": (price / prev - 1) * 100,
            "open": next((c[1] for c in candles if c[0] >= start), None)}


def split_adjusted(r, live):
    """On the day of a stock split Yahoo's last close stays in old shares until the open (JEM on Dec 29, 1 for 20:
    +2246% instead of +17%). TradingView's is already adjusted, so when the two are far apart, use it."""
    pre, chg = r.get("premarket_close"), r.get("premarket_change")
    if not live or not pre or chg is None or chg <= -100:
        return live
    prev = pre / (1 + chg / 100)
    yahoo = live["price"] / (1 + live["change"] / 100)
    if 0.75 < yahoo / prev < 1.33:
        return live
    print("previous close differs", r.get("name"), round(yahoo, 4), "->", round(prev, 4))
    return {**live, "change": (live["price"] / prev - 1) * 100}


def apply_live(r, live, crit, same_session):
    """Replace the delayed price with the live one. False = the stock no longer meets the threshold."""
    if not same_session:  # these fields still belong to the previous session
        r["open"], r["VWAP"] = None, None
    if live:
        r["close"], r["change"] = live["price"], live["change"]
        r["open"] = live["open"] or r.get("open")
        r["stage"] = "full" if live["change"] >= crit["minChange"] else "early"
        return live["change"] >= early_min(crit)
    r["delayed"] = True  # Yahoo has no price for today, so this is still TradingView's delayed one
    return True


def tier_pre(r, now):
    """Pre-market risk tags from the study of 464 pre-market alerts (Oct-Dec 2026)."""
    tags, chg = [], r.get("change") or 0
    if chg >= 50:
        tags.append("⚠️ כבר עלתה 50%+ בטרום: רק 24% הרוויחו עד הפתיחה, חציון ‎-15%")
    elif chg < 30:
        tags.append("➖ עלייה של 20-30%: כמעט הטלת מטבע, 45% הרוויחו עד הפתיחה")
    if now.hour < 7:
        tags.append("⚠️ לפני 7:00 בניו יורק: התראות מוקדמות הצליחו פחות")
    hi = r.get("price_52_week_high") or 0
    if hi and r["close"] / hi >= 0.7:
        tags.append("➖ קרוב לשיא השנתי: בערך 50/50")
    if hi and r["close"] / hi < 0.3:
        tags.append("⚠️ 70%+ מתחת לשיא השנתי")
    return tags


NEWS_RULES = [  # (Hebrew label, level, keywords); first match wins
    ("⚠️ הנפקה / דילול מניות: בדרך כלל לוחץ את המחיר למטה", "warn",
     ["offering", "private placement", "registered direct", "warrant", "at-the-market", "dilut", "priced"]),
    ("⚠️ איחוד מניות (reverse split)", "warn", ["reverse split", "reverse stock split"]),
    ("🔥 מיזוג / רכישה: זרז חזק, המחיר נוטה להיצמד למחיר העסקה", "strong",
     ["acquire", "acquisition", "merger", "buyout", "to be acquired", "tender offer", "take private", "takeover"]),
    ("🔥 תוצאות ניסוי / FDA: זרז חזק, אבל בביוטק הזינוק נמחק לעתים קרובות", "strong",
     ["fda", "approval", "approves", "clearance", "phase 1", "phase 2", "phase 3", "trial", "topline", "breakthrough"]),
    ("📈 דוחות / תחזית", "medium", ["earnings", "revenue", "results", "guidance", "quarter", "q1", "q2", "q3", "q4"]),
    ("🤝 עסקה / חוזה / שיתוף פעולה", "medium",
     ["licens", "partnership", "collaborat", "agreement", "contract", "award", "order", "deal"]),
    ("💬 באזז (AI / קריפטו)", "weak", ["bitcoin", "crypto", "blockchain", "treasury", " ai ", "artificial intelligence"]),
]


def news(ticker, now_ts):
    """Recent headlines from Yahoo Finance and the most important catalyst among them."""
    url = f"https://query1.finance.yahoo.com/v1/finance/search?q={ticker}&quotesCount=0&newsCount=8"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            items = json.loads(r.read()).get("news", [])
    except Exception as e:
        print("news error", ticker, type(e).__name__)
        return [], None
    out = []
    for n in items:
        if now_ts - n.get("providerPublishTime", 0) > 3 * 86400:
            continue
        if ticker not in (n.get("relatedTickers") or [ticker]):
            continue
        text = " " + n.get("title", "").lower() + " "
        cat = next(((lab, lvl) for lab, lvl, kws in NEWS_RULES if any(k in text for k in kws)), ("📰 ידיעה כללית", "weak"))
        out.append({"title": n.get("title"), "publisher": n.get("publisher"), "time": n.get("providerPublishTime"),
                    "link": n.get("link") if str(n.get("link", "")).startswith("https://") else None,
                    "cat": cat[0], "level": cat[1]})
    order = {"warn": 0, "strong": 1, "medium": 2, "weak": 3}
    top = min(out, key=lambda x: order[x["level"]]) if out else None
    return out[:4], top


def news_tag(top):
    if not top:
        return "⚠️ אין חדשות מ-3 הימים האחרונים: זינוק בלי סיבה ידועה"
    return top["cat"]


def tier_early(r, now, sess):
    """Tags for the +10% early tier (study: 1,529 pre-market and 4,238 regular-hours alerts, Oct-Dec 2026)."""
    tags, hi = [], r.get("price_52_week_high") or 0
    q = r["close"] / hi if hi else None
    if sess == "pre":
        if r["close"] < 5:
            tags.append("מתוך התראות 10% דומות בטרום: 65% הגיעו ל-20%, רק 37% נסגרו מעל הכניסה")
            tags.append("⚠️ מתחת ל-$5: 54% ירדו 10% מתחת לכניסה")
        else:
            tags.append("מתוך התראות 10% דומות בטרום: 56% הגיעו ל-20%, 47% נסגרו מעל הכניסה")
        if now.hour < 7:
            tags.append("⚠️ לפני 7:00 בניו יורק: 51% ירדו 10% מתחת לכניסה (אחרי 7:00 רק 27%)")
        if (r.get("change") or 0) >= 15:
            tags.append("⚠️ קפיצה חדה בבת אחת: רק 34% נסגרו בירוק")
    else:
        m = now.hour * 60 + now.minute
        reach = 44 if m < 10 * 60 else 9 if m >= 12 * 60 else 18
        tags.append(f"מתוך התראות 10% דומות: {reach}% הגיעו ל-20%, 47% נסגרו מעל הכניסה")
        if m >= 12 * 60:
            tags.append("➖ אחרי 12:00: סיכון נמוך, אבל גם פוטנציאל נמוך")
    if q is not None and q < 0.3:
        tags.append("⚠️ רחוקה מהשיא השנתי: 55% ירדו 10% מתחת לכניסה")
    if q is not None and q >= 0.7:
        tags.append("➖ קרובה לשיא השנתי: 52% נסגרו בירוק")
    return tags


DELAYED = "⏳ <b>מחיר מעוכב, בדוק לפני קנייה.</b> הוא יכול להיות מלפני כרבע שעה."

# Telegram gets two kinds of stocks, half of the daily limit each. Rules and numbers are from the study
# (57 trading days, Sep 30 to Dec 18 2026). The site's log keeps the kind, to compare them on live alerts.
KINDS = {
    "run": "🔥 זינוק גדול: תנודתית מאוד. במחקר 51% עלו עוד 10% ו-47% ירדו 10%",
    "calm": "🌊 רגועה יותר: במחקר רק 14% ירדו 10%, אבל גם רק 20% עלו עוד 10%",
}


def kinds(r, now, sess):
    """The Telegram kinds a stock fits right now, preferred first. Empty = site only."""
    chg, m = r.get("change") or 0, now.hour * 60 + now.minute
    prev = r["close"] / (1 + chg / 100)
    gap = (r["open"] / prev - 1) * 100 if r.get("open") else 0
    vol = r.get("volRatio") or 0
    near_high = prev / r["price_52_week_high"] if r.get("price_52_week_high") else 0
    full, out = r["stage"] == "full", []
    # the study's time limits, plus 15 minutes because stocks are found that much later
    if full and (sess == "pre" and chg < 50 or sess == "reg" and m < 11 * 60 + 15 and vol < 1 and gap < 40):
        out.append("run")
    if not full and (sess == "pre" and near_high >= 0.7 and chg < 15 or
                     sess == "reg" and m < 10 * 60 + 15 and r["close"] >= 5):
        out.append("calm")
    if full and sess == "reg" and m >= 9 * 60 + 45 and gap < 40 and chg < 30 and vol < 2 and near_high >= 0.3:
        out.append("calm")
    return out


def tier(r, now):
    """Risk tags from the 5-minute-bar study (1,245 alerts, Oct-Dec 2026)."""
    if now.hour * 60 + now.minute < 9 * 60 + 30:
        return tier_pre(r, now)
    tags, chg = [], r.get("change") or 0
    prev = r["close"] / (1 + chg / 100) if chg > -100 else None
    gap = (r["open"] / prev - 1) * 100 if prev and r.get("open") else None
    if gap is not None and gap >= 40:
        tags.append("⚠️ פער פתיחה 40%+: רק 27% נסגרו בירוק, חציון ‎-13%")
    if chg >= 30:
        tags.append("⚠️ כבר עלתה 30%+ ברגע ההתראה: רק 31% נסגרו בירוק")
    if (r.get("volRatio") or 0) >= 2:
        tags.append("⚠️ הנפח כבר פי 2+ מהממוצע היומי: רק 33% נסגרו בירוק")
    m = now.hour * 60 + now.minute
    if 9 * 60 + 30 <= m < 9 * 60 + 45:
        tags.append("⚠️ 15 הדקות הראשונות: 52% ירדו 10% מתחת למחיר הכניסה")
    if (r.get("change") or 0) >= 80 and gap is None:
        tags.append("⚠️ זינוק 80%+: 73% נסגרו מתחת לפתיחה")
    hi = r.get("price_52_week_high") or 0
    if hi and r["close"] / hi >= 0.7:
        tags.append("➖ קרוב לשיא השנתי: 49% בירוק, ירידה חציונית ‎-4%")
    if hi and r["close"] / hi < 0.3:
        tags.append("⚠️ 70%+ מתחת לשיא השנתי: חציון ‎-40% אחרי 20 יום")
    if r.get("VWAP") and r["close"] > r["VWAP"]:
        tags.append("➖ מעל VWAP")
    return tags


def history(ticker):
    """The last 5 days of 5-minute closes from Yahoo Finance: [(unix, close), ...]."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=5m&range=5d&includePrePost=true"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read())["chart"]["result"][0]
        return [(t, c) for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]) if c]
    except Exception as e:
        print("history error", ticker, type(e).__name__)
        return []


def outcome(a, hist, now):
    """What happened after an alert, for the results log: refPrice (the market price when it was sent),
    p30 (30 minutes later, same day, before the close) and closePrice (that day's regular close)."""
    at = datetime.fromisoformat(a["at"]).timestamp()
    day = datetime.fromtimestamp(at, NY).date()
    close_ts = datetime.combine(day, datetime.min.time(), NY).replace(hour=close_hour(day)).timestamp()
    same_day = [(t, c) for t, c in hist if datetime.fromtimestamp(t, NY).date() == day]
    before = [c for t, c in same_day if t <= at]
    out = {}
    if before and "refPrice" not in a:
        out["refPrice"] = round(before[-1], 4)
    later = [c for t, c in same_day if at < t <= at + 1800]
    if later and at + 1800 < close_ts and "p30" not in a:
        out["p30"] = round(later[-1], 4)
    open_ts = datetime.combine(day, datetime.min.time(), NY).replace(hour=9, minute=30).timestamp()
    regular = [c for t, c in same_day if open_ts <= t < close_ts]
    if regular and now.timestamp() >= close_ts + 600 and "closePrice" not in a:
        out["closePrice"] = round(regular[-1], 4)
    return out


def fill_outcomes(alerts, now):
    """Fill the results-log fields of recent alerts that still miss them."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    todo = [a for a in alerts if a["at"] >= cutoff and not ("refPrice" in a and "p30" in a and "closePrice" in a)
            and now.timestamp() - datetime.fromisoformat(a["at"]).timestamp() >= 1800]
    for a in todo:
        a.update(outcome(a, history(a["symbol"].replace(".", "-")), now))


def chat_id(token):
    """TELEGRAM_CHAT_ID if set, else the chat that last messaged the bot (saved in data/telegram.json)."""
    if os.environ.get("TELEGRAM_CHAT_ID"):
        return os.environ["TELEGRAM_CHAT_ID"]
    saved = load("data/telegram.json", {})
    if saved.get("chat_id"):
        return saved["chat_id"]
    try:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/getUpdates")
        with urllib.request.urlopen(req, timeout=20) as r:
            upd = json.loads(r.read()).get("result", [])
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=20) as r:
            print("telegram bot:", json.loads(r.read()).get("result", {}).get("username"), "updates:", len(upd))
        chats = [u["message"]["chat"]["id"] for u in upd if "message" in u]
        if chats:
            save("data/telegram.json", {"chat_id": chats[-1]})
            return chats[-1]
    except Exception as e:
        print("telegram getUpdates error:", type(e).__name__)
    print("telegram: send any message to your bot first")
    return None


def telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = chat_id(token) if token else None
    if not token or not chat:
        print("telegram: no token/chat id, skipping")
        return
    try:
        post(f"https://api.telegram.org/bot{token}/sendMessage",
             {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True})
    except Exception as e:  # never fail the scan because of a message
        print("telegram error:", type(e).__name__)


def run_once(cfg, now):
    crit, sess = cfg["criteria"], session(now)
    data_sess = session(now - DATA_DELAY)
    if sess and not data_sess:  # the data still shows the previous trading day
        print("waiting for today's data:", now.isoformat(timespec="minutes"))
        return
    rows = screen(crit, data_sess or "reg")
    now_ts = time.time()
    def enrich(r):  # every stock on the board gets its candles and news, fetched a few at a time
        y = r["name"].replace(".", "-")
        r["bars"], live = bars(y, now)
        live = split_adjusted(r, live)
        r["ok"] = not sess or apply_live(r, live, crit, sess == data_sess)
        r["news"], top = news(y, now_ts)
        r["catalyst"] = news_tag(top)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(enrich, rows))
    rows = [r for r in rows if r.pop("ok")]
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save("data/latest.json", {"at": stamp, "source": "scheduled", "session": sess, "criteria": crit, "rows": rows})

    alerts = load("data/alerts.json", [])
    today = now.strftime("%Y%m%d")
    have = {a["id"] for a in alerts}
    by_id = {a["id"]: a for a in alerts}
    limit = int(crit.get("maxTelegram", 10))
    quota = {"run": (limit + 1) // 2, "calm": limit // 2}
    for a in alerts:
        if a["id"].endswith("_" + today) and a.get("sent"):
            quota[a["sent"]] -= 1

    def send(a, r, lines):
        """Telegram gets a stock once, while its kind has room today. Every alert is saved for the site."""
        fits = kinds(r, now, sess)
        if fits and not a.get("fits"):
            a["fits"] = fits  # saved even when the limit is used up, so the review can judge the rules
        kind = next((k for k in fits if quota[k] > 0), None)
        if not kind or a.get("sent") or not crit.get("notify", True):
            return
        a["sent"] = kind
        quota[kind] -= 1
        telegram("\n".join(l for l in [lines[0], r.get("delayed") and DELAYED, KINDS[kind], *lines[1:]] if l))

    link = lambda r: f'https://www.tradingview.com/symbols/{r["symbol"].replace(":", "-")}/'
    for r in rows if sess else []:  # market closed (a manual test run): show results, but no alerts
        aid = f'{r["name"]}_{today}'
        if aid in have:
            a = by_id[aid]
            if a.get("stage") == "early" and r["stage"] == "full":  # an early alert has now crossed the main threshold
                a.update(stage="full", fullAt=stamp, fullPrice=r["close"], tags=[r.get("catalyst") or news_tag(None)] + tier(r, now))
                since = (r["close"] / a["alertPrice"] - 1) * 100 if a.get("alertPrice") else 0
                heads = [f'📰 {html.escape(n["title"] or "")} ({html.escape(n["publisher"] or "")})' for n in a.get("news") or []]
                send(a, r, [f'🚀 <b>{r["name"]}</b> עברה {crit["minChange"]:.0f}%: +{r["change"]:.1f}% · ${r["close"]:.2f}',
                            html.escape(r.get("description") or ""),
                            f'מאז שהופיעה באתר ב-{early_min(crit):.0f}%: {since:+.1f}%', *a["tags"], *heads, link(r)])
            continue
        a = {"id": aid, "symbol": r["name"], "tv": r["symbol"], "name": r.get("description"), "at": stamp,
             "stage": r["stage"], "session": sess, "change": r.get("change"), "alertPrice": r["close"],
             "relVol": r.get("volRatio"), "delayed": bool(r.get("delayed")),
             "tags": [r.get("catalyst") or news_tag(None)] + (tier_early(r, now, sess) if r["stage"] == "early" else tier(r, now)),
             "news": (r.get("news") or [])[:2],
             "peakPrice": r["close"], "peakAt": stamp, "lastPrice": r["close"], "lastAt": stamp}
        alerts.append(a)
        have.add(aid)
        rv = f' · נפח פי {r["volRatio"]:.1f} מהממוצע' if r.get("volRatio") else ""
        if r["stage"] == "early":
            head = f'⚡ <b>{r["name"]}</b>{" טרום מסחר" if sess == "pre" else ""} +{r["change"]:.1f}% · ${r["close"]:.2f}{rv}'
            note = "למעקב, לא המלצת קנייה."
        elif sess == "pre":
            head = f'🌅 <b>{r["name"]}</b> טרום מסחר +{r["change"]:.1f}% · ${r["close"]:.2f}'
            note = "למעקב, לא המלצת קנייה. בטרום: קנייה בהתראה ומכירה בפתיחה הצליחה רק ב-40%, וב-55% מהמקרים השיא של הטרום היה השיא של כל היום."
        else:
            head = f'👀 <b>{r["name"]}</b> +{r["change"]:.1f}% · ${r["close"]:.2f}{rv}'
            note = "למעקב, לא המלצת קנייה. בממוצע רק 41% נסגרו בירוק."
        heads = [f'📰 {html.escape(n["title"] or "")} ({html.escape(n["publisher"] or "")})' for n in a["news"]]
        send(a, r, [head, html.escape(r.get("description") or ""), note, *a["tags"], *heads, link(r)])

    # follow prices after the alert
    cutoff = (datetime.now(timezone.utc) - timedelta(days=TRACK_DAYS)).isoformat()
    live = [a for a in alerts if a["at"] >= cutoff]
    q = quotes(sorted({a["tv"] for a in live}), data_sess)
    for a in live:
        p = q.get(a["tv"])
        if not p or not p["last"]:
            continue
        a["lastPrice"], a["lastAt"] = p["last"], stamp
        if p["last"] > (a.get("peakPrice") or 0):
            a["peakPrice"], a["peakAt"] = p["last"], stamp
    fill_outcomes(alerts, now)
    save("data/alerts.json", alerts)
    print(f"{stamp} session={sess} hits={len(rows)} alerts={len(alerts)}")


def main():
    cfg = load("config.json", {})
    if os.environ.get("TELEGRAM_BOT_TOKEN") and not load("data/telegram.json", {}).get("welcomed"):
        telegram("✅ הסורק מחובר. מעכשיו תקבל כאן התראה על כל מניה שעונה לקריטריונים, בימי מסחר.")
        t = load("data/telegram.json", {})
        if t.get("chat_id"):
            t["welcomed"] = True
            save("data/telegram.json", t)
    if os.environ.get("FORCE") == "1":
        run_once(cfg, datetime.now(NY))
        return
    # Long-running loop: one job scans every N minutes for up to ~5h45m (GitHub's job limit is 6h).
    # It also waits through the night, so the pre-market scans start on time: GitHub's cron has started
    # runs hours late. The cron only has to start it after a weekend, a holiday or a failure.
    start, closes_saved = time.time(), False
    while time.time() - start < 5 * 3600 + 45 * 60:
        commit_pull()
        cfg = load("config.json", cfg)
        sch = cfg.get("schedule", {})
        every = max(1, int(sch.get("every", 5)))
        now = datetime.now(NY)
        sess = session(now)
        if sess and sch.get(sess, sess == "reg"):
            try:
                run_once(cfg, now)
            except Exception as e:  # a bad scan must not stop the loop
                print("scan error:", type(e).__name__, e)
            commit_push()
        else:
            after_close = now.hour * 60 + now.minute >= close_hour(now.date()) * 60 + 10
            leaving = next_premarket(now) - now > timedelta(hours=24)
            if not closes_saved and (after_close or leaving):
                alerts = load("data/alerts.json", [])
                fill_outcomes(alerts, now)  # today's closes, for the results log
                save("data/alerts.json", alerts)
                commit_push()
                closes_saved = True
            if leaving and (after_close or not trading_day(now.date())):
                print("no market in the next 24 hours:", now.isoformat(timespec="minutes"))
                return
        # sleep to the next multiple of `every` minutes
        nxt = (int(time.time() // 60) // every + 1) * every * 60
        time.sleep(max(5, nxt - time.time()))
    # Time is up but another session is on or near: start the next loop now, so there is no gap
    # waiting for GitHub's cron (it queues behind this run and starts as soon as this one ends).
    relaunch()


def relaunch():
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/workflows/scan.yml/dispatches",
        data=json.dumps({"ref": "main"}).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    for attempt in range(5):  # GitHub sometimes answers with a server error; a missed start would leave a gap
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                print("next loop started:", r.status)
            return
        except Exception as e:
            print("relaunch failed:", e)
            time.sleep(15 * (attempt + 1))


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def commit_pull():
    if os.environ.get("GITHUB_ACTIONS"):
        git("pull", "--rebase", "-q")


def commit_push():
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    git("add", "data")
    if git("diff", "--cached", "--quiet").returncode:
        git("commit", "-q", "-m", "scan results")
        for _ in range(3):
            if git("push", "-q").returncode == 0:
                return
            git("pull", "--rebase", "-q")
        print("push failed")

if __name__ == "__main__":
    main()
