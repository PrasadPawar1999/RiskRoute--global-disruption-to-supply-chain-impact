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

