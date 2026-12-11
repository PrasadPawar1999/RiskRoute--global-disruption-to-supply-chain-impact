"""
Phase 3b: collect news signals from GDELT.

GDELT monitors world news in 65 languages. Free, no API key.
We don't store every article. For each supply-chain TOPIC we ask:
"how much news is there about this in the last 7 days?"
More articles from more different websites = stronger, more reliable signal.

Each topic is linked in advance to the ports/chokepoints it concerns,
so a news signal about the Red Sea is linked to Bab-el-Mandeb and Suez.

Run from the project root:
    python src/collect_gdelt.py
GDELT allows one request every 5 seconds, so this takes ~2 minutes.
"""
import time
from datetime import date, datetime

import requests

from events_store import save_events

API_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
TIMESPAN = "7d"
MIN_ARTICLES = 3          # fewer than this = noise, no event created
PAUSE_SECONDS = 10        # GDELT rate limit: max 1 request per 5 s (we stay well under)
RATE_LIMIT_WAITS = [30, 60, 120]   # seconds to wait after being rate-limited
HEADERS = {"User-Agent": "RiskRoute/0.1 (supply chain risk portfolio project)"}


class RateLimited(Exception):
    """GDELT keeps refusing: stop instead of hammering it."""

# Each topic: GDELT query, linked nodes, event type, severity if real (1–5),
# country (for topics not tied to a node)
TOPICS = {
    "red_sea": {
        "label": "Red Sea / Bab-el-Mandeb shipping security",
        "query": '("Red Sea" OR "Bab el-Mandeb" OR Houthi) (shipping OR vessel OR tanker OR "container ship")',
        "nodes": ["CP_BAB", "CP_SUEZ"], "type": "conflict", "severity": 5,
    },
    "suez": {
        "label": "Suez Canal disruption",
        "query": '"Suez Canal" (closure OR blocked OR disruption OR delays OR diversion)',
        "nodes": ["CP_SUEZ"], "type": "canal_restriction", "severity": 4,
    },
    "taiwan_strait": {
        "label": "Taiwan Strait tensions",
        "query": '"Taiwan Strait" (blockade OR "military drills" OR shipping OR exercise)',
        "nodes": ["CP_TAIWAN", "PORT_KHH"], "type": "conflict", "severity": 5,
    },
    "malacca": {
        "label": "Strait of Malacca disruption",
        "query": '("Strait of Malacca" OR "Malacca Strait") (piracy OR collision OR congestion OR disruption)',
        "nodes": ["CP_MALACCA"], "type": "other", "severity": 3,
    },
    "china_ports": {
        "label": "Chinese port congestion or closure",
        "query": '(Shanghai OR Shenzhen OR Yantian OR Ningbo) port (congestion OR closure OR suspended OR typhoon)',
        "nodes": ["PORT_SHA", "PORT_SZX"], "type": "port_congestion", "severity": 3,
    },
    "eu_ports": {
        "label": "North European port strikes or congestion",
        "query": '(Rotterdam OR Hamburg OR Gdansk) port (strike OR congestion OR closure)',
        "nodes": ["PORT_RTM", "PORT_HAM", "PORT_GDN"], "type": "port_congestion", "severity": 3,
    },
    "rail_sanctions": {
        "label": "Sanctions or closures on China–Europe rail via Russia/Belarus",
        "query": '(Belarus OR Russia) (rail OR railway OR freight) (sanctions OR "border closure" OR transit)',
        "nodes": ["RAIL_MOSCOW", "BORDER_BREST"], "type": "sanction", "severity": 4,
    },
    "pl_by_border": {
        "label": "Poland–Belarus border crossing closure",
        "query": '(Poland Belarus) border (closure OR closed OR crossing) (freight OR trucks OR rail)',
        "nodes": ["BORDER_BREST"], "type": "trade_policy", "severity": 4,
    },
    "china_export_controls": {
        "label": "Chinese export controls on chips and critical minerals",
        "query": 'China "export controls" (semiconductor OR chips OR gallium OR germanium OR "rare earth")',
        "nodes": [], "country": "CHN", "type": "trade_policy", "severity": 4,
    },
}


