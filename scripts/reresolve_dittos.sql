-- Re-resolve unresolved ditto marks in catalogue_entries (and sync canonical).
--
-- Why unresolved dittos remain after the BEFORE INSERT trigger:
--   1. Out-of-order page extraction: page N is inserted before page N-1, so
--      the first-entry trigger finds no predecessor yet and leaves the mark.
--   2. Predecessor lookup picked an empty OCR-only extraction (gemma-4-*).
--   3. Variants like '--do--' or leading/trailing whitespace were not matched.
--
-- Dry run (default) prints current unresolved counts and how many rows have a
-- resolvable predecessor; real run updates catalogue_entries iteratively until
-- fixed point (trigger_canonical_entries_upd automatically resyncs canonical).
-- Never modifies human:review extractions.

\echo '== Unresolved dittos in catalogue_entries_canonical (by field) =='
SELECT f.field, count(*) AS entries, count(DISTINCT c.page_id) AS pages
FROM catalogue_entries_canonical c
CROSS JOIN LATERAL (VALUES
    ('author', c.author), ('printer', c.printer), ('pcity', c.pcity),
    ('publisher', c.publisher), ('pubcity', c.pubcity),
    ('title', c.title), ('date', c.date)
) AS f(field, val)
WHERE f.val ~* '^\s*(ditto\.?|do\.?|-+do-+)\s*$'
GROUP BY f.field
ORDER BY entries DESC;

\echo '== Unresolved dittos in catalogue_entries (non-human, by field) =='
SELECT f.field, count(*) AS entries
FROM catalogue_entries ce
JOIN llm_extractions le ON le.id = ce.extraction_id
CROSS JOIN LATERAL (VALUES
    ('author', ce.author), ('printer', ce.printer), ('pcity', ce.pcity),
    ('publisher', ce.publisher), ('pubcity', ce.pubcity),
    ('title', ce.title), ('date', ce.date)
) AS f(field, val)
WHERE le.model_tag <> 'human:review'
  AND f.val ~* '^\s*(ditto\.?|do\.?|-+do-+)\s*$'
GROUP BY f.field
ORDER BY entries DESC;

\if :dry_run
\echo '== Dry run: no rows modified. Untick dry_run and type RERESOLVE to apply. =='
\else

CREATE OR REPLACE FUNCTION pg_temp.is_ditto(val TEXT) RETURNS BOOLEAN AS $$
  SELECT val IS NOT NULL AND val ~* '^\s*(ditto\.?|do\.?|-+do-+)\s*$';
$$ LANGUAGE SQL IMMUTABLE;

CREATE OR REPLACE FUNCTION pg_temp.prev_page_field(p_page_id BIGINT, p_field TEXT) RETURNS TEXT AS $$
DECLARE
  v_pred_page_id BIGINT;
  v_result TEXT;
BEGIN
  SELECT p2.id INTO v_pred_page_id
  FROM pages p1
  JOIN pages p2
    ON p2.pcloud_fileid = p1.pcloud_fileid
   AND p2.page_no < p1.page_no
   AND p2.excluded_at IS NULL
  WHERE p1.id = p_page_id
    AND EXISTS (
      SELECT 1
      FROM llm_extractions le2
      JOIN catalogue_entries ce2 ON ce2.extraction_id = le2.id
      WHERE le2.page_id = p2.id AND le2.status = 'success'
    )
  ORDER BY p2.page_no DESC
  LIMIT 1;

  IF v_pred_page_id IS NULL THEN
    RETURN NULL;
  END IF;

  -- Prefer the canonical winning extraction on the predecessor page if one
  -- exists and has entries, otherwise fall back to the latest non-empty
  -- successful extraction.
  EXECUTE format(
    'SELECT ce.%I
     FROM llm_extractions le
     JOIN catalogue_entries ce ON ce.extraction_id = le.id
     LEFT JOIN page_extractions_canonical pec ON pec.extraction_id = le.id
     WHERE le.page_id = $1 AND le.status = ''success''
     ORDER BY (pec.extraction_id IS NOT NULL) DESC, le.created_at DESC, ce.entry_index DESC
     LIMIT 1',
    p_field
  ) INTO v_result USING v_pred_page_id;

  IF pg_temp.is_ditto(v_result) THEN
    RETURN NULL;
  END IF;
  RETURN v_result;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
  v_round INT := 0;
  v_step1_updated INT := 0;
  v_step2_updated INT := 0;
  v_total_updated INT := 0;
