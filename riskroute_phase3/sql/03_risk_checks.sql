-- =====================================================================
-- RiskRoute — Phase 3 checks: what risk events did we collect?
-- Run in MySQL Workbench (double-click 'chainsight' first).
-- =====================================================================

USE chainsight;

-- 1. How many events per source and type
SELECT source, event_type, COUNT(*) AS events
FROM risk_events
GROUP BY source, event_type
ORDER BY source, events DESC;


-- 2. Latest events, strongest first
SELECT event_id, source, title, country_code, severity, likelihood,
       confidence, start_date
FROM risk_events
ORDER BY severity * likelihood DESC, start_date DESC
LIMIT 20;


-- 3. Events linked to our ports and chokepoints
SELECT re.title, n.node_name, n.node_type, re.severity, re.likelihood, re.confidence
FROM risk_events re
JOIN event_nodes en ON en.event_id = re.event_id
JOIN nodes n        ON n.node_id   = en.node_id
ORDER BY re.severity DESC;


-- 4. PREVIEW OF PHASE 4: our moving or planned shipments whose route
--    passes through a place with an active risk event
SELECT DISTINCT
       s.shipment_id, m.material_name, m.criticality, sup.supplier_name,
       n.node_name AS risk_location, re.title AS risk_event,
       s.eta_date, s.status
FROM risk_events re
JOIN event_nodes en     ON en.event_id = re.event_id
JOIN nodes n            ON n.node_id   = en.node_id
JOIN route_legs rl      ON rl.to_node_id = en.node_id OR rl.from_node_id = en.node_id
JOIN shipments s        ON s.route_id  = rl.route_id
JOIN purchase_orders po ON po.po_id    = s.po_id
JOIN materials m        ON m.material_id = po.material_id
JOIN suppliers sup      ON sup.supplier_id = po.supplier_id
WHERE s.status IN ('planned', 'in_transit', 'delayed')
ORDER BY m.criticality, s.eta_date;


-- 5. Events in countries where we have suppliers (country-level exposure)
SELECT re.title, re.country_code, sup.supplier_name, re.severity
FROM risk_events re
JOIN suppliers sup ON sup.country_code = re.country_code
ORDER BY re.severity DESC;

-- 6. PREVIEW OF PHASE 4: our moving or planned shipments whose route
--    passes through a place with an active risk event

SELECT m.material_id, m.material_name, m.criticality,
       ROUND(i.on_hand_qty / i.avg_daily_consumption, 1) AS days_of_stock,
       COUNT(DISTINCT s.shipment_id) AS exposed_shipments,
       COUNT(DISTINCT en.node_id)    AS risky_places_on_route,
       COUNT(DISTINCT re.event_id)   AS risk_events
FROM risk_events re
JOIN event_nodes en     ON en.event_id = re.event_id
JOIN route_legs rl      ON rl.to_node_id = en.node_id
JOIN shipments s        ON s.route_id  = rl.route_id
JOIN purchase_orders po ON po.po_id    = s.po_id
JOIN materials m        ON m.material_id = po.material_id
JOIN inventory i        ON i.material_id = m.material_id
WHERE s.status IN ('planned', 'in_transit', 'delayed')
GROUP BY m.material_id, m.material_name, m.criticality, days_of_stock
ORDER BY m.criticality, days_of_stock;