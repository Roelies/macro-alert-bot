import json
import os
import re
import time
from datetime import datetime, timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import feedparser
from google import genai

# ============================================================
# CONFIG
# ============================================================
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
NTFY_TOPIC = "gordo_macro_alpha_8842"
SEEN_FILE = "seen_announcements.json"
STATE_FILE = "macro_alert_state.json"
MAX_SEEN_ITEMS = 3000
RECENT_ALERT_WINDOW_DAYS = 30

SLASH = chr(47)
NTFY_BASE = "https:" + SLASH + SLASH + "ntfy.sh"

RSS_FEEDS = [
    # Central banks / regulators
    "https:" + SLASH + SLASH + "www.federalreserve.gov" + SLASH + "feeds" + SLASH + "press_all.xml",
    "https:" + SLASH + SLASH + "www.sec.gov" + SLASH + "news" + SLASH + "pressreleases.rss",
    # Crypto institutional news
    "https:" + SLASH + SLASH + "cointelegraph.com" + SLASH + "rss",
    "https:" + SLASH + SLASH + "bitcoinmagazine.com" + SLASH + "feed",
    "https:" + SLASH + SLASH + "www.theblock.co" + SLASH + "rss",
    # Traditional finance macro
    "https:" + SLASH + SLASH + "feeds.content.dowjones.io" + SLASH + "public" + SLASH + "rss" + SLASH + "mw_realtimeheadlines",
]

CRYPTO_CONTEXT_WORDS = {
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "ripple",
    "crypto", "cryptocurrency", "digital asset", "digital assets", "stablecoin", "blockchain",
}

