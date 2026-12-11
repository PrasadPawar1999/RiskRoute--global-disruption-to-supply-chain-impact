"""
Phase 4: the RiskRoute risk scoring engine.

Turns raw risk events + company data into ONE risk score per material:

    Risk = Likelihood × Impact × Exposure × Vulnerability     (each 1–5)

    Likelihood    – how likely the material's supply is disrupted, from the
                    events on the route still AHEAD of each shipment, and in
                    the supplier's country (weighted by confidence)
    Impact        – how much it hurts if the material runs out (criticality)
    Exposure      – share of the incoming quantity that travels through risk
    Vulnerability – how little buffer we have: days of stock, single source,
                    backup supplier on the same risky route

The raw score (1–625) is normalised to a 1–5 RISK INDEX = score ** (1/4),
so "Critical" is reachable when all four factors are high (≈4 each).

Results are written to two tables (created automatically):
    risk_scores    – one row per material per run date, with an explanation
    shipment_risk  – one row per open shipment per run date

Run from the project root:
    python src/risk_engine.py
"""
from datetime import date, timedelta

import pandas as pd

# ---------------------------------------------------------------------
# Settings — tune these, they are the "business rules" of the model
# ---------------------------------------------------------------------
EVENT_LOOKBACK_DAYS = 30        # ignore events that started longer ago than this
EXPOSED_THRESHOLD = 0.10        # shipment route risk above this = "exposed"

# How much an event type matters for each transport mode (0 = not at all)
MODE_RELEVANCE = {
    "sea":  {"weather": 1.0, "conflict": 1.0, "sanction": 1.0, "canal_restriction": 1.0,
             "port_congestion": 1.0, "trade_policy": 0.8, "other": 0.8},
    "rail": {"weather": 0.6, "conflict": 1.0, "sanction": 1.0, "canal_restriction": 0.0,
             "port_congestion": 0.2, "trade_policy": 1.0, "other": 0.8},
    "road": {"weather": 0.3, "conflict": 0.8, "sanction": 1.0, "canal_restriction": 0.0,
             "port_congestion": 0.0, "trade_policy": 1.0, "other": 0.6},
}
ROUTE_STACKING = 0.3            # how much extra risky places on one route add (0–1)COUNTRY_EVENT_WEIGHT = 0.7      # country-wide events (e.g. export controls) hit suppliers there
COUNTRY_EVENT_WEIGHT = 0.7      # country-wide events (e.g. export controls) hit suppliers there

IMPACT_BY_CRITICALITY = {"A": 5, "B": 3, "C": 1}

CATEGORIES = [(4.0, "Critical"), (3.0, "High"), (2.0, "Medium"), (0.0, "Low")]


# =====================================================================
# 1. Load data
# =====================================================================
def load_data(engine) -> dict:
    q = {
        "materials": "SELECT * FROM materials",
        "inventory": "SELECT * FROM inventory",
        "supplier_materials": "SELECT * FROM supplier_materials",
        "suppliers": "SELECT * FROM suppliers",
        "routes": "SELECT * FROM routes",
        "route_legs": "SELECT * FROM route_legs",
        "nodes": "SELECT * FROM nodes",
        "shipments": """SELECT s.*, po.material_id, po.supplier_id, po.quantity
                        FROM shipments s JOIN purchase_orders po ON po.po_id = s.po_id
                        WHERE s.status IN ('planned', 'in_transit', 'delayed')""",
        "supplier_routes": """SELECT po.supplier_id, s.route_id, COUNT(*) AS n
                              FROM shipments s JOIN purchase_orders po ON po.po_id = s.po_id
                              GROUP BY po.supplier_id, s.route_id""",
        "risk_events": "SELECT * FROM risk_events",
        "event_nodes": "SELECT * FROM event_nodes",
    }
    return {name: pd.read_sql(sql, engine) for name, sql in q.items()}


# =====================================================================
# 2. Event strength
# =====================================================================
def event_strength(ev) -> float:
    """0–1: how strong and trustworthy one event is.
    Confidence is SQUARED so weak evidence counts much less than strong
    evidence (0.9 confidence keeps 81% of its weight, 0.4 keeps only 16%)."""
    conf = float(ev.confidence) if pd.notna(ev.confidence) else 0.5
    return (ev.likelihood / 5) * (ev.severity / 5) * conf ** 2


