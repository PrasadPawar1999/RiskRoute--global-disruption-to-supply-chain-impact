"""
Phase 3b (backup method): collect conflict, sanction and strike events
from GDELT's daily raw EVENT FILES.

Why this instead of collect_gdelt.py?
The GDELT news-search service rate-limits some internet connections.
The raw event files are plain downloads (one ~7 MB zip per day), with
no rate limit. Each row is one event that GDELT extracted from world news,
with a coded event type (CAMEO code) and map coordinates.

What this script does:
  1. Downloads the last N daily files (default 3 days)
  2. Keeps only supply-chain-relevant events: armed conflict, sanctions,
     strikes and protests
  3. Keeps only events located near OUR ports, chokepoints and rail hubs
  4. Groups them into one signal per place + category, and saves it

Run from the project root:
    python src/collect_gdelt_events.py            # last 3 days
    python src/collect_gdelt_events.py --days 7
"""
import argparse
import io
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import requests

from events_store import distance_km, load_nodes, save_events

FILE_URL = "http://data.gdeltproject.org/events/{day}.export.CSV.zip"
HEADERS = {"User-Agent": "RiskRoute/0.1 (supply chain risk portfolio project)"}

# How close an event must be to count as "at" a node (km)
RADIUS_KM = {"chokepoint": 150, "port": 50, "rail_hub": 75, "border": 75}

# Narrow European straits sit next to big cities (London, Paris, Copenhagen...):
# a wide radius would count ordinary city news as "shipping risk".
NODE_RADIUS_KM = {
    "CP_DOVER": 30, "CP_DANISH": 40, "CP_GIB": 40, "CP_DARDANELLES": 40,
    "CP_BAB": 250, "CP_MALACCA": 200, "CP_TAIWAN": 200,
}

MIN_EVENTS = 3      # fewer than this near a place = noise

# Our categories, built from CAMEO event codes
#   category: (event_type in our DB, label, severity at chokepoint/port, elsewhere)
CATEGORIES = {
    "conflict": ("conflict", "Armed conflict / attacks", 5, 4),
    "sanction": ("sanction", "Sanctions or embargo", 4, 4),
    "strike":   ("other", "Strikes or protests", 3, 2),
}

# GDELT uses FIPS country codes; translate the ones that matter to us
FIPS_TO_ISO3 = {
    "CH": "CHN", "TW": "TWN", "MY": "MYS", "KS": "KOR", "TU": "TUR",
    "MX": "MEX", "GM": "DEU", "EZ": "CZE", "IT": "ITA", "PL": "POL",
    "RS": "RUS", "BO": "BLR", "KZ": "KAZ", "EG": "EGY", "YM": "YEM",
    "DJ": "DJI", "ER": "ERI", "SA": "SAU", "SF": "ZAF", "NL": "NLD",
    "DA": "DNK", "SP": "ESP", "MO": "MAR", "UK": "GBR", "FR": "FRA",
    "SN": "SGP", "ID": "IDN", "TH": "THA",
}


def column_positions(n_columns: int) -> dict:
    """Daily files have 58 columns (GDELT 1.0) or 61 (GDELT 2.0 layout)."""
    if n_columns >= 61:
        return {"root": 28, "code": 26, "is_root": 25, "sources": 32, "mentions": 31,
                "geo_type": 51, "place": 52, "country": 53, "lat": 56, "lon": 57,
                "url": 60}
    return {"root": 28, "code": 26, "is_root": 25, "sources": 32, "mentions": 31,
            "geo_type": 49, "place": 50, "country": 51, "lat": 53, "lon": 54,
            "url": 57}


def categorise(root_code: str, event_code: str) -> str | None:
    """Map a CAMEO event to one of our categories (or None = not relevant)."""
    if event_code.startswith("163"):          # impose embargo, boycott, sanctions
        return "sanction"
    # 19 = fight (military force), 20 = mass violence.
    # 18 = "assault" is left out: in practice it is mostly crime and police news.
    if root_code in ("19", "20"):
        return "conflict"
    if root_code == "14":                     # protest, incl. strikes (143)
        return "strike"
    return None


def download_day(day: date) -> list[list[str]] | None:
    url = FILE_URL.format(day=day.strftime("%Y%m%d"))
    resp = requests.get(url, headers=HEADERS, timeout=120)
    if resp.status_code == 404:
        return None                           # file for that day not published yet
    resp.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as z:
        raw = z.read(z.namelist()[0]).decode("utf-8", errors="ignore")
    return [line.split("\t") for line in raw.splitlines() if line]


def nearby_nodes(lat: float, lon: float, nodes: list[dict]) -> list[dict]:
    return [
        n for n in nodes
        if n["node_type"] in RADIUS_KM and n["latitude"] is not None
        and distance_km(lat, lon, float(n["latitude"]), float(n["longitude"]))
        <= NODE_RADIUS_KM.get(n["node_id"], RADIUS_KM[n["node_type"]])
    ]