# ============================================================
# EVENT TAXONOMY (only these can trigger alerts)
# ============================================================
BULLISH_EVENTS = {
    "BANK_CUSTODY_LAUNCH": {
        "keywords": ["custody", "custodial", "bank-grade custody", "institutional custody"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "historical_precedent": "Absa custody BTC (Oct 2026); BNY Mellon custody (2022); Deutsche Bank custody (2026)",
    },
    "BANK_TRADING_INTEGRATION": {
        "keywords": ["bank", "integrat", "trading", "retail", "mobile app", "million customers", "million users"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL", "XRP"],
        "direction": "BUY",
        "historical_precedent": "FNB + VALR (Oct 2026, 9M users); PayPal crypto (2020, 340M users)",
    },
    "EXCHANGE_FUTURES_LAUNCH": {
        "keywords": ["futures", "options", "cme", "cboe", "derivatives", "listed"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "historical_precedent": "CME/CBOE BTC futures (Dec 2017) -> BTC peaked ~$19K then bear",
    },
    "ETF_APPROVAL": {
        "keywords": ["etf", "spot etf", "exchange-traded", "approval", "approved"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL"],
        "direction": "BUY",
        "historical_precedent": "SEC approved 11 spot BTC ETFs (Jan 2024) -> institutional era",
    },
    "CORPORATE_TREASURY_BUY": {
        "keywords": ["treasury", "balance sheet", "purchase", "bought", "acquisition", "strategy", "microstrategy", "corporate"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "BUY",
        "historical_precedent": "MicroStrategy/Tesla (2020-21) -> BTC $8.7K to $69K",
    },
    "SOVEREIGN_ADOPTION": {
        "keywords": ["legal tender", "strategic reserve", "national reserve", "sovereign", "country", "government"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "BUY",
        "historical_precedent": "El Salvador legal tender (Jun 2021); US Strategic Bitcoin Reserve (2025)",
    },
    "REGULATORY_LICENSE_GRANTED": {
        "keywords": ["license", "licence", "vasp", "regulated", "authorized", "fsca", "mica"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "historical_precedent": "South Africa FSCA licensing (2023+) -> bank integrations (2026)",
    },
}

BEARISH_EVENTS = {
    "MINER_FEE_SPIKE": {
        "keywords": ["miner fee", "transaction fee", "mining revenue", "hashrate spike"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "SELL/WARN",
        "historical_precedent": "CME research: miner revenue per tx spiked 10x+ before 2011, 2013, 2017, 2021 bear markets",
    },
    "LEVERAGE_LIQUIDATION": {
        "keywords": ["liquidation", "liquidations", "leverage", "margin call", "forced selling", "cascade"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL"],
        "direction": "SELL/WARN",
        "historical_precedent": "Oct 2025: $19B+ liquidated in one day after BTC peak",
    },
    "ETF_OUTFLOW": {
        "keywords": ["etf outflow", "etf outflows", "net outflow", "net outflows", "redemption"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "SELL/WARN",
        "historical_precedent": "Sustained spot ETF outflows preceded 2025-26 drawdown",
    },
}

# ============================================================
# GEMINI PROMPT (structured, not vague)
# ============================================================
SYSTEM_PROMPT = """
You are a macro event classifier for crypto markets. Your ONLY job is to classify an incoming headline into one of the predefined event types, or NOISE.

RULES:
1. If the headline matches a BULLISH_EVENT pattern AND the source involves a verified market mover (major bank, top exchange, regulator, sovereign government, listed company with >$1B market cap), output the event type and asset mapping.
2. If the headline matches a BEARISH_EVENT pattern, output SELL/WARN with the event type.
3. Everything else (routine Fed speech, minor CPI, analyst price prediction, obscure memecoin listing, small hack) = NOISE. Output ONLY:
EVENT_TYPE: NOISE
4. Do NOT invent probabilities. Do NOT output trade plans. Just classify.

BULLISH EVENT TYPES:
- BANK_CUSTODY_LAUNCH: bank launches institutional crypto custody
- BANK_TRADING_INTEGRATION: bank integrates crypto trading for retail users
- EXCHANGE_FUTURES_LAUNCH: major exchange launches futures/options on asset
- ETF_APPROVAL: regulator approves spot ETF
- CORPORATE_TREASURY_BUY: listed company adds asset to balance sheet
- SOVEREIGN_ADOPTION: country makes asset legal tender or strategic reserve
- REGULATORY_LICENSE_GRANTED: regulator grants crypto license to major provider

BEARISH EVENT TYPES:
- MINER_FEE_SPIKE: miner revenue per transaction spikes sharply
- LEVERAGE_LIQUIDATION: major leverage liquidation cascade
- ETF_OUTFLOW: sustained spot ETF net outflows

OUTPUT FORMAT (exact):
EVENT_TYPE: [type or NOISE]
ASSET: [BTC / ETH / SOL / XRP / MULTI]
DIRECTION: [BUY / SELL/WARN / NOISE]
CONFIDENCE: [HIGH / MEDIUM / LOW]
REASON: [one sentence]
"""

# ============================================================
# RESILIENT HTTP & STORAGE HELPERS
# ============================================================
def build_session():
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.8,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.headers.update({"User-Agent": "MacroAlphaBot/2.0 (RSS Monitor)"})
    return session

HTTP = build_session()
_GEMINI_CLIENT = None

def get_gemini_client():
    global _GEMINI_CLIENT
    if not GEMINI_API_KEY or GEMINI_API_KEY == "YOUR_KEY_HERE":
        return None
    if _GEMINI_CLIENT is None:
        _GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY)
    return _GEMINI_CLIENT

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

def send_push(title, message, link="", tags="rotating_light,chart_with_upwards_trend", priority="urgent"):
    url = NTFY_BASE + SLASH + NTFY_TOPIC
    safe_title = (
        title.replace("\u2014", "-")
        .replace("\u2013", "-")
        .encode("ascii", "ignore")
        .decode("ascii")
        .strip()
    )
    headers = {
        "Title": safe_title,
        "Priority": priority,
        "Tags": tags,
    }
    if link and link.startswith("http"):
        headers["Click"] = link
        headers["Actions"] = f"view, Read Article, {link}"
    try:
        r = HTTP.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
        r.raise_for_status()
        print(f"[PUSH SENT] {safe_title}")
    except Exception as e:
        print(f"[PUSH ERROR] {e}")


# ============================================================
# EVENT CLASSIFICATION (rule-based first, Gemini fallback)
# ============================================================
def _keyword_hit(keyword, text):
    kw = keyword.lower().strip()
    if kw == "integrat":
        return bool(re.search(r"\bintegrat\w*\b", text))
    return bool(re.search(r"\b" + re.escape(kw) + r"\b", text))

def _has_crypto_context(text):
    return any(_keyword_hit(w, text) for w in CRYPTO_CONTEXT_WORDS)

def classify_event(title, summary):
    text = re.sub(r"<[^>]+>", " ", f"{title} {summary}").lower()
    if not _has_crypto_context(text):
        return None

    # Check bearish first (warnings take priority)
    for etype, cfg in BEARISH_EVENTS.items():
        matches = [kw for kw in cfg["keywords"] if _keyword_hit(kw, text)]
        if matches:
            return {
                "event_type": etype,
                "direction": cfg["direction"],
                "primary_asset": cfg["primary_asset"],
                "secondary_assets": cfg.get("secondary_assets", []),
                "precedent": cfg["historical_precedent"],
                "confidence": "HIGH" if len(matches) >= 2 else "MEDIUM",
            }

    # Check bullish (require at least 2 distinct keyword hits + crypto context)
    for etype, cfg in BULLISH_EVENTS.items():
        matches = [kw for kw in cfg["keywords"] if _keyword_hit(kw, text)]
        if len(matches) >= 2:
            return {
                "event_type": etype,
                "direction": cfg["direction"],
                "primary_asset": cfg["primary_asset"],
                "secondary_assets": cfg.get("secondary_assets", []),
                "precedent": cfg["historical_precedent"],
                "confidence": "HIGH" if len(matches) >= 3 else "MEDIUM",
            }

    return None

def gemini_fallback(title, summary, link):
    client = get_gemini_client()
    if not client:
        return None

    clean_summary = re.sub(r"<[^>]+>", " ", summary or "")[:800]
    prompt = f"{SYSTEM_PROMPT}\n\nHEADLINE: {title}\nSUMMARY: {clean_summary}\nLINK: {link}"
    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
        )
        text = (resp.text or "").strip()
        if "NOISE" in text.upper() and "EVENT_TYPE" not in text.upper():
            return None

        result = {}
        for line in text.split("\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                result[k.strip().upper()] = v.strip()

        etype = result.get("EVENT_TYPE", "NOISE").upper()
        if etype == "NOISE" or not etype:
            return None

        reason = result.get("REASON", "Gemini-classified institutional event")
        return {
            "event_type": etype,
            "direction": result.get("DIRECTION", "BUY").upper(),
            "primary_asset": result.get("ASSET", "BTC").upper(),
            "secondary_assets": [],
            "precedent": f"Gemini AI: {reason}",
            "confidence": result.get("CONFIDENCE", "MEDIUM").upper(),
        }
    except Exception as e:
        print(f"[GEMINI ERROR] {e}")
        return None

# ============================================================
# AVOID FILTER
# ============================================================
def should_avoid(asset, event_type, state):
    asset_state = state.get(asset, {})
    last_alerts = asset_state.get("recent_alerts", [])

    cutoff = time.time() - RECENT_ALERT_WINDOW_DAYS * 86400
    recent_same = [
        a for a in last_alerts
        if a.get("event_type") == event_type and a.get("ts", 0) > cutoff
    ]
    if recent_same:
        return True, f"Similar event ({event_type}) already alerted within {RECENT_ALERT_WINDOW_DAYS}d - avoid chasing"

    recent_buys = [
        a for a in last_alerts
        if a.get("direction") == "BUY" and a.get("ts", 0) > cutoff
    ]
    if len(recent_buys) >= 2:
        return True, f"Asset {asset} already has {len(recent_buys)} BUY alerts in {RECENT_ALERT_WINDOW_DAYS}d - avoid overexposure"

    return False, ""

# ============================================================
# MAIN PASS
# ============================================================
def run_single_pass():
    print(f"Starting Macro Alpha Bot v2 at {datetime.now(timezone.utc).isoformat()}")
    seen_list = load_json(SEEN_FILE, [])
    seen_set = set(seen_list)
    state = load_json(STATE_FILE, {})
    is_first_run = len(seen_list) == 0

    new_items = []

    for url in RSS_FEEDS:
        try:
            resp = HTTP.get(url, timeout=15)
            if resp.status_code != 200:
                print(f"[FEED HTTP {resp.status_code}] {url}")
                continue
            feed = feedparser.parse(resp.content)
            for entry in feed.entries:
                uid = entry.get("id") or entry.get("link") or entry.get("title", "")
                if uid and uid not in seen_set:
                    seen_set.add(uid)
                    seen_list.append(uid)
                    if not is_first_run:
                        title = (entry.get("title") or "").strip()
                        summary = (entry.get("summary") or "").strip()
                        link = (entry.get("link") or "").strip()
                        new_items.append((title, summary, link, url))
        except Exception as e:
            print(f"[FEED ERROR] {url}: {e}")

    save_json(SEEN_FILE, seen_list[-MAX_SEEN_ITEMS:])

    if is_first_run:
        print(f"Baseline indexed: {len(seen_list)} items. Waiting for institutional events...")
        return

    for title, summary, link, source in new_items:
        print(f"\n[EVAL] {title[:100]}")
        clean_text = re.sub(r"<[^>]+>", " ", f"{title} {summary}").lower()

        # Rule-based classification
        event = classify_event(title, summary)

        # Fallback to Gemini only if headline looks institutional AND crypto-related
        if not event and _has_crypto_context(clean_text):
            institutional_hints = [
                "bank", "custody", "etf", "futures", "license", "licence",
                "reserve", "treasury", "million users", "million customers", "billion",
            ]
            if any(_keyword_hit(h, clean_text) for h in institutional_hints):
                event = gemini_fallback(title, summary, link)

        if not event:
            print("  -> NOISE (no alert)")
            continue

        primary = event["primary_asset"]
        avoid, avoid_reason = should_avoid(primary, event["event_type"], state)
        if avoid:
            print(f"  -> AVOID: {avoid_reason}")
            continue

        direction = event["direction"]
        if direction == "BUY":
            title_push = f"INSTITUTIONAL BUY SIGNAL: {primary} ({event['event_type']})"
            tags = "white_check_mark,rocket"
            why_text = (
                f"This event type has historically preceded sustained institutional capital inflow "
                f"into {primary}. The sequence (infrastructure -> custody -> distribution -> ETF/sovereign) "
                f"mirrors prior major adoption waves."
            )
            action_text = (
                f"- Spot accumulation focus, size 1-3% portfolio risk.\n"
                f"- Place invalidation stop below recent consolidation low and scale out into strength."
            )
        else:
            title_push = f"BEARISH WARNING: {primary} ({event['event_type']})"
            tags = "warning,rotating_light"
            why_text = (
                f"This risk signal has historically preceded sharp volatility, liquidity stress, "
                f"or multi-week drawdowns in {primary}."
            )
            action_text = (
                f"- Reduce leverage immediately and tighten trailing stops on open positions.\n"
                f"- Avoid fresh entries until the risk precursor clears."
            )

        sec_str = f" + {','.join(event['secondary_assets'])}" if event.get("secondary_assets") else ""
        body = (
            f"EVENT: {event['event_type']}\n"
            f"ASSET: {primary}{sec_str}\n"
            f"DIRECTION: {direction}\n"
            f"CONFIDENCE: {event['confidence']}\n"
            f"HEADLINE: {title}\n"
            f"SOURCE: {source}\n"
            f"LINK: {link}\n\n"
            f"HISTORICAL PRECEDENT:\n{event['precedent']}\n\n"
            f"WHY THIS MATTERS:\n{why_text}\n\n"
            f"WHAT TO DO:\n{action_text}\n\n"
            f"AVOID FILTER: PASSED (no recent same-type alert, no overexposure)\n"
            f"NOT FINANCIAL ADVICE - verify on-chain and chart before acting."
        )

        send_push(title_push, body, link=link, tags=tags, priority="urgent")

        asset_state = state.setdefault(primary, {"recent_alerts": []})
        asset_state["recent_alerts"].append({
            "event_type": event["event_type"],
            "direction": direction,
            "ts": time.time(),
            "headline": title[:200],
        })
        cutoff = time.time() - RECENT_ALERT_WINDOW_DAYS * 86400
        asset_state["recent_alerts"] = [
            a for a in asset_state["recent_alerts"] if a.get("ts", 0) > cutoff
        ]
        save_json(STATE_FILE, state)

    print("Macro Alpha Bot v2 pass complete.")

if __name__ == "__main__":
    run_single_pass()