def combine(probabilities) -> float:
    """Combine independent risks: 1 - (1-p1)(1-p2)... (never above 1)."""
    result = 1.0
    for p in probabilities:
        result *= (1 - p)
    return 1 - result


def route_risk_from(place_risks) -> float:
    """Risk of a whole route: the worst place counts fully, the others only
    add a little (30% of what they would add). Otherwise many small, noisy
    signals along a long sea route would add up to a near-certain disruption."""
    place_risks = [p for p in place_risks if p > 0]
    if not place_risks:
        return 0.0
    worst = max(place_risks)
    return worst + ROUTE_STACKING * (combine(place_risks) - worst)


def active_events(events: pd.DataFrame, today: date) -> pd.DataFrame:
    if events.empty:
        return events
    ev = events.copy()
    ev["start_date"] = pd.to_datetime(ev["start_date"]).dt.date
    ev["expected_duration_days"] = ev["expected_duration_days"].fillna(14).astype(int)
    still_running = ev.apply(
        lambda r: r.start_date + timedelta(days=r.expected_duration_days + 7) >= today, axis=1)
    recent = ev["start_date"] >= today - timedelta(days=EVENT_LOOKBACK_DAYS)
    ev = ev[still_running & recent].copy()
    ev["strength"] = ev.apply(event_strength, axis=1)
    return ev


# =====================================================================
# 3. Shipment-level risk: only places still AHEAD count
# =====================================================================
def nodes_ahead(shipment, legs_by_route: dict) -> list[str]:
    legs = legs_by_route[shipment.route_id]
    if shipment.status == "planned" or pd.isna(shipment.current_leg_seq):
        # not departed yet: origin and every place on the way
        return [legs[0][1]] + [to for _, _, to in legs]
    current = int(shipment.current_leg_seq)
    return [to for seq, _, to in legs if seq >= current]


def score_shipments(d: dict, ev: pd.DataFrame) -> pd.DataFrame:
    legs_by_route = {
        rid: list(g.sort_values("leg_seq")[["leg_seq", "from_node_id", "to_node_id"]]
                  .itertuples(index=False, name=None))
        for rid, g in d["route_legs"].groupby("route_id")
    }
    mode_of_route = d["routes"].set_index("route_id")["transport_mode"].to_dict()
    node_name = d["nodes"].set_index("node_id")["node_name"].to_dict()
    supplier_country = d["suppliers"].set_index("supplier_id")["country_code"].to_dict()

    # events linked to each node, and country-wide events (no node link)
    linked = d["event_nodes"].merge(ev, on="event_id") if not ev.empty else pd.DataFrame()
    events_at_node = {n: g for n, g in linked.groupby("node_id")} if not linked.empty else {}
    linked_ids = set(linked["event_id"]) if not linked.empty else set()
    country_events = ev[~ev["event_id"].isin(linked_ids) & ev["country_code"].notna()] \
        if not ev.empty else ev

    rows = []
    for s in d["shipments"].itertuples():
        mode = mode_of_route.get(s.route_id, "sea")
        relevance = MODE_RELEVANCE.get(mode, MODE_RELEVANCE["sea"])

        node_risks, hits = [], []
        for node in nodes_ahead(s, legs_by_route):
            g = events_at_node.get(node)
            if g is None:
                continue
            p = combine(r.strength * relevance.get(r.event_type, 0.8) for r in g.itertuples())
            if p > 0:
                node_risks.append(p)
                top = g.sort_values("strength", ascending=False).iloc[0]
                hits.append((p, node_name.get(node, node), top["title"], float(top["confidence"])))

        country = supplier_country.get(s.supplier_id)
        c_events = country_events[country_events["country_code"] == country] \
            if not country_events.empty else country_events
        country_risk = combine(r.strength * COUNTRY_EVENT_WEIGHT for r in c_events.itertuples())
        if country_risk > 0:
            top = c_events.sort_values("strength", ascending=False).iloc[0]
            hits.append((country_risk, f"supplier country {country}", top["title"],
                         float(top["confidence"])))

        route_risk = route_risk_from(node_risks + [country_risk])
        hits.sort(reverse=True)       
        
        rows.append({
            "shipment_id": s.shipment_id, "material_id": s.material_id,
            "supplier_id": s.supplier_id, "route_id": s.route_id, "status": s.status,
            "eta_date": s.eta_date, "quantity": int(s.quantity),
            "route_risk": round(route_risk, 4),
            "risky_places_ahead": len(node_risks),
            "top_risk_location": hits[0][1] if hits else None,
            "top_risk_event": hits[0][2][:255] if hits else None,
            "top_event_confidence": hits[0][3] if hits else None,
            "_places": [h[1] for h in hits],
        })
    return pd.DataFrame(rows)


