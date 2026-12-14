"""
News -> Market impact system (prototype)

Kaam:
1. RSS se duniya ki khabrein leta hai
2. Market se jura hua content filter karta hai
3. Claude se poochta hai: gold, silver, copper, aluminum, oil, dollar, KSE-100 par kya asar?
4. Table print karta hai, news_impact_log.csv mein save karta hai,
   aur chaho to Telegram par alert bhejta hai.

Setup:
    pip install feedparser
    (Muft mode: koi API key nahi chahiye. Agar ANTHROPIC_API_KEY set ho to Claude use hota hai.)
    python news_impact.py            # ek baar chalao
    python news_impact.py --loop     # har 10 minute baad chalta rahe

Optional Telegram alert:
    export TELEGRAM_BOT_TOKEN="..."
    export TELEGRAM_CHAT_ID="..."

Note: Ye andaza lagata hai, peshgoi nahi. Pehle sirf alert ke tor par use karo.
"""

import os
import sys
import csv
import json
import time
import hashlib
import urllib.request
import urllib.parse
from datetime import datetime

import feedparser
try:
    import anthropic
except ImportError:
    anthropic = None

MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
CHECK_EVERY_MIN = 10
MAX_NEW_PER_RUN = 15        # API kharcha control karne ke liye
MIN_IMPORTANCE = 3          # 1-5, isse kam wali khabar dikhai nahi jati
ALERT_CONFIDENCE = 70       # itna ya zyada yaqeen ho to Telegram alert
ALERT_IMPORTANCE = int(os.getenv("ALERT_IMPORTANCE", "4"))  # is se zyada ahem khabar par alert

FEEDS = [
    "http://feeds.bbci.co.uk/news/business/rss.xml",
    "http://feeds.bbci.co.uk/news/world/rss.xml",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "https://www.dawn.com/feeds/business",
    "https://news.google.com/rss/search?q=gold+OR+oil+OR+copper+OR+tariff+OR+%22interest+rate%22&hl=en-US&gl=US&ceid=US:en",
]

KEYWORDS = [
    "oil", "crude", "opec", "gold", "silver", "copper", "aluminum", "aluminium",
    "tariff", "sanction", "war", "missile", "attack", "ceasefire", "strike",
    "fed", "interest rate", "inflation", "dollar", "rupee", "sbp", "imf",
    "china", "mine", "mining", "shipping", "red sea", "strait", "hormuz",
    "stock", "market", "psx", "recession", "gdp", "bank", "opec+",
]

SYSTEM = """Tum ek commodities aur markets analyst ho. Tumhein ek news headline milti hai.
Sirf JSON wapas karo, koi aur text ya backticks nahi, is format mein:
{
  "relevant": true/false,
  "importance": 1-5,
  "event_type": "chhota label, jaise war, rates, supply, tariff",
  "impacts": [
    {"asset": "gold|silver|copper|aluminum|oil|usd|kse100|global_stocks",
     "direction": "up|down|neutral",
     "confidence": 0-100,
     "horizon": "intraday|days|weeks"}
  ],
  "reason": "ek do jumlay Roman Urdu mein"
}
Agar khabar ka market se koi wasta nahi to relevant=false do aur impacts khali rakho.
Sirf unhi assets ko likho jin par waqai asar ho. Andaza lagao, yaqeen ka dawa mat karo."""

client = anthropic.Anthropic() if (anthropic and os.getenv("ANTHROPIC_API_KEY")) else None
SEEN_FILE = "seen.json"
LOG_FILE = "news_impact_log.csv"


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE) as f:
            return set(json.load(f))
    return set()


def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(sorted(seen)[-5000:], f)


def fetch_news():
    items = []
    for url in FEEDS:
        try:
            feed = feedparser.parse(url)
            for e in feed.entries[:30]:
                title = e.get("title", "").strip()
                summary = e.get("summary", "")[:400]
                link = e.get("link", "")
                if title:
                    items.append({"title": title, "summary": summary, "link": link})
        except Exception as ex:
            print(f"[feed error] {url}: {ex}")
    return items


def looks_relevant(item):
    text = (item["title"] + " " + item["summary"]).lower()
    return any(k in text for k in KEYWORDS)


import re

