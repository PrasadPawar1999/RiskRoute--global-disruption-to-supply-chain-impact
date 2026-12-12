"""
Phase 5: disruption scenario simulator.

For the materials the risk engine flags, answer:
  1. "What happens if the exposed shipments are 7, 14 or 30 days late,
      or the main supplier is lost?"  -> stockout date, days short,
      units short, lost profit
  2. "What should we do about it?"    -> compares mitigation options
      (wait, air-freight, backup supplier, reroute) by total cost

How the projection works (day by day, from the inventory snapshot date):
    stock(tomorrow) = stock(today) + arrivals(today) - consumption(today)
If stock can't cover a day's consumption, the shortfall is counted.
Only orders that already exist are included, so we compare every
scenario against the "no delay" baseline.

Run from the project root:
    python src/scenario_simulator.py                       # top 5 at-risk materials
    python src/scenario_simulator.py --material MAT012     # one material
    python src/scenario_simulator.py --material MAT012 --delay 30 --plot
"""
import argparse
import math
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

# ---------------------------------------------------------------------
# Assumptions — business rules of the simulation (documented, tunable)
# ---------------------------------------------------------------------
HORIZON_DAYS = 60
DELAY_SCENARIOS = [7, 14, 30]
DEFAULT_MITIGATION_DELAY = 14      # which delay scenario to plan mitigation for

# Lost contribution margin per FULL day without the material.
# 250 units/day × ~€120 margin = €30,000/day if the line stops (A parts);
# B parts stop some product variants; C parts can usually be worked around.
LOST_MARGIN_PER_DAY = {"A": 30_000, "B": 12_000, "C": 3_000}

AIR_LEAD_DAYS = 10                 # supplier ships from stock by air
AIR_PREMIUM = 0.35                 # air freight ≈ +35% of goods value
AIR_FIXED_COST = 2_500             # handling, customs, booking per shipment
REROUTE_COST_PER_SHIPMENT = 2_000  # extra fuel / charter cost per rerouted shipment
EXPOSED_THRESHOLD = 0.10           # same as the risk engine

OUT_DIR = Path(__file__).resolve().parent.parent / "docs"


# =====================================================================
# 1. Load data
# =====================================================================
def load_data(engine, run_date: date) -> dict:
    q = {
        "materials": "SELECT * FROM materials",
        "inventory": "SELECT * FROM inventory",
        "supplier_materials": """SELECT sm.*, s.supplier_name FROM supplier_materials sm
                                 JOIN suppliers s ON s.supplier_id = sm.supplier_id""",
        "routes": "SELECT * FROM routes",
        "shipments": """SELECT s.shipment_id, s.route_id, s.status, s.eta_date,
                               po.material_id, po.supplier_id, po.quantity
                        FROM shipments s JOIN purchase_orders po ON po.po_id = s.po_id
                        WHERE s.status IN ('planned', 'in_transit', 'delayed')""",
        "risk_scores": f"SELECT * FROM risk_scores WHERE run_date = '{run_date}'",
        "shipment_risk": f"SELECT * FROM shipment_risk WHERE run_date = '{run_date}'",
    }
    return {name: pd.read_sql(sql, engine) for name, sql in q.items()}


# =====================================================================
# 2. The core: day-by-day stock projection
# =====================================================================
def project(stock0: float, daily: float, arrivals: dict, horizon: int = HORIZON_DAYS) -> dict:
    """arrivals = {day_offset: quantity}. Returns stock path and shortage stats."""
    stock, path = float(stock0), []
    stockout_day, days_short, units_short = None, 0, 0.0
    for d in range(horizon):
        stock += arrivals.get(d, 0)
        used = min(stock, daily)
        short = daily - used
        stock -= used
        if short > 1e-9:
            days_short += 1
            units_short += short
            if stockout_day is None:
                stockout_day = d
        path.append(stock)
    return {"path": path, "stockout_day": stockout_day,
            "days_short": days_short, "units_short": units_short}


def arrivals_from(shipments: pd.DataFrame, day0: date, shift: dict | None = None,
                  drop: set | None = None) -> dict:
    """Turn shipments into {day_offset: qty}; shift = {shipment_id: extra_days}."""
    shift, drop = shift or {}, drop or set()
    out = {}
    for s in shipments.itertuples():
        if s.shipment_id in drop:
            continue
        eta = pd.to_datetime(s.eta_date).date() + timedelta(days=shift.get(s.shipment_id, 0))
        offset = max(0, (eta - day0).days)
        out[offset] = out.get(offset, 0) + s.quantity
    return out