# =====================================================================
# 4. Material-level score
# =====================================================================
def coverage_to_vulnerability(days: float) -> float:
    if days <= 20:
        return 5
    if days <= 30:
        return 4
    if days <= 45:
        return 3
    if days <= 60:
        return 2
    return 1


def categorise(index: float) -> str:
    return next(label for threshold, label in CATEGORIES if index >= threshold)


def score_materials(d: dict, ship: pd.DataFrame, today: date) -> pd.DataFrame:
    sm = d["supplier_materials"].merge(d["suppliers"], on="supplier_id")
    # usual route of each supplier, from all shipments ever made
    route_of_supplier = (d["supplier_routes"].sort_values("n", ascending=False)
                         .drop_duplicates("supplier_id")
                         .set_index("supplier_id")["route_id"].to_dict())
    inv = d["inventory"].set_index("material_id")

    rows = []
    for m in d["materials"].itertuples():
        mine = ship[ship["material_id"] == m.material_id] if not ship.empty else ship
        sources = sm[sm["material_id"] == m.material_id]
        primary = sources[sources["is_primary"].astype(bool)]
        backups = sources[~sources["is_primary"].astype(bool)]

        # --- Likelihood: worst open shipment (or 0 if nothing on the way)
        p = float(mine["route_risk"].max()) if not mine.empty else 0.0
        likelihood = 1 + 4 * p

        # --- Impact
        impact = IMPACT_BY_CRITICALITY.get(m.criticality, 3)

        # --- Exposure: share of incoming quantity that is exposed
        exposed = mine[mine["route_risk"] > EXPOSED_THRESHOLD] if not mine.empty else mine
        total_qty = int(mine["quantity"].sum()) if not mine.empty else 0
        exposed_qty = int(exposed["quantity"].sum()) if not exposed.empty else 0
        share = exposed_qty / total_qty if total_qty else 0.0
        exposure = 1 + 4 * share

        # --- Vulnerability: stock buffer + sourcing
        daily = float(inv.loc[m.material_id, "avg_daily_consumption"])
        days_of_stock = float(inv.loc[m.material_id, "on_hand_qty"]) / daily
        vulnerability = coverage_to_vulnerability(days_of_stock)
        notes = [f"{days_of_stock:.0f} days of stock"]

        if len(sources) == 1:
            vulnerability += 1
            notes.append(f"single source ({primary['supplier_name'].iat[0]})")
        else:
            primary_route = route_of_supplier.get(primary["supplier_id"].iat[0]) \
                if not primary.empty else None
            backup_routes = {route_of_supplier.get(b) for b in backups["supplier_id"]}
            same_corridor = all(
                r and (r == primary_route or (r.endswith("SUEZ") and primary_route.endswith("SUEZ")))
                for r in backup_routes) if primary_route else False
            if same_corridor:
                vulnerability += 0.5
                notes.append("backup supplier uses the same corridor (hidden concentration)")
            else:
                vulnerability -= 1
                notes.append(f"backup supplier available ({backups['supplier_name'].iat[0]})")
        vulnerability = min(5, max(1, vulnerability))

        # --- Combine
        score = likelihood * impact * exposure * vulnerability
        index = score ** 0.25
        category = categorise(index)

        places = []
        for lst in exposed["_places"] if not exposed.empty else []:
            for pl in lst:
                if pl not in places:
                    places.append(pl)

        reason = "; ".join(notes)
        if not exposed.empty:
            top = exposed.sort_values("route_risk", ascending=False).iloc[0]
            reason = (f"{len(exposed)} of {len(mine)} incoming shipments exposed "
                      f"({share:.0%} of quantity), via {', '.join(places[:4])}; "
                      f"strongest signal: \"{top['top_risk_event']}\" "
                      f"(confidence {top['top_event_confidence']:.2f}); " + reason)
        elif mine.empty:
            reason = "no shipments currently on the way; " + reason
        else:
            reason = "incoming shipments not exposed to current events; " + reason

        conf = float(exposed["top_event_confidence"].max()) if not exposed.empty else None
        rows.append({
            "run_date": today, "material_id": m.material_id,
            "material_name": m.material_name, "criticality": m.criticality,
            "likelihood": round(likelihood, 2), "impact": impact,
            "exposure": round(exposure, 2), "vulnerability": round(vulnerability, 2),
            "risk_score": round(score, 1), "risk_index": round(index, 2),
            "risk_category": category, "confidence": conf,
            "days_of_stock": round(days_of_stock, 1),
            "exposed_shipments": len(exposed), "exposed_qty": exposed_qty,
            "value_at_risk_eur": round(exposed_qty * float(m.unit_cost_eur), 2),
            "risk_locations": ", ".join(places)[:500] or None,
            "explanation": reason,
        })
    return (pd.DataFrame(rows)
            .sort_values(["risk_index", "days_of_stock"], ascending=[False, True])
            .reset_index(drop=True))


