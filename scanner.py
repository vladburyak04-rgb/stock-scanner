"""Stock scanner: finds US stocks jumping with unusual volume and sends Telegram alerts.

Runs from GitHub Actions every 5 minutes. Reads config.json, writes data/latest.json and
data/alerts.json. Data comes from TradingView's public screener endpoint.
"""
import json
import os
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
NY = ZoneInfo("America/New_York")
SCAN_URL = "https://scanner.tradingview.com/america/scan"
COLS = ["name", "description", "close", "change", "volume", "relative_volume_10d_calc",
        "exchange", "price_52_week_high", "Value.Traded", "high",
        "premarket_change", "premarket_close", "premarket_volume", "average_volume_10d_calc", "open", "VWAP", "premarket_gap"]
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


def session(now):
    """Which US session is open now: 'pre', 'reg', 'post' or None."""
    if now.weekday() >= 5:
        return None
    m = now.hour * 60 + now.minute
    if 4 * 60 <= m < 9 * 60 + 30:
        return "pre"
    if 9 * 60 + 30 <= m < 16 * 60:
        return "reg"
    if 16 * 60 <= m < 20 * 60:
        return "post"
    return None


def early_min(crit):
    return min(crit.get("minChangeEarly") or 10, crit["minChange"])


def screen(crit, sess):
    chg = "premarket_change" if sess == "pre" else "change"
    flt = [
        {"left": "type", "operation": "equal", "right": "stock"},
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


def quotes(symbols):
    if not symbols:
        return {}
    body = {"symbols": {"tickers": symbols}, "columns": ["close", "high", "premarket_close", "postmarket_close"]}
    out = {}
    for item in post(SCAN_URL, body).get("data", []):
        close, high, pre, post_ = item["d"]
        out[item["s"]] = {"close": close, "high": high, "last": post_ or pre or close}
    return out


def bars(ticker):
    """Today's 5-minute candles from Yahoo Finance: [[unix, open, high, low, close], ...]."""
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
        return out[-120:]
    except Exception as e:
        print("bars error", ticker, type(e).__name__)
        return []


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
    rows = screen(crit, sess or "reg")
    for r in rows[:20]:
        r["bars"] = bars(r["name"].replace(".", "-"))
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save("data/latest.json", {"at": stamp, "source": "scheduled", "session": sess, "criteria": crit, "rows": rows})

    alerts = load("data/alerts.json", [])
    today = now.strftime("%Y%m%d")
    have = {a["id"] for a in alerts}
    by_id = {a["id"]: a for a in alerts}
    link = lambda r: f'https://www.tradingview.com/symbols/{r["symbol"].replace(":", "-")}/'
    for r in rows if sess else []:  # market closed (a manual test run): show results, but no alerts
        aid = f'{r["name"]}_{today}'
        if aid in have:
            a = by_id[aid]
            if a.get("stage") == "early" and r["stage"] == "full":  # an early alert has now crossed the main threshold
                a.update(stage="full", fullAt=stamp, fullPrice=r["close"], tags=tier(r, now))
                if crit.get("notify", True):
                    since = (r["close"] / a["alertPrice"] - 1) * 100 if a.get("alertPrice") else 0
                    lines = [f'🚀 <b>{r["name"]}</b> עברה {crit["minChange"]:.0f}%: +{r["change"]:.1f}% · ${r["close"]:.2f}',
                             f'מאז ההתראה המוקדמת: {since:+.1f}%', *a["tags"], link(r)]
                    telegram("\n".join(lines))
            continue
        a = {"id": aid, "symbol": r["name"], "tv": r["symbol"], "name": r.get("description"), "at": stamp,
             "stage": r["stage"], "session": sess, "change": r.get("change"), "alertPrice": r["close"],
             "relVol": r.get("volRatio"), "tags": tier(r, now),
             "peakPrice": r["close"], "peakAt": stamp, "lastPrice": r["close"], "lastAt": stamp}
        alerts.append(a)
        have.add(aid)
        if crit.get("notify", True):
            rv = f' · נפח פי {r["volRatio"]:.1f} מהממוצע' if r.get("volRatio") else ""
            if r["stage"] == "early":
                head = f'⚡ <b>{r["name"]}</b> התראה מוקדמת{" בטרום" if sess == "pre" else ""} +{r["change"]:.1f}% · ${r["close"]:.2f}{rv}'
                note = f'עלתה {early_min(crit):.0f}%+ עם נפח. הסף המוקדם עוד לא נבדק במחקר, אז הסיכוי לא ידוע. תקבל הודעה נוספת אם תעבור {crit["minChange"]:.0f}%.'
            elif sess == "pre":
                head = f'🌅 <b>{r["name"]}</b> טרום מסחר +{r["change"]:.1f}% · ${r["close"]:.2f}'
                note = "למעקב, לא המלצת קנייה. בטרום: קנייה בהתראה ומכירה בפתיחה הצליחה רק ב-40%, וב-55% מהמקרים השיא של הטרום היה השיא של כל היום."
            else:
                head = f'👀 <b>{r["name"]}</b> +{r["change"]:.1f}% · ${r["close"]:.2f}{rv}'
                note = "למעקב, לא המלצת קנייה. בממוצע רק 41% נסגרו בירוק."
            lines = [head, r.get("description") or "", note, *a["tags"], link(r)]
            telegram("\n".join(l for l in lines if l))

    # follow prices after the alert
    cutoff = (datetime.now(timezone.utc) - timedelta(days=TRACK_DAYS)).isoformat()
    live = [a for a in alerts if a["at"] >= cutoff]
    q = quotes(sorted({a["tv"] for a in live}))
    for a in live:
        p = q.get(a["tv"])
        if not p or not p["last"]:
            continue
        a["lastPrice"], a["lastAt"] = p["last"], stamp
        if p["last"] > (a.get("peakPrice") or 0):
            a["peakPrice"], a["peakAt"] = p["last"], stamp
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
    # The cron only has to start it; this is far more reliable than GitHub firing a cron every 5 minutes.
    start = time.time()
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
        elif now.weekday() >= 5 or now.hour >= 20 or (not sess and now.hour >= 16 and not sch.get("post")):
            print("market closed for today:", now.isoformat(timespec="minutes"))
            return
        # sleep to the next multiple of `every` minutes
        nxt = (int(time.time() // 60) // every + 1) * every * 60
        time.sleep(max(5, nxt - time.time()))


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
