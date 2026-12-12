-- Backfill canonical_entry_classifications, entities, and entry_roles
-- for existing canonical rows (issue #169, Migration 2).
-- Dry run by default; untick dry_run and type BACKFILL to apply.

\echo '== Current counts (BEFORE) =='
SELECT
    (SELECT count(*) FROM canonical_entry_classifications) AS classifications,
    (SELECT count(*) FROM entities) AS entities,
    (SELECT count(*) FROM entry_roles) AS entry_roles;

\if :dry_run
\echo '== Dry run: no rows modified. Untick dry_run and type BACKFILL to apply. =='
\else

SELECT classify_canonical_entries(NULL);
SELECT populate_entry_roles(NULL);

\echo '== Classifications by publication_kind and basis (AFTER) =='
SELECT publication_kind, classification_basis, count(*) AS entries
FROM canonical_entry_classifications
GROUP BY publication_kind, classification_basis
ORDER BY entries DESC;

\echo '== Entities & roles (AFTER) =='
SELECT count(*) AS total_entities FROM entities;

SELECT role, count(*) AS entries, count(DISTINCT entity_id) AS distinct_entities
FROM entry_roles
GROUP BY role
ORDER BY entries DESC;

\endif
