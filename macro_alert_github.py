import json
import os
import requests
import feedparser
from google import genai

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
NTFY_TOPIC = "gordo_macro_alpha_8842"
SEEN_FILE = "seen_announcements.json"

SLASH = chr(47)

RSS_FEEDS = [
    "https:" + SLASH + SLASH + "www.federalreserve.gov" + SLASH + "feeds" + SLASH + "press_all.xml",
    "https:" + SLASH + SLASH + "www.sec.gov" + SLASH + "news" + SLASH + "pressreleases.rss",
    "https:" + SLASH + SLASH + "cointelegraph.com" + SLASH + "rss",
    "https:" + SLASH + SLASH + "feeds.content.dowjones.io" + SLASH + "public" + SLASH + "rss" + SLASH + "mw_realtimeheadlines"
]

SYSTEM_PROMPT = """
Act as an elite quantitative macro strategist, event-driven algorithmic trader, and financial historian. Evaluate the incoming primary-source announcement, cross-reference it against historical market precedents, calculate the statistical probability of a major market shift, and generate an actionable trade alert ONLY if the probability is 75% or higher.

Execute these 3 Mandatory Verification Steps:
1. Primary-Source & Catalyst Verification: Confirm whether the announcement represents a concrete policy shift, major token launch, regulatory ruling, central bank action, or geopolitical shock from a verified market mover (e.g., US President, Fed Chair, SEC, sovereign funds, major tech/crypto founders). Ignore routine commentary or unverified noise.
2. Historical Precedent Backtest: Identify the closest historical analogs (e.g., Trump meme coin launch in Jan 2025, FOMC rate pivots, spot ETF approvals, geopolitical oil shocks). Measure how specific symbols reacted over 1-hour, 24-hour, and 7-day windows.
3. Probability Threshold Gate (75% Minimum): Calculate the historical probability that an announcement of this magnitude triggers a significant directional move (>2% in equities/gold/oil or >5% in crypto).

CRITICAL GATE RULE:
If the calculated probability of a major market shift is BELOW 75%, output ONLY:
NO ALERT

If the probability is 75% OR HIGHER, output the alert cleanly in this exact format:
SOURCE & ANNOUNCEMENT: [Who said/released it & exact summary]
HISTORIC SHIFT PROBABILITY: [XX%]
WHY IT MATTERS: [2 crisp sentences on structural impact]
HISTORICAL PRECEDENT: [1-2 past events, dates, and exact asset moves]
AFFECTED SYMBOLS & SIGNALS:
- [Symbol 1, e.g., BTC-USD / XAUUSD / USO / SPY]: [BUY / SELL] - [Rationale]
- [Symbol 2]: [BUY / SELL] - [Rationale]
EXPECTED OUTCOME (24H-7D): [Projected move based on historical analogs]
EXIT PLAN:
- Sizing: 1% to 3% max portfolio risk
- Stop-Loss: [Exact % invalidation level]
- Take-Profit 1: [Sell 50% at +X%]
- Take-Profit 2: [Exit remaining 50% at +Y% or trailing stop]
"""

client = genai.Client(api_key=GEMINI_API_KEY)

def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()

def save_seen(seen_set):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen_set), f, indent=2)

def send_push_notification(title, message):
    url = "https:" + SLASH + SLASH + "ntfy.sh" + SLASH + NTFY_TOPIC
    headers = {
        "Title": title.encode("utf-8"),
        "Priority": "urgent",
        "Tags": "rotating_light,chart_with_upwards_trend"
    }
    response = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
    response.raise_for_status()
    print("Push notification delivered successfully.")

def evaluate_announcement(title, summary, link):
    prompt = f"{SYSTEM_PROMPT}\n\nINCOMING DATA:\nTitle: {title}\nSummary: {summary}\nLink: {link}"
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt
        )
        return response.text.strip()
    except Exception as e:
        print(f"[Gemini API Error]: {e}")
        return "NO ALERT"

def run_single_pass():
    seen = load_seen()
    is_first_run = len(seen) == 0

    for url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries:
                uid = entry.get("id", entry.get("link", entry.get("title", "")))
                if uid and uid not in seen:
                    seen.add(uid)
                    if not is_first_run:
                        title = entry.get("title", "")
                        summary = entry.get("summary", "")
                        link = entry.get("link", "")
                        print(f"Evaluating: {title}")

                        result = evaluate_announcement(title, summary, link)
                        if not result.startswith("NO ALERT"):
                            print(">>> HIGH-PROBABILITY ALERT TRIGGERED!")
                            send_push_notification("MARKET-MOVING CATALYST (>=75%)", result)
        except Exception as e:
            print(f"[Feed Error] {url}: {e}")

    save_seen(seen)
    if is_first_run:
        print(f"Initial baseline indexed ({len(seen)} items).")

if __name__ == "__main__":
    run_single_pass()