def collect(days: int, nodes: list[dict]):
    """Return {(node_id, category): stats} for relevant events near our nodes."""
    groups = defaultdict(lambda: {"events": 0, "mentions": 0, "domains": set(),
                                  "urls": [], "places": set(), "countries": set(),
                                  "first": None, "last": None})
    end = date.today() - timedelta(days=1)          # yesterday's file is the newest
    days_read = []

    for offset in range(days):
        day = end - timedelta(days=offset)
        print(f"   ⬇️  {day.isoformat()} ...", end=" ", flush=True)
        rows = download_day(day)
        if rows is None:
            print("not published yet")
            continue
        days_read.append(day)
        pos = column_positions(len(rows[0]))
        kept = 0

        for r in rows:
            if len(r) <= pos["url"] or r[pos["is_root"]] != "1":
                continue
            category = categorise(r[pos["root"]], r[pos["code"]])
            # geo_type 1 = whole country (just the country's centre point): too vague
            if not category or r[pos["geo_type"]] in ("", "0", "1"):
                continue
            try:
                lat, lon = float(r[pos["lat"]]), float(r[pos["lon"]])
            except ValueError:
                continue

            for node in nearby_nodes(lat, lon, nodes):
                g = groups[(node["node_id"], category)]
                g["events"] += 1
                g["mentions"] += int(r[pos["mentions"]] or 0)
                url = r[pos["url"]].strip()
                if url:
                    g["domains"].add(urlparse(url).netloc)
                    if len(g["urls"]) < 5 and url not in g["urls"]:
                        g["urls"].append(url)
                g["places"].add(r[pos["place"]])
                g["countries"].add(r[pos["country"]])
                g["first"] = min(filter(None, [g["first"], day]))
                g["last"] = max(filter(None, [g["last"], day]))
                kept += 1
        print(f"{len(rows):,} events, {kept} near our network")

    return groups, days_read


def likelihood_from_count(n: int) -> int:
    return 5 if n >= 50 else 4 if n >= 20 else 3 if n >= 8 else 2


def confidence_from_domains(d: int) -> float:
    return round(min(0.85, 0.30 + 0.03 * d), 2)


def to_events(groups: dict, nodes: list[dict], end_day: date) -> list[dict]:
    node_info = {n["node_id"]: n for n in nodes}
    events = []
    for (node_id, category), g in groups.items():
        if g["events"] < MIN_EVENTS:
            continue
        node = node_info[node_id]
        event_type, label, sev_key, sev_other = CATEGORIES[category]
        severity = sev_key if node["node_type"] in ("chokepoint", "port") else sev_other
        countries = sorted(c for c in g["countries"] if c)
        country = FIPS_TO_ISO3.get(countries[0]) if len(countries) == 1 else None
        places = ", ".join(sorted(p for p in g["places"] if p)[:3])
        sources = "\n".join(f"- {u}" for u in g["urls"])

        events.append({
            "source": "GDELT_EVENTS",
            "source_event_id": f"{node_id}_{category}_{end_day.isoformat()}",
            "event_type": event_type,
            "title": f"{label} near {node['node_name']} ({g['events']} events)",
            "description": (f"{g['events']} events, {g['mentions']} news mentions, "
                            f"{len(g['domains'])} different news sites.\n"
                            f"Locations: {places}\nExample sources:\n{sources}"),
            "country_code": country,
            "latitude": float(node["latitude"]),
            "longitude": float(node["longitude"]),
            "likelihood": likelihood_from_count(g["events"]),
            "severity": severity,
            "confidence": confidence_from_domains(len(g["domains"])),
            "start_date": g["first"],
            "expected_duration_days": 14,
            "source_url": g["urls"][0] if g["urls"] else None,
            "node_ids": [node_id],
        })
    return events


def remove_old_signals(end_day: date):
    """Delete this source's signals for end_day, so places that no longer
    qualify (e.g. after changing the filters) don't linger from an earlier run."""
    from sqlalchemy import text

    from db import get_engine
    key = {"pattern": f"%_{end_day.isoformat()}"}
    with get_engine().begin() as conn:
        conn.execute(text("""
            DELETE FROM event_nodes WHERE event_id IN (
                SELECT event_id FROM risk_events
                WHERE source = 'GDELT_EVENTS' AND source_event_id LIKE :pattern)"""), key)
        conn.execute(text("""
            DELETE FROM risk_events
            WHERE source = 'GDELT_EVENTS' AND source_event_id LIKE :pattern"""), key)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=3)
    args = parser.parse_args()

    print(f"📰 Downloading GDELT daily event files (last {args.days} days)...")
    nodes = load_nodes()
    groups, days_read = collect(args.days, nodes)
    if not days_read:
        print("❌ No files downloaded. Check your internet connection and try again.")
        return

    end_day = max(days_read)
    remove_old_signals(end_day)
    events = to_events(groups, nodes, end_day)
    saved = save_events(events)

    print(f"\n✅ Saved {saved} risk signals from GDELT events")
    for e in sorted(events, key=lambda e: -e["severity"] * e["likelihood"]):
        print(f"   sev {e['severity']} × lik {e['likelihood']}  conf {e['confidence']:.2f}  "
              f"{e['title'][:70]}")


if __name__ == "__main__":
    main()