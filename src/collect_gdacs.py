"""
Phase 3a: collect natural-disaster alerts from GDACS.

GDACS = Global Disaster Alert and Coordination System (UN / European
Commission). Free, no API key. Covers earthquakes, tropical cyclones,
floods, volcanoes, droughts and wildfires, with exact coordinates.

Run from the project root:
    python src/collect_gdacs.py                 # last 14 days, orange + red
    python src/collect_gdacs.py --days 30 --include-green
"""
import argparse
from datetime import date, datetime, timedelta

import requests

from events_store import load_nodes, nodes_within, save_events

API_URL = "https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH"

# GDACS hazard code -> (our event_type, readable name, radius in km within
# which a port/chokepoint counts as affected, default duration in days)
HAZARDS = {
    "TC": ("weather", "Tropical cyclone", 500, 5),
    "FL": ("weather", "Flood", 200, 14),
    "EQ": ("other", "Earthquake", 300, 7),
    "VO": ("other", "Volcano", 200, 14),
    "DR": ("weather", "Drought", 400, 60),
    "WF": ("weather", "Wildfire", 100, 10),
}

# GDACS alert level -> (severity 1–5, likelihood of disrupting nearby operations 1–5)
ALERT_SCALE = {"Red": (5, 4), "Orange": (4, 3), "Green": (2, 2)}

GDACS_CONFIDENCE = 0.90   # official, model-based alerts: high confidence


def fetch(days: int, include_green: bool) -> list[dict]:
    levels = "red;orange;green" if include_green else "red;orange"
    params = {
        "eventlist": ";".join(HAZARDS),
        "fromdate": (date.today() - timedelta(days=days)).isoformat(),
        "todate": date.today().isoformat(),
        "alertlevel": levels,
    }
    resp = requests.get(API_URL, params=params, timeout=60)
    if resp.status_code == 204 or not resp.text.strip():
        return []                       # no events in this window
    resp.raise_for_status()
    return resp.json().get("features", [])


def parse_date(value):
    if not value:
        return None
    return datetime.fromisoformat(value[:19]).date()


def to_event(feature: dict, nodes: list[dict]) -> dict | None:
    p = feature.get("properties", {})
    hazard = p.get("eventtype")
    if hazard not in HAZARDS:
        return None
    event_type, hazard_name, radius_km, default_days = HAZARDS[hazard]
    severity, likelihood = ALERT_SCALE.get(p.get("alertlevel"), (2, 2))

    # GeoJSON points are [longitude, latitude]
    coords = (feature.get("geometry") or {}).get("coordinates") or [None, None]
    lon, lat = (coords[0], coords[1]) if len(coords) >= 2 else (None, None)

    start, end = parse_date(p.get("fromdate")), parse_date(p.get("todate"))
    duration = (end - start).days if start and end and end > start else default_days

    name = p.get("name") or f"{hazard_name} in {p.get('country', 'unknown location')}"
    report = (p.get("url") or {}).get("report")

    return {
        "source": "GDACS",
        "source_event_id": f"{hazard}{p.get('eventid')}",
        "event_type": event_type,
        "title": f"{p.get('alertlevel', '')} alert: {name}".strip(),
        "description": p.get("description") or p.get("htmldescription"),
        "country_code": (p.get("iso3") or None) and p["iso3"][:3],
        "latitude": lat,
        "longitude": lon,
        "likelihood": likelihood,
        "severity": severity,
        "confidence": GDACS_CONFIDENCE,
        "start_date": start or date.today(),
        "expected_duration_days": max(1, duration),
        "source_url": report,
        "node_ids": nodes_within(lat, lon, radius_km, nodes),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--include-green", action="store_true")
    args = parser.parse_args()

    print(f"🌍 Fetching GDACS alerts for the last {args.days} days...")
    features = fetch(args.days, args.include_green)
    nodes = load_nodes()

    events = [e for e in (to_event(f, nodes) for f in features) if e]
    saved = save_events(events)

    near = [e for e in events if e["node_ids"]]
    print(f"✅ Saved {saved} GDACS events")
    print(f"📍 {len(near)} of them are near one of our ports or chokepoints:")
    for e in near:
        print(f"   {e['title'][:60]:<60} → {', '.join(e['node_ids'])}")


if __name__ == "__main__":
    main()