RULES = [
    ("jang", r"\b(war|missile|airstrike|air strike|invasion|escalat\w*|attacks? on|strikes? on|drone attack|hormuz|red sea)\b",
     {"gold": 1, "silver": 1, "oil": 1, "usd": 1, "global_stocks": -1, "kse100": -1}),
    ("aman", r"\b(ceasefire|peace deal|truce|de-escalat\w*)\b",
     {"gold": -1, "silver": -1, "oil": -1, "global_stocks": 1, "kse100": 1}),
    ("rate_hike", r"\b(rate hike|raises? (interest )?rates?|hawkish|higher for longer|inflation (rises|jumps|accelerat\w*|hotter))",
     {"usd": 1, "gold": -1, "silver": -1, "global_stocks": -1, "kse100": -1}),
    ("rate_cut", r"\b(rate cut|cuts? (interest )?rates?|dovish|inflation (falls|eases|cools|slows))",
     {"usd": -1, "gold": 1, "silver": 1, "global_stocks": 1, "kse100": 1}),
    ("tariff", r"\b(tariffs?|trade war|export ban|sanctions?)\b",
     {"copper": -1, "global_stocks": -1, "usd": 1}),
    ("china_weak", r"china.{0,40}(slowdown|weak|contract\w*|falls?|property crisis)|(slowdown|weak\w*).{0,40}china",
     {"copper": -1, "aluminum": -1, "oil": -1}),
    ("china_strong", r"china.{0,40}(stimulus|rebound|recover\w*|growth beats|demand (rises|jumps))",
     {"copper": 1, "aluminum": 1, "oil": 1}),
    ("oil_supply_cut", r"\b(opec\+?.{0,40}(cut|reduce)|output cut|production cut|supply disruption|pipeline (attack|outage))",
     {"oil": 1}),
    ("oil_supply_up", r"\b(opec\+?.{0,40}(increase|raise|boost)|oil (glut|oversupply)|crude (stockpiles? rise|inventor\w* (rise|build)))",
     {"oil": -1}),
    ("metal_supply", r"\b(mine (strike|closure|collapse|shutdown)|smelter (outage|shutdown|closure))",
     {"copper": 1, "aluminum": 1}),
    ("recession", r"\b(recession|economic downturn|slump)\b",
     {"global_stocks": -1, "gold": 1, "oil": -1, "copper": -1}),
    ("imf_pakistan", r"imf.{0,60}(pakistan|tranche|approv\w*)|pakistan.{0,60}\bimf\b",
     {"kse100": 1}),
    ("dollar_up", r"\b(dollar (strengthens|rallies|surges|gains)|usd (rises|jumps))",
     {"gold": -1, "silver": -1, "usd": 1}),
    ("dollar_down", r"\b(dollar (weakens|falls|slides|drops))",
     {"gold": 1, "silver": 1, "usd": -1}),
]


def analyze_rules(item):
    """Bina API ke, muft: qaidon se asar nikalta hai."""
    text = (item["title"] + " " + item["summary"]).lower()
    scores, hits = {}, []
    for name, pattern, effects in RULES:
        if re.search(pattern, text):
            hits.append(name)
            for asset, d in effects.items():
                scores[asset] = scores.get(asset, 0) + d
    if not hits:
        return {"relevant": False}
    impacts = []
    for asset, sc in scores.items():
        if sc == 0:
            continue
        impacts.append({
            "asset": asset,
            "direction": "up" if sc > 0 else "down",
            "confidence": min(75, 50 + 10 * abs(sc)),
            "horizon": "days",
        })
    return {
        "relevant": bool(impacts),
        "importance": min(5, 2 + len(hits)),
        "event_type": "+".join(hits),
        "impacts": impacts,
        "reason": "Qaida-based andaza (AI nahi): " + ", ".join(hits),
    }


def analyze(item):
    if client is None:
        return analyze_rules(item)
    prompt = f"Headline: {item['title']}\nSummary: {item['summary']}"
    resp = client.messages.create(
        model=MODEL,
        max_tokens=600,
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    text = resp.content[0].text.strip()
    text = text.replace("```json", "").replace("```", "").strip()
    return json.loads(text)


def send_telegram(msg):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
    try:
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=10
        )
    except Exception as ex:
        print(f"[telegram error] {ex}")


def log_row(item, result):
    new_file = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "title", "link", "importance", "event", "impacts", "reason"])
        w.writerow([
            datetime.now().isoformat(timespec="seconds"),
            item["title"], item["link"], result.get("importance"),
            result.get("event_type"), json.dumps(result.get("impacts", [])),
            result.get("reason"),
        ])


def show(item, result):
    arrows = {"up": "UP  ", "down": "DOWN", "neutral": "FLAT"}
    print("\n" + "=" * 70)
    print(f"[{result.get('importance')}/5] {item['title']}")
    print(f"Event: {result.get('event_type')}")
    for imp in result.get("impacts", []):
        print(f"  {imp['asset']:<14} {arrows.get(imp['direction'], '?')}  "
              f"yaqeen {imp['confidence']}%  ({imp['horizon']})")
    print(f"Wajah: {result.get('reason')}")
    print(item["link"])


def maybe_alert(item, result):
    strong = [i for i in result.get("impacts", [])
              if i["direction"] != "neutral" and i["confidence"] >= ALERT_CONFIDENCE]
    if strong and result.get("importance", 0) >= ALERT_IMPORTANCE:
        lines = [f"{i['asset']}: {i['direction']} ({i['confidence']}%)" for i in strong]
        send_telegram(f"{item['title']}\n" + "\n".join(lines) + f"\n{result.get('reason')}")


def run_once():
    seen = load_seen()
    news = fetch_news()
    fresh = []
    for it in news:
        h = hashlib.md5(it["title"].encode()).hexdigest()
        if h in seen:
            continue
        seen.add(h)
        if looks_relevant(it):
            fresh.append(it)

    print(f"{datetime.now():%H:%M} | {len(news)} khabrein, {len(fresh)} nayi market-related")
    for it in fresh[:MAX_NEW_PER_RUN]:
        try:
            result = analyze(it)
        except Exception as ex:
            print(f"[analysis error] {it['title'][:60]}: {ex}")
            continue
        if result.get("relevant") and result.get("importance", 0) >= MIN_IMPORTANCE:
            show(it, result)
            log_row(it, result)
            maybe_alert(it, result)
    save_seen(seen)


if __name__ == "__main__":
    if "--test" in sys.argv:
        send_telegram("Test: news system chal raha hai.")
    if "--loop" in sys.argv:
        while True:
            run_once()
            time.sleep(CHECK_EVERY_MIN * 60)
    else:
        run_once()