def fetch_articles(query: str) -> list[dict]:
    params = {
        "query": f"{query} sourcelang:english",
        "mode": "ArtList",
        "format": "json",
        "maxrecords": 250,
        "timespan": TIMESPAN,
        "sort": "DateDesc",
    }
    for wait in [0] + RATE_LIMIT_WAITS:
        if wait:
            print(f"   ⏳ GDELT is rate-limiting us, waiting {wait} s...")
            time.sleep(wait)
        resp = requests.get(API_URL, params=params, headers=HEADERS, timeout=60)
        body = resp.text.strip()
        if resp.ok and body.startswith("{"):
            return resp.json().get("articles", [])
        if "limit requests" not in body:
            # Not a rate limit: probably the query itself was rejected
            print(f"   ❗ GDELT rejected the query: {body[:100]!r}")
            return []
    raise RateLimited()


def likelihood_from_volume(n: int) -> int:
    """More coverage = more likely the disruption is real and ongoing."""
    if n >= 75:
        return 5
    if n >= 20:
        return 4
    if n >= 5:
        return 3
    return 2


def confidence_from_sources(domains: int) -> float:
    """Many independent websites reporting it = higher confidence."""
    return round(min(0.85, 0.30 + 0.03 * domains), 2)


def parse_seendate(value: str):
    # GDELT format: 20261130T101500Z
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").date()
    except (TypeError, ValueError):
        return None


def to_event(topic_id: str, topic: dict, articles: list[dict]) -> dict | None:
    if len(articles) < MIN_ARTICLES:
        return None
    domains = {a.get("domain") for a in articles if a.get("domain")}
    dates = [d for d in (parse_seendate(a.get("seendate")) for a in articles) if d]
    headlines = "\n".join(f"- {a.get('title', '').strip()} ({a.get('domain')})"
                          for a in articles[:5])
    return {
        "source": "GDELT",
        # One event per topic per day: re-running today updates it,
        # tomorrow's run creates a new one (so we keep a history)
        "source_event_id": f"{topic_id}_{date.today().isoformat()}",
        "event_type": topic["type"],
        "title": f"News signal: {topic['label']} ({len(articles)} articles in {TIMESPAN})",
        "description": f"Latest headlines:\n{headlines}",
        "country_code": topic.get("country"),
        "latitude": None,
        "longitude": None,
        "likelihood": likelihood_from_volume(len(articles)),
        "severity": topic["severity"],
        "confidence": confidence_from_sources(len(domains)),
        "start_date": min(dates) if dates else date.today(),
        "expected_duration_days": 14,
        "source_url": articles[0].get("url"),
        "node_ids": topic["nodes"],
    }


def main():
    print(f"📰 Checking {len(TOPICS)} supply-chain topics in GDELT news ({TIMESPAN})...")
    print(f"   (pausing {PAUSE_SECONDS} s between topics to respect GDELT's limit)")
    events = []
    time.sleep(PAUSE_SECONDS)       # in case a previous run just ended
    for i, (topic_id, topic) in enumerate(TOPICS.items()):
        if i:
            time.sleep(PAUSE_SECONDS)
        try:
            articles = fetch_articles(topic["query"])
        except RateLimited:
            print("\n🛑 GDELT is still refusing requests from your internet connection.")
            print("   Saving what we have. Wait 15–30 minutes and run this script again.")
            break
        event = to_event(topic_id, topic, articles)
        mark = "⚠️ " if event else "  "
        print(f" {mark} {topic['label'][:55]:<55} {len(articles):>4} articles")
        if event:
            events.append(event)

    saved = save_events(events) if events else 0
    print(f"\n✅ Saved {saved} GDELT news signals")


if __name__ == "__main__":
    main()
