SELECT event_nodes fROM chainsight;
SELECT inventory fROM chainsight;
SELECT * FROM suppliers;

-- Query 1: Which materials will run out first?
SELECT m.material_id, m.material_name, m.criticality,
       ROUND(i.on_hand_qty / i.avg_daily_consumption, 1) AS days_of_stock
FROM inventory i
JOIN materials m ON m.material_id = i.material_id
ORDER BY days_of_stock
LIMIT 10;

-- Query 2: Which critical parts have no backup supplier
SELECT m.material_id, m.material_name, COUNT(*) AS suppliers
FROM materials m
JOIN supplier_materials sm ON sm.material_id = m.material_id
WHERE m.criticality = 'A'
GROUP BY m.material_id, m.material_name
HAVING COUNT(*) = 1;

-- Query 3: What's on its way through the Suez Canal?
SELECT s.shipment_id, m.material_name, sup.supplier_name, s.eta_date, s.status
FROM shipments s
JOIN purchase_orders po ON po.po_id = s.po_id
JOIN materials m        ON m.material_id = po.material_id
JOIN suppliers sup      ON sup.supplier_id = po.supplier_id
JOIN route_legs rl      ON rl.route_id = s.route_id
WHERE rl.to_node_id = 'CP_SUEZ'
  AND s.status IN ('in_transit', 'delayed')
ORDER BY s.eta_date;

SELECT s.shipment_id, m.material_name, sup.supplier_name, s.eta_date, s.status
FROM shipments s
JOIN purchase_orders po ON po.po_id = s.po_id
JOIN materials m        ON m.material_id = po.material_id
JOIN suppliers sup      ON sup.supplier_id = po.supplier_id
JOIN route_legs rl      ON rl.route_id = s.route_id
WHERE rl.to_node_id = 'RAIL_MOSCOW'
  AND s.status IN ('in_transit', 'delayed')
ORDER BY s.eta_date;

SELECT s.shipment_id, m.material_name, s.departure_date, s.eta_date, s.status
FROM shipments s
JOIN purchase_orders po ON po.po_id = s.po_id
JOIN materials m        ON m.material_id = po.material_id
WHERE s.route_id = 'R_XIAN_WAW_RAIL'
  AND s.status IN ('planned', 'in_transit', 'delayed')
ORDER BY s.eta_date;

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

SELECT material_name, risk_category, risk_index, days_of_stock,
       exposed_shipments, value_at_risk_eur, explanation
FROM risk_scores
WHERE run_date = CURDATE()
ORDER BY risk_index DESC;

SELECT material_name, risk_category, risk_index, value_at_risk_eur
FROM risk_scores
WHERE run_date = CURDATE() AND risk_category IN ('Critical', 'High')
ORDER BY value_at_risk_eur DESC;