# =====================================================================
# 5. Save
# =====================================================================
CREATE_TABLES = [
    """CREATE TABLE IF NOT EXISTS risk_scores (
        run_date DATE NOT NULL, material_id VARCHAR(10) NOT NULL,
        material_name VARCHAR(100), criticality CHAR(1),
        likelihood DECIMAL(4,2), impact DECIMAL(4,2), exposure DECIMAL(4,2),
        vulnerability DECIMAL(4,2), risk_score DECIMAL(6,1), risk_index DECIMAL(4,2),
        risk_category VARCHAR(10), confidence DECIMAL(3,2),
        days_of_stock DECIMAL(6,1), exposed_shipments INT, exposed_qty INT,
        value_at_risk_eur DECIMAL(12,2), risk_locations VARCHAR(500), explanation TEXT,
        PRIMARY KEY (run_date, material_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS shipment_risk (
        run_date DATE NOT NULL, shipment_id VARCHAR(12) NOT NULL,
        material_id VARCHAR(10), supplier_id VARCHAR(10), route_id VARCHAR(20),
        status VARCHAR(12), eta_date DATE, quantity INT,
        route_risk DECIMAL(5,4), risky_places_ahead INT,
        top_risk_location VARCHAR(100), top_risk_event VARCHAR(255),
        top_event_confidence DECIMAL(3,2),
        PRIMARY KEY (run_date, shipment_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


def save(engine, scores: pd.DataFrame, ship: pd.DataFrame, today: date):
    from sqlalchemy import text
    ship_out = ship.drop(columns=["_places"]).assign(run_date=today)
    with engine.begin() as conn:
        for ddl in CREATE_TABLES:
            conn.execute(text(ddl))
        for table in ("risk_scores", "shipment_risk"):
            conn.execute(text(f"DELETE FROM {table} WHERE run_date = :d"), {"d": today})
        scores.to_sql("risk_scores", conn, if_exists="append", index=False)
        ship_out.to_sql("shipment_risk", conn, if_exists="append", index=False)


def print_report(scores: pd.DataFrame):
    icon = {"Critical": "🔴", "High": "🟠", "Medium": "🟡", "Low": "🟢"}
    print("\n📊 Risk summary:", ", ".join(
        f"{icon[c]} {c}: {(scores['risk_category'] == c).sum()}"
        for c in ["Critical", "High", "Medium", "Low"]))
    print("\n🏆 Top 10 materials to act on:")
    print(f"   {'':2} {'Material':<32} {'L':>4} {'I':>3} {'E':>4} {'V':>4} {'Index':>6}  Stock")
    for r in scores.head(10).itertuples():
        print(f"   {icon[r.risk_category]} {r.material_name[:32]:<32} {r.likelihood:4.1f} "
              f"{r.impact:3d} {r.exposure:4.1f} {r.vulnerability:4.1f} {r.risk_index:6.2f}  "
              f"{r.days_of_stock:.0f} d")
    top = scores.iloc[0]
    print(f"\n💬 Why {top.material_name} is #1:\n   {top.explanation}")


def main():
    from db import get_engine
    engine = get_engine()
    today = date.today()

    print("⚙️  Loading data...")
    d = load_data(engine)
    ev = active_events(d["risk_events"], today)
    print(f"   {len(ev)} active risk events, {len(d['shipments'])} open shipments")

    ship = score_shipments(d, ev)
    scores = score_materials(d, ship, today)
    save(engine, scores, ship, today)
    print(f"✅ Saved {len(scores)} material scores and {len(ship)} shipment scores "
          f"for {today}")
    print_report(scores)


if __name__ == "__main__":
    main()