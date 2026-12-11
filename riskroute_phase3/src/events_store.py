"""
Shared helpers for Phase 3: saving risk events and linking them to nodes.

Every collector (GDACS, GDELT, later PortWatch) produces a list of event
dicts and calls save_events(). Re-running a collector does NOT create
duplicates: an event with the same (source, source_event_id) is replaced.
"""
import math

from sqlalchemy import text

from db import get_engine

RISK_EVENT_COLUMNS = [
    "source", "source_event_id", "event_type", "title", "description",
    "country_code", "latitude", "longitude", "likelihood", "severity",
    "confidence", "start_date", "expected_duration_days", "source_url",
]


def load_nodes() -> list[dict]:
    """All ports, chokepoints and hubs from the database."""
    with get_engine().connect() as conn:
        rows = conn.execute(text(
            "SELECT node_id, node_name, node_type, latitude, longitude FROM nodes"
        )).mappings().all()
    return [dict(r) for r in rows]


def distance_km(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance between two points (haversine formula)."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def nodes_within(lat, lon, radius_km, nodes) -> list[str]:
    """IDs of nodes closer than radius_km to a point (factory excluded)."""
    if lat is None or lon is None:
        return []
    return [
        n["node_id"] for n in nodes
        if n["node_type"] != "factory"
        and n["latitude"] is not None
        and distance_km(lat, lon, float(n["latitude"]), float(n["longitude"])) <= radius_km
    ]


def save_events(events: list[dict]) -> int:
    """
    Insert or replace events and their node links.
    Each event dict has the RISK_EVENT_COLUMNS keys plus 'node_ids' (list).
    """
    insert_event = text(f"""
        INSERT INTO risk_events ({", ".join(RISK_EVENT_COLUMNS)})
        VALUES ({", ".join(":" + c for c in RISK_EVENT_COLUMNS)})
    """)
    delete_links = text("""
        DELETE FROM event_nodes WHERE event_id IN (
            SELECT event_id FROM risk_events
            WHERE source = :source AND source_event_id = :source_event_id)
    """)
    delete_event = text("""
        DELETE FROM risk_events
        WHERE source = :source AND source_event_id = :source_event_id
    """)
    insert_link = text("INSERT INTO event_nodes (event_id, node_id) VALUES (:e, :n)")

    with get_engine().begin() as conn:
        for ev in events:
            row = {c: ev.get(c) for c in RISK_EVENT_COLUMNS}
            row["title"] = (row["title"] or "")[:255]
            if row["source_url"]:
                row["source_url"] = row["source_url"][:500]
            key = {"source": row["source"], "source_event_id": row["source_event_id"]}

            conn.execute(delete_links, key)
            conn.execute(delete_event, key)
            event_id = conn.execute(insert_event, row).lastrowid
            for node_id in sorted(set(ev.get("node_ids", []))):
                conn.execute(insert_link, {"e": event_id, "n": node_id})
    return len(events)