def lost_margin(units_short: float, daily: float, criticality: str) -> float:
    return units_short / daily * LOST_MARGIN_PER_DAY.get(criticality, 12_000)


# =====================================================================
# 3. Scenarios for one material
# =====================================================================
def material_context(d: dict, material_id: str) -> dict:
    m = d["materials"].set_index("material_id").loc[material_id]
    inv = d["inventory"].set_index("material_id").loc[material_id]
    ships = d["shipments"][d["shipments"]["material_id"] == material_id]
    sources = d["supplier_materials"][d["supplier_materials"]["material_id"] == material_id]
    primary = sources[sources["is_primary"].astype(bool)].iloc[0]
    backups = sources[~sources["is_primary"].astype(bool)]

    risky = d["shipment_risk"]
    risky = set(risky[(risky["material_id"] == material_id)
                      & (risky["route_risk"] > EXPOSED_THRESHOLD)]["shipment_id"])
    exposed = ships[ships["shipment_id"].isin(risky)]
    if exposed.empty:     # nothing flagged: stress-test the primary supplier's shipments
        exposed = ships[ships["supplier_id"] == primary["supplier_id"]]

    return {
        "id": material_id, "name": m["material_name"], "criticality": m["criticality"],
        "unit_cost": float(m["unit_cost_eur"]),
        "day0": pd.to_datetime(inv["snapshot_date"]).date(),
        "stock0": float(inv["on_hand_qty"]), "daily": float(inv["avg_daily_consumption"]),
        "safety": float(inv["safety_stock_qty"]),
        "ships": ships, "exposed": exposed, "primary": primary, "backups": backups,
    }


def run_scenarios(ctx: dict) -> list[dict]:
    day0, daily, crit = ctx["day0"], ctx["daily"], ctx["criticality"]
    exposed_ids = list(ctx["exposed"]["shipment_id"])

    cases = [("No delay (baseline)", 0, {}, set())]
    for delay in DELAY_SCENARIOS:
        cases.append((f"Exposed shipments +{delay} days", delay,
                      {sid: delay for sid in exposed_ids}, set()))
    # Supplier lost: shipments not yet departed from the primary supplier never come
    lost = set(ctx["ships"][(ctx["ships"]["supplier_id"] == ctx["primary"]["supplier_id"])
                            & (ctx["ships"]["status"] == "planned")]["shipment_id"])
    cases.append(("Primary supplier lost", None, {}, lost))

    rows, baseline = [], None
    for name, delay, shift, drop in cases:
        r = project(ctx["stock0"], daily, arrivals_from(ctx["ships"], day0, shift, drop))
        if baseline is None:
            baseline = r
        rows.append({
            "scenario": name, "delay_days": delay,
            "stockout_date": day0 + timedelta(days=r["stockout_day"])
            if r["stockout_day"] is not None else None,
            "days_short": r["days_short"],
            "units_short": round(r["units_short"]),
            "extra_units_short": round(r["units_short"] - baseline["units_short"]),
            "lost_margin_eur": round(lost_margin(r["units_short"] - baseline["units_short"],
                                                 daily, crit)),
            "_path": r["path"],
        })
    return rows


