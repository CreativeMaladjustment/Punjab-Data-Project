-- Backfill record_uid on existing catalogue_entries and catalogue_entries_canonical
-- rows (issue #169). Dry run by default; untick dry_run and type BACKFILL to run.
--
-- Note: updating catalogue_entries fires trigger_canonical_entries_upd per batch
-- for any affected winning pages, which also copies record_uid into
-- catalogue_entries_canonical. A final UPDATE on catalogue_entries_canonical
-- catches any canonical rows whose source extraction was already updated or
-- whose source_extraction_id still points at catalogue_entries.

\echo '== Rows missing record_uid (BEFORE) =='
SELECT
    (SELECT count(*) FROM catalogue_entries WHERE record_uid IS NULL) AS catalogue_entries_missing,
    (SELECT count(*) FROM catalogue_entries_canonical WHERE record_uid IS NULL) AS canonical_missing;

\if :dry_run
\echo '== Dry run: no rows modified. Untick dry_run and type BACKFILL to apply. =='
\else

-- Disable trigger_canonical_entries_upd during the bulk backfill so we don't
-- trigger 22k full DELETE+INSERT page resyncs (see SUPABASE_STORAGE.md / #174).
-- Instead, we copy record_uid directly into catalogue_entries_canonical right after.
ALTER TABLE catalogue_entries DISABLE TRIGGER trigger_canonical_entries_upd;

UPDATE catalogue_entries
SET record_uid = gen_random_uuid()
WHERE record_uid IS NULL;

ALTER TABLE catalogue_entries ENABLE TRIGGER trigger_canonical_entries_upd;

UPDATE catalogue_entries_canonical cec
SET record_uid = ce.record_uid
FROM catalogue_entries ce
WHERE ce.extraction_id = cec.source_extraction_id
  AND ce.entry_index = cec.entry_index
  AND cec.record_uid IS NULL;

-- Fallback for any orphaned canonical rows without a matching source entry
UPDATE catalogue_entries_canonical
SET record_uid = gen_random_uuid()
WHERE record_uid IS NULL;

\echo '== Rows missing record_uid (AFTER) =='
SELECT
    (SELECT count(*) FROM catalogue_entries WHERE record_uid IS NULL) AS catalogue_entries_missing,
    (SELECT count(*) FROM catalogue_entries_canonical WHERE record_uid IS NULL) AS canonical_missing;

\endif
