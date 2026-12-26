import json
import os
import re
import time
import hashlib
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
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
SEEN_FILE = "seen_announcements.json"
STATE_FILE = "macro_alert_state.json"
MAX_SEEN_ITEMS = 3000
RECENT_ALERT_WINDOW_DAYS = 30
CONFLICT_WINDOW_HOURS = 24

SLASH = chr(47)
NTFY_BASE = "https:" + SLASH + SLASH + "ntfy.sh"

RSS_FEEDS = [
    "https:" + SLASH + SLASH + "www.federalreserve.gov" + SLASH + "feeds" + SLASH + "press_all.xml",
    "https:" + SLASH + SLASH + "www.sec.gov" + SLASH + "news" + SLASH + "pressreleases.rss",
    "https:" + SLASH + SLASH + "cointelegraph.com" + SLASH + "rss",
    "https:" + SLASH + SLASH + "bitcoinmagazine.com" + SLASH + "feed",
    "https:" + SLASH + SLASH + "www.theblock.co" + SLASH + "rss",
    "https:" + SLASH + SLASH + "feeds.content.dowjones.io" + SLASH + "public" + SLASH + "rss" + SLASH + "mw_realtimeheadlines",
]

CRYPTO_CONTEXT_WORDS = {
    "bitcoin", "btc", "ethereum", "eth", "solana", "sol", "xrp", "ripple",
    "crypto", "cryptocurrency", "digital asset", "digital assets",
    "stablecoin", "stablecoins", "blockchain", "tokenized", "tokenization",
}