# =====================================================================
# 4. Mitigation options for one delay scenario
# =====================================================================
def mitigation_options(ctx: dict, d: dict, delay: int) -> list[dict]:
    day0, daily, crit = ctx["day0"], ctx["daily"], ctx["criticality"]
    exposed = ctx["exposed"]
    shift = {sid: delay for sid in exposed["shipment_id"]}
    base = project(ctx["stock0"], daily, arrivals_from(ctx["ships"], day0))
    delayed = project(ctx["stock0"], daily, arrivals_from(ctx["ships"], day0, shift))
    gap_units = delayed["units_short"] - base["units_short"]
    qty = max(100, math.ceil(gap_units / 100) * 100)     # emergency order size
    price = float(ctx["primary"]["price_eur"])

    def evaluate(option, action, extra_arrivals=None, new_shift=None, extra_cost=0.0):
        arr = arrivals_from(ctx["ships"], day0, new_shift if new_shift is not None else shift)
        for day, q in (extra_arrivals or {}).items():
            arr[day] = arr.get(day, 0) + q
        r = project(ctx["stock0"], daily, arr)
        margin = lost_margin(max(0.0, r["units_short"] - base["units_short"]), daily, crit)
        return {"option": option, "action": action, "days_short": r["days_short"],
                "units_short": round(r["units_short"]),
                "extra_cost_eur": round(extra_cost), "lost_margin_eur": round(margin),
                "total_cost_eur": round(extra_cost + margin)}

    opts = [evaluate("Wait", "Do nothing; absorb the delay")]
    if gap_units <= 0:
        opts[0]["action"] = "Do nothing; current stock covers this delay"
        return finalise(opts)

    # Air freight an emergency quantity from the primary supplier
    opts.append(evaluate(
        "Air freight", f"Air-ship {qty:,} units from {ctx['primary']['supplier_name']} "
        f"(arrives in ~{AIR_LEAD_DAYS} days)",
        extra_arrivals={AIR_LEAD_DAYS: qty},
        extra_cost=qty * price * AIR_PREMIUM + AIR_FIXED_COST))

    # Order from a backup supplier (pay its price premium)
    for b in ctx["backups"].itertuples():
        lead = int(b.lead_time_days)
        opts.append(evaluate(
            "Backup supplier", f"Order {qty:,} units from {b.supplier_name} "
            f"(lead time {lead} days)",
            extra_arrivals={lead: qty},
            extra_cost=qty * max(0.0, float(b.price_eur) - price)))

    # Reroute shipments that haven't left yet onto the alternative corridor
    planned = exposed[exposed["status"] == "planned"]
    alt = alternative_route_extra_days(d, planned)
    if not planned.empty and alt is not None:
        name, extra_days = alt
        if extra_days < delay:
            new_shift = {sid: delay for sid in exposed["shipment_id"]}
            new_shift.update({sid: extra_days for sid in planned["shipment_id"]})
            opts.append(evaluate(
                "Reroute", f"Send {len(planned)} not-yet-departed shipment(s) {name} "
                f"(+{extra_days} days instead of +{delay})",
                new_shift=new_shift,
                extra_cost=REROUTE_COST_PER_SHIPMENT * len(planned)))
    return finalise(opts)


def alternative_route_extra_days(d: dict, planned: pd.DataFrame):
    """Extra transit days of the alternative corridor, from the routes table."""
    if planned.empty:
        return None
    days = d["routes"].set_index("route_id")["typical_transit_days"].to_dict()
    route = planned["route_id"].iat[0]
    if route.endswith("SUEZ"):
        return ("via the Cape of Good Hope",
                days["R_SHA_GDN_CAPE"] - days["R_SHA_GDN_SUEZ"])
    if route.endswith("RAIL"):
        return ("by sea via Suez instead of rail through Russia",
                days["R_SHA_GDN_SUEZ"] - days[route])
    return None


def finalise(opts: list[dict]) -> list[dict]:
    best = min(opts, key=lambda o: (o["total_cost_eur"], o["option"] != "Wait"))
    for o in opts:
        o["recommended"] = o is best
    return opts


# =====================================================================
# 5. Output
# =====================================================================
def eur(x) -> str:
    return f"€{x:,.0f}"


def print_material(ctx: dict, scen: list[dict], opts: list[dict], delay: int, category: str):
    print(f"\n{'═' * 78}")
    print(f"📦 {ctx['name']} ({ctx['id']}) — risk: {category}, criticality {ctx['criticality']}")
    print(f"   Stock on {ctx['day0']}: {ctx['stock0']:,.0f} units = "
          f"{ctx['stock0'] / ctx['daily']:.0f} days; {len(ctx['exposed'])} exposed shipment(s)")
    print(f"\n   {'Scenario':<30} {'Runs out':<12} {'Days short':>10} {'Extra short':>12} "
          f"{'Lost margin':>12}")
    for s in scen:
        out = s["stockout_date"].isoformat() if s["stockout_date"] else "—"
        print(f"   {s['scenario']:<30} {out:<12} {s['days_short']:>10} "
              f"{s['extra_units_short']:>12,} {eur(s['lost_margin_eur']):>12}")

    print(f"\n   Options if exposed shipments are +{delay} days late:")
    print(f"   {'':2}{'Option':<17} {'Extra cost':>11} {'Lost margin':>12} {'Total':>11}  Action")
    for o in sorted(opts, key=lambda o: o["total_cost_eur"]):
        mark = "✅" if o["recommended"] else "  "
        print(f"   {mark}{o['option']:<17} {eur(o['extra_cost_eur']):>11} "
              f"{eur(o['lost_margin_eur']):>12} {eur(o['total_cost_eur']):>11}  {o['action']}")


