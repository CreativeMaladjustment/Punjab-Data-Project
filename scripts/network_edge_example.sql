-- Starter read-only SQL queries to export Nodes and Edges from entities + entry_roles
-- for Gephi, NetworkX, or QGIS flow mapping (issue #170).
-- Includes self-loops (same entity or same city acting as both publisher and printer).

-- 1. Nodes (entities that appear as printer or publisher)
SELECT DISTINCT
    e.id,
    e.canonical_name AS label,
    e.primary_city
FROM entities e
JOIN entry_roles er ON er.entity_id = e.id
WHERE er.role IN ('publisher', 'printer')
ORDER BY e.id;

-- 2. Edges (publisher -> printer, aggregated by quarter and cities)
SELECT
    pub.entity_id AS source,
    prn.entity_id AS target,
    pub.city AS publisher_city,
    prn.city AS printer_city,
    pub.quarter,
    count(*) AS weight
FROM entry_roles pub
JOIN entry_roles prn
  ON prn.record_uid = pub.record_uid
 AND prn.role = 'printer'
WHERE pub.role = 'publisher'
  AND pub.entity_id IS NOT NULL
  AND prn.entity_id IS NOT NULL
GROUP BY pub.entity_id, prn.entity_id, pub.city, prn.city, pub.quarter
ORDER BY weight DESC;