# ============================================================
# EVENT TAXONOMY
# ============================================================
BULLISH_EVENTS = {
    "BANK_CUSTODY_LAUNCH": {
        "keywords": ["custody", "custodial", "bank-grade custody", "institutional custody"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "precedent": "Absa custody BTC (Oct 2026); BNY Mellon custody (2022); Deutsche Bank custody (2026)",
    },
    "BANK_TRADING_INTEGRATION": {
        "keywords": ["bank", "integrat", "trading", "retail", "mobile app", "million customers", "million users"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL", "XRP"],
        "direction": "BUY",
        "precedent": "FNB + VALR (Oct 2026, 9M users); PayPal crypto (2020, 340M users)",
    },
    "EXCHANGE_FUTURES_LAUNCH": {
        "keywords": ["futures", "options", "cme", "cboe", "derivatives", "listed"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "precedent": "CME/CBOE BTC futures (Dec 2017) -> BTC peaked ~$19K then bear",
    },
    "ETF_APPROVAL": {
        "keywords": ["etf", "spot etf", "exchange-traded", "approval", "approved"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL"],
        "direction": "BUY",
        "precedent": "SEC approved 11 spot BTC ETFs (Jan 2024) -> institutional era",
    },
    "CORPORATE_TREASURY_BUY": {
        "keywords": ["treasury", "balance sheet", "purchase", "bought", "acquisition", "strategy", "microstrategy", "corporate"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "BUY",
        "precedent": "MicroStrategy/Tesla (2020-21) -> BTC $8.7K to $69K",
    },
    "SOVEREIGN_ADOPTION": {
        "keywords": ["legal tender", "strategic reserve", "national reserve", "sovereign", "government"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "BUY",
        "precedent": "El Salvador legal tender (Jun 2021); US Strategic Bitcoin Reserve (2025)",
    },
    "REGULATORY_LICENSE_GRANTED": {
        "keywords": ["license", "licence", "vasp", "regulated", "authorized", "fsca", "mica"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "BUY",
        "precedent": "South Africa FSCA licensing (2023+) -> bank integrations (2026)",
    },
    "STABLECOIN_REGULATION_APPROVAL": {
        "keywords": ["stablecoin", "stablecoins", "genius act", "payment stablecoin", "fdic", "occ"],
        "primary_asset": "ETH",
        "secondary_assets": ["SOL", "BTC"],
        "direction": "BUY",
        "precedent": "US stablecoin rulemaking (2025-26) -> institutional settlement rails; net structural positive for ETH/SOL/BTC",
    },
}

BEARISH_EVENTS = {
    "MINER_FEE_SPIKE": {
        "keywords": ["miner fee", "transaction fee", "mining revenue", "hashrate spike"],
        "primary_asset": "BTC",
        "secondary_assets": [],
        "direction": "SELL/WARN",
        "precedent": "CME research: miner revenue per tx spiked 10x+ before 2011, 2013, 2017, 2021 bear markets",
    },
    "LEVERAGE_LIQUIDATION": {
        "keywords": ["liquidation", "liquidations", "leverage", "margin call", "forced selling", "cascade"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH", "SOL"],
        "direction": "SELL/WARN",
        "precedent": "Oct 2025: $19B+ liquidated in one day after BTC peak",
    },
    "ETF_OUTFLOW": {
        "keywords": ["etf outflow", "etf outflows", "net outflow", "net outflows", "redemption", "redemptions"],
        "primary_asset": "BTC",
        "secondary_assets": ["ETH"],
        "direction": "SELL/WARN",
        "precedent": "Sustained spot ETF outflows preceded 2025-26 drawdown",
    },
}

SYSTEM_PROMPT = """
You are a strict macro event classifier for crypto markets. Classify the headline into one predefined event type or NOISE. Never invent probabilities. Never output trade plans.

BULLISH EVENT TYPES:
- BANK_CUSTODY_LAUNCH
- BANK_TRADING_INTEGRATION
- EXCHANGE_FUTURES_LAUNCH
- ETF_APPROVAL
- CORPORATE_TREASURY_BUY
- SOVEREIGN_ADOPTION
- REGULATORY_LICENSE_GRANTED
- STABLECOIN_REGULATION_APPROVAL

BEARISH EVENT TYPES:
- MINER_FEE_SPIKE
- LEVERAGE_LIQUIDATION
- ETF_OUTFLOW

If the headline is routine, ambiguous, or not a concrete institutional adoption/risk event, output exactly:
EVENT_TYPE: NOISE

Otherwise output exactly:
EVENT_TYPE: [type]
ASSET: [BTC / ETH / SOL / XRP / MULTI]
DIRECTION: [BUY / SELL/WARN]
CONFIDENCE: [HIGH / MEDIUM]
REASON: [one short sentence]
"""

# ============================================================
# HTTP / STORAGE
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
    session.headers.update({"User-Agent": "MacroAlphaBot/2.1 (RSS Monitor)"})
    return session

HTTP = build_session()
_GEMINI_CLIENT = None

def get_gemini_client():
    global _GEMINI_CLIENT
    if not GEMINI_API_KEY:
        return None
    if _GEMINI_CLIENT is None:
        _GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY)
    return _GEMINI_CLIENT

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, type(default)) else default
        except Exception:
            return default
    return default

def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)

def _ascii_header(text):
    return (text or "").replace("\u2014", "-").replace("\u2013", "-").encode("ascii", "ignore").decode("ascii").strip()

def send_push(title, message, link="", tags="rotating_light,chart_with_upwards_trend", priority="urgent"):
    url = NTFY_BASE + SLASH + NTFY_TOPIC
    headers = {
        "Title": _ascii_header(title),
        "Priority": priority,
        "Tags": tags,
    }
    if link and link.startswith("http"):
        headers["Click"] = link
        headers["Actions"] = f"view, Read Article, {link}"
    try:
        r = HTTP.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
        r.raise_for_status()
        print(f"[PUSH SENT] {headers['Title']}")
    except Exception as e:
        print(f"[PUSH ERROR] {e}")

# ============================================================
# TEXT HELPERS
# ============================================================
def strip_html(text):
    return re.sub(r"<[^>]+>", " ", text or "").strip()

def _keyword_hit(keyword, text):
    kw = keyword.lower().strip()
    if kw == "integrat":
        return bool(re.search(r"\bintegrat\w*\b", text))
    return bool(re.search(r"\b" + re.escape(kw) + r"\b", text))

def _has_crypto_context(text):
    return any(_keyword_hit(w, text) for w in CRYPTO_CONTEXT_WORDS)

def _uid_for(entry):
    for key in ("id", "link", "title"):
        v = (entry.get(key) or "").strip()
        if v:
            return v
    return hashlib.sha1(repr(entry).encode("utf-8", "ignore")).hexdigest()

# ============================================================
# CLASSIFICATION (title-weighted, no single-word bearish trigger)
# ============================================================
def classify_event(title, summary):
    title_text = strip_html(title).lower()
    summary_text = strip_html(summary).lower()

    if not title_text:
        return None

    # Rule-based requires crypto context in TITLE
    if not _has_crypto_context(title_text):
        return None

    best = None
    best_score = 0
    best_polarity = None

    # 1) Stablecoin regulatory approval explicit guard (prevents FDIC/outflow misclass)
    stable_title_hits = sum(1 for k in BULLISH_EVENTS["STABLECOIN_REGULATION_APPROVAL"]["keywords"] if _keyword_hit(k, title_text))
    approval_hit = any(_keyword_hit(k, title_text) for k in ("approve", "approval", "approved", "final rule", "implementing", "genius act"))
    if stable_title_hits >= 1 and approval_hit:
        cfg = BULLISH_EVENTS["STABLECOIN_REGULATION_APPROVAL"]
        return {
            "event_type": "STABLECOIN_REGULATION_APPROVAL",
            "direction": cfg["direction"],
            "primary_asset": cfg["primary_asset"],
            "secondary_assets": cfg["secondary_assets"],
            "precedent": cfg["precedent"],
            "confidence": "HIGH",
        }

    # 2) Score all events, title hits weighted 2x
    for polarity, catalog in (("bullish", BULLISH_EVENTS), ("bearish", BEARISH_EVENTS)):
        for etype, cfg in catalog.items():
            title_hits = sum(1 for kw in cfg["keywords"] if _keyword_hit(kw, title_text))
            summary_hits = sum(1 for kw in cfg["keywords"] if _keyword_hit(kw, summary_text))
            distinct_total = title_hits + summary_hits
            score = title_hits * 2 + summary_hits

            # Bearish: must have at least 1 title hit AND 2 total distinct hits, or 3 summary hits
            if polarity == "bearish":
                if not ((title_hits >= 1 and distinct_total >= 2) or summary_hits >= 3):
                    continue
            else:
                if not (title_hits >= 2 or (title_hits >= 1 and distinct_total >= 3) or score >= 4):
                    continue

            if score > best_score:
                best_score = score
                best = (etype, cfg, polarity)

    if not best:
        return None

    etype, cfg, polarity = best
    return {
        "event_type": etype,
        "direction": cfg["direction"],
        "primary_asset": cfg["primary_asset"],
        "secondary_assets": cfg.get("secondary_assets", []),
        "precedent": cfg["precedent"],
        "confidence": "HIGH" if best_score >= 4 else "MEDIUM",
    }

def gemini_fallback(title, summary, link):
    client = get_gemini_client()
    if not client:
        return None
    title_clean = strip_html(title)[:200]
    summary_clean = strip_html(summary)[:800]
    prompt = f"{SYSTEM_PROMPT}\n\nHEADLINE: {title_clean}\nSUMMARY: {summary_clean}\nLINK: {link}"
    try:
        resp = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        text = (getattr(resp, "text", "") or "").strip()
        if not text or "NOISE" in text.upper() and "EVENT_TYPE" not in text.upper():
            return None
        result = {}
        for line in text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                result[k.strip().upper()] = v.strip()
        etype = result.get("EVENT_TYPE", "NOISE").upper()
        if etype == "NOISE" or not etype:
            return None
        direction = result.get("DIRECTION", "").upper()
        if direction not in ("BUY", "SELL/WARN"):
            return None
        asset = result.get("ASSET", "BTC").upper()
        if asset not in ("BTC", "ETH", "SOL", "XRP", "MULTI"):
            asset = "BTC"
        return {
            "event_type": etype,
            "direction": direction,
            "primary_asset": "BTC" if asset == "MULTI" else asset,
            "secondary_assets": [],
            "precedent": f"Gemini AI: {result.get('REASON', 'institutional event')}",
            "confidence": result.get("CONFIDENCE", "MEDIUM").upper(),
        }
    except Exception as e:
        print(f"[GEMINI ERROR] {e}")
        return None

# ============================================================
# AVOID / CONFLICT FILTER
# ============================================================
def should_avoid(asset, event_type, direction, state):
    asset_state = state.get(asset, {})
    last_alerts = asset_state.get("recent_alerts", [])
    now = time.time()
    cutoff_30d = now - RECENT_ALERT_WINDOW_DAYS * 86400
    cutoff_24h = now - CONFLICT_WINDOW_HOURS * 3600
    recent = [a for a in last_alerts if a.get("ts", 0) > cutoff_30d]

    # Same event type in 30d -> avoid chasing
    if any(a.get("event_type") == event_type for a in recent):
        return True, f"Similar event ({event_type}) already alerted within {RECENT_ALERT_WINDOW_DAYS}d"

    # Opposite direction within 24h -> conflict, downgrade to watch only
    opposite = "SELL/WARN" if direction == "BUY" else "BUY"
    if any(a.get("direction") == opposite and a.get("ts", 0) > cutoff_24h for a in recent):
        return True, f"Conflicting opposite signal within {CONFLICT_WINDOW_HOURS}h - watch only"

    # Overexposure: 2+ BUY alerts in 30d
    recent_buys = [a for a in recent if a.get("direction") == "BUY"]
    if len(recent_buys) >= 2:
        return True, f"{asset} already has {len(recent_buys)} BUY alerts in {RECENT_ALERT_WINDOW_DAYS}d"

    return False, ""

# ============================================================
# MAIN PASS
# ============================================================
def run_single_pass():
    print(f"Starting Macro Alpha Bot v2.1 at {datetime.now(timezone.utc).isoformat()}")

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
            for entry in getattr(feed, "entries", []):
                uid = _uid_for(entry)
                if uid and uid not in seen_set:
                    seen_set.add(uid)
                    seen_list.append(uid)
                    if not is_first_run:
                        title = strip_html(entry.get("title", ""))
                        summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
                        link = (entry.get("link") or "").strip()
                        if title:
                            new_items.append((title, summary, link, url))
        except Exception as e:
            print(f"[FEED ERROR] {url}: {e}")

    save_json(SEEN_FILE, seen_list[-MAX_SEEN_ITEMS:])

    if is_first_run:
        print(f"Baseline indexed: {len(seen_list)} items. Waiting for institutional events...")
        return

    for title, summary, link, source in new_items:
        print(f"\n[EVAL] {title[:100]}")
        title_clean = strip_html(title)
        summary_clean = strip_html(summary)
        title_lower = title_clean.lower()

        event = classify_event(title_clean, summary_clean)

        # Gemini fallback only if title looks institutional AND crypto-related in title
        if not event and _has_crypto_context(title_lower):
            institutional_hints = [
                "bank", "custody", "etf", "futures", "license", "licence",
                "reserve", "treasury", "million users", "million customers", "billion",
            ]
            if any(_keyword_hit(h, title_lower) for h in institutional_hints):
                event = gemini_fallback(title_clean, summary_clean, link)

        if not event:
            print("  -> NOISE (no alert)")
            continue

        primary = event["primary_asset"]
        direction = event["direction"]

        avoid, avoid_reason = should_avoid(primary, event["event_type"], direction, state)
        if avoid:
            print(f"  -> SUPPRESSED: {avoid_reason}")
            continue

        if direction == "BUY":
            title_push = f"INSTITUTIONAL BUY SIGNAL: {primary} ({event['event_type']})"
            tags = "white_check_mark,rocket"
            why_text = (
                f"This event type has historically preceded sustained institutional capital inflow into {primary}. "
                f"The adoption sequence (infrastructure -> custody -> distribution -> ETF/sovereign) mirrors prior major waves."
            )
            action_text = (
                "- Spot accumulation focus, size 1-3% portfolio risk.\n"
                "- Set invalidation stop below recent consolidation low; scale out into strength.\n"
                "- Do not chase if already up >30% in 7 days."
            )
        else:
            title_push = f"BEARISH WARNING: {primary} ({event['event_type']})"
            tags = "warning,rotating_light"
            why_text = (
                f"This risk signal has historically preceded sharp volatility, liquidity stress, or multi-week drawdowns in {primary}."
            )
            action_text = (
                "- Reduce leverage immediately and tighten trailing stops on open positions.\n"
                "- Avoid fresh entries until the risk precursor clears."
            )

        sec_str = f" + {','.join(event['secondary_assets'])}" if event.get("secondary_assets") else ""
        body = (
            f"EVENT: {event['event_type']}\n"
            f"ASSET: {primary}{sec_str}\n"
            f"DIRECTION: {direction}\n"
            f"CONFIDENCE: {event['confidence']}\n"
            f"HEADLINE: {title_clean}\n"
            f"SOURCE: {source}\n"
            f"LINK: {link}\n\n"
            f"HISTORICAL PRECEDENT:\n{event['precedent']}\n\n"
            f"WHY THIS MATTERS:\n{why_text}\n\n"
            f"WHAT TO DO:\n{action_text}\n\n"
            f"AVOID/CONFLICT FILTER: PASSED\n"
            f"NOT FINANCIAL ADVICE - verify on-chain and chart before acting."
        )

        send_push(title_push, body, link=link, tags=tags, priority="urgent")

        asset_state = state.setdefault(primary, {"recent_alerts": []})
        asset_state["recent_alerts"].append({
            "event_type": event["event_type"],
            "direction": direction,
            "ts": time.time(),
            "headline": title_clean[:200],
        })
        cutoff = time.time() - RECENT_ALERT_WINDOW_DAYS * 86400
        asset_state["recent_alerts"] = [a for a in asset_state["recent_alerts"] if a.get("ts", 0) > cutoff]
        save_json(STATE_FILE, state)

    print("Macro Alpha Bot v2.1 pass complete.")


if __name__ == "__main__":
    run_single_pass()