def plot_material(ctx: dict, scen: list[dict]):
    import matplotlib.pyplot as plt
    days = [ctx["day0"] + timedelta(days=i) for i in range(HORIZON_DAYS)]
    fig, ax = plt.subplots(figsize=(10, 5))
    for s in scen:
        ax.plot(days, s["_path"], label=s["scenario"], linewidth=2)
    ax.axhline(ctx["safety"], color="grey", linestyle="--", linewidth=1, label="Safety stock")
    ax.set_title(f"{ctx['name']}: projected stock under disruption scenarios (simulated data)")
    ax.set_ylabel("Units in stock")
    ax.legend(loc="upper right", fontsize=8)
    ax.grid(alpha=0.3)
    fig.autofmt_xdate()
    OUT_DIR.mkdir(exist_ok=True)
    path = OUT_DIR / f"scenario_{ctx['id']}.png"
    fig.savefig(path, dpi=120, bbox_inches="tight")
    print(f"\n📈 Chart saved to {path}")


CREATE_TABLES = [
    """CREATE TABLE IF NOT EXISTS scenario_results (
        run_date DATE NOT NULL, material_id VARCHAR(10) NOT NULL,
        scenario VARCHAR(60) NOT NULL, delay_days INT, stockout_date DATE,
        days_short INT, units_short INT, extra_units_short INT, lost_margin_eur DECIMAL(14,2),
        PRIMARY KEY (run_date, material_id, scenario)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS mitigation_options (
        option_id INT AUTO_INCREMENT PRIMARY KEY,
        run_date DATE NOT NULL, material_id VARCHAR(10) NOT NULL, delay_days INT NOT NULL,
        option_name VARCHAR(30) NOT NULL, action VARCHAR(255), days_short INT,
        units_short INT, extra_cost_eur DECIMAL(14,2), lost_margin_eur DECIMAL(14,2),
        total_cost_eur DECIMAL(14,2), recommended BOOLEAN,
        INDEX (run_date, material_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


def save(engine, run_date: date, results: list):
    from sqlalchemy import text
    scen_rows, opt_rows = [], []
    for ctx, scen, opts, delay in results:
        for s in scen:
            scen_rows.append({k: v for k, v in s.items() if k != "_path"}
                             | {"run_date": run_date, "material_id": ctx["id"]})
        for o in opts:
            opt_rows.append({"run_date": run_date, "material_id": ctx["id"],
                             "delay_days": delay, "option_name": o["option"],
                             **{k: o[k] for k in ("action", "days_short", "units_short",
                                                  "extra_cost_eur", "lost_margin_eur",
                                                  "total_cost_eur", "recommended")}})
    with engine.begin() as conn:
        for ddl in CREATE_TABLES:
            conn.execute(text(ddl))
        # replace today's rows for the simulated materials only
        for ctx, *_ in results:
            for table in ("scenario_results", "mitigation_options"):
                conn.execute(text(f"DELETE FROM {table} WHERE run_date = :d AND material_id = :m"),
                             {"d": run_date, "m": ctx["id"]})
        pd.DataFrame(scen_rows).to_sql("scenario_results", conn, if_exists="append", index=False)
        pd.DataFrame(opt_rows).to_sql("mitigation_options", conn, if_exists="append", index=False)


def pick_materials(d: dict, material: str | None, top: int) -> list[tuple[str, str]]:
    rs = d["risk_scores"]
    if material:
        cat = rs.loc[rs["material_id"] == material, "risk_category"]
        return [(material, cat.iat[0] if not cat.empty else "not scored")]
    rs = rs.sort_values("risk_index", ascending=False).head(top)
    return list(zip(rs["material_id"], rs["risk_category"]))


def run(d: dict, material: str | None, top: int, delay: int, plot: bool):
    results = []
    for mid, category in pick_materials(d, material, top):
        ctx = material_context(d, mid)
        scen = run_scenarios(ctx)
        opts = mitigation_options(ctx, d, delay)
        print_material(ctx, scen, opts, delay, category)
        if plot:
            plot_material(ctx, scen)
        results.append((ctx, scen, opts, delay))
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--material", help="material ID, e.g. MAT012")
    parser.add_argument("--top", type=int, default=5, help="how many top-risk materials")
    parser.add_argument("--delay", type=int, default=DEFAULT_MITIGATION_DELAY,
                        help="delay (days) to plan mitigation for")
    parser.add_argument("--plot", action="store_true", help="save a stock chart per material")
    args = parser.parse_args()

    from db import get_engine
    engine = get_engine()
    run_date = date.today()
    d = load_data(engine, run_date)
    if d["risk_scores"].empty:
        print("❌ No risk scores for today. Run python src/risk_engine.py first.")
        return

    print(f"🧪 Simulating disruption scenarios ({HORIZON_DAYS}-day horizon, "
          f"simulated company data)...")
    results = run(d, args.material, args.top, args.delay, args.plot)
    save(engine, run_date, results)
    print(f"\n✅ Saved scenarios and mitigation options for {len(results)} material(s)")


if __name__ == "__main__":
    main()