BEGIN
  LOOP
    v_round := v_round + 1;
    EXIT WHEN v_round > 10;

    -- 1. Resolve first entry of each extraction that still has a ditto mark
    WITH first_entries AS (
      SELECT DISTINCT ON (ce.extraction_id)
             ce.id, le.page_id,
             ce.author, ce.title, ce.date, ce.printer, ce.pcity, ce.publisher, ce.pubcity
      FROM catalogue_entries ce
      JOIN llm_extractions le ON le.id = ce.extraction_id
      WHERE le.model_tag <> 'human:review'
      ORDER BY ce.extraction_id, ce.entry_index ASC
    ),
    targets AS (
      SELECT * FROM first_entries
      WHERE pg_temp.is_ditto(author)
         OR pg_temp.is_ditto(title)
         OR pg_temp.is_ditto(date)
         OR pg_temp.is_ditto(printer)
         OR pg_temp.is_ditto(pcity)
         OR pg_temp.is_ditto(publisher)
         OR pg_temp.is_ditto(pubcity)
    ),
    resolved AS (
      SELECT id,
        CASE WHEN pg_temp.is_ditto(author)    THEN COALESCE(pg_temp.prev_page_field(page_id, 'author'), author)       ELSE author END AS new_author,
        CASE WHEN pg_temp.is_ditto(title)     THEN COALESCE(pg_temp.prev_page_field(page_id, 'title'), title)         ELSE title END AS new_title,
        CASE WHEN pg_temp.is_ditto(date)      THEN COALESCE(pg_temp.prev_page_field(page_id, 'date'), date)           ELSE date END AS new_date,
        CASE WHEN pg_temp.is_ditto(printer)   THEN COALESCE(pg_temp.prev_page_field(page_id, 'printer'), printer)     ELSE printer END AS new_printer,
        CASE WHEN pg_temp.is_ditto(pcity)     THEN COALESCE(pg_temp.prev_page_field(page_id, 'pcity'), pcity)         ELSE pcity END AS new_pcity,
        CASE WHEN pg_temp.is_ditto(publisher) THEN COALESCE(pg_temp.prev_page_field(page_id, 'publisher'), publisher) ELSE publisher END AS new_publisher,
        CASE WHEN pg_temp.is_ditto(pubcity)   THEN COALESCE(pg_temp.prev_page_field(page_id, 'pubcity'), pubcity)     ELSE pubcity END AS new_pubcity
      FROM targets
    )
    UPDATE catalogue_entries ce
    SET author = r.new_author,
        title = r.new_title,
        date = r.new_date,
        printer = r.new_printer,
        pcity = r.new_pcity,
        publisher = r.new_publisher,
        pubcity = r.new_pubcity
    FROM resolved r
    WHERE ce.id = r.id
      AND (
        ce.author    IS DISTINCT FROM r.new_author OR
        ce.title     IS DISTINCT FROM r.new_title OR
        ce.date      IS DISTINCT FROM r.new_date OR
        ce.printer   IS DISTINCT FROM r.new_printer OR
        ce.pcity     IS DISTINCT FROM r.new_pcity OR
        ce.publisher IS DISTINCT FROM r.new_publisher OR
        ce.pubcity   IS DISTINCT FROM r.new_pubcity
      );

    GET DIAGNOSTICS v_step1_updated = ROW_COUNT;
    v_total_updated := v_total_updated + v_step1_updated;

    -- 2. Resolve within-page chains (only for extractions that still have a ditto)
    WITH RECURSIVE dirty_extractions AS (
      SELECT DISTINCT ce.extraction_id
      FROM catalogue_entries ce
      JOIN llm_extractions le ON le.id = ce.extraction_id
      WHERE le.model_tag <> 'human:review'
        AND (
          pg_temp.is_ditto(ce.author)
          OR pg_temp.is_ditto(ce.title)
          OR pg_temp.is_ditto(ce.date)
          OR pg_temp.is_ditto(ce.printer)
          OR pg_temp.is_ditto(ce.pcity)
          OR pg_temp.is_ditto(ce.publisher)
          OR pg_temp.is_ditto(ce.pubcity)
        )
    ),
    numbered AS (
      SELECT ce.id, ce.extraction_id,
             ROW_NUMBER() OVER (PARTITION BY ce.extraction_id ORDER BY ce.entry_index) AS rn,
             ce.author, ce.title, ce.date, ce.printer, ce.pcity, ce.publisher, ce.pubcity
      FROM catalogue_entries ce
      JOIN dirty_extractions de ON de.extraction_id = ce.extraction_id
    ),
    chain AS (
      SELECT id, extraction_id, rn,
             author, title, date, printer, pcity, publisher, pubcity
      FROM numbered
      WHERE rn = 1
      UNION ALL
      SELECT n.id, n.extraction_id, n.rn,
             CASE WHEN pg_temp.is_ditto(n.author)    THEN c.author    ELSE n.author END,
             CASE WHEN pg_temp.is_ditto(n.title)     THEN c.title     ELSE n.title END,
             CASE WHEN pg_temp.is_ditto(n.date)      THEN c.date      ELSE n.date END,
             CASE WHEN pg_temp.is_ditto(n.printer)   THEN c.printer   ELSE n.printer END,
             CASE WHEN pg_temp.is_ditto(n.pcity)     THEN c.pcity     ELSE n.pcity END,
             CASE WHEN pg_temp.is_ditto(n.publisher) THEN c.publisher ELSE n.publisher END,
             CASE WHEN pg_temp.is_ditto(n.pubcity)   THEN c.pubcity   ELSE n.pubcity END
      FROM numbered n
      JOIN chain c ON c.extraction_id = n.extraction_id AND n.rn = c.rn + 1
    )
    UPDATE catalogue_entries ce
    SET author = c.author,
        title = c.title,
        date = c.date,
        printer = c.printer,
        pcity = c.pcity,
        publisher = c.publisher,
        pubcity = c.pubcity
    FROM chain c
    WHERE ce.id = c.id
      AND (
        ce.author    IS DISTINCT FROM c.author OR
        ce.title     IS DISTINCT FROM c.title OR
        ce.date      IS DISTINCT FROM c.date OR
        ce.printer   IS DISTINCT FROM c.printer OR
        ce.pcity     IS DISTINCT FROM c.pcity OR
        ce.publisher IS DISTINCT FROM c.publisher OR
        ce.pubcity   IS DISTINCT FROM c.pubcity
      );

    GET DIAGNOSTICS v_step2_updated = ROW_COUNT;
    v_total_updated := v_total_updated + v_step2_updated;

    EXIT WHEN v_step1_updated = 0 AND v_step2_updated = 0;
  END LOOP;

  RAISE NOTICE 'Ditto re-resolution finished in % round(s); % row updates applied.', v_round, v_total_updated;
END $$;

\echo '== Remaining unresolved dittos in catalogue_entries_canonical (AFTER) =='
SELECT f.field, count(*) AS entries, count(DISTINCT c.page_id) AS pages
FROM catalogue_entries_canonical c
CROSS JOIN LATERAL (VALUES
    ('author', c.author), ('printer', c.printer), ('pcity', c.pcity),
    ('publisher', c.publisher), ('pubcity', c.pubcity),
    ('title', c.title), ('date', c.date)
) AS f(field, val)
WHERE f.val ~* '^\s*(ditto\.?|do\.?|-+do-+)\s*$'
GROUP BY f.field
ORDER BY entries DESC;

\endif
