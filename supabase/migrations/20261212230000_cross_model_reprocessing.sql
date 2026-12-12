-- Cross-model reprocessing support (issue #192).
--
-- Previously, reprocess_requested_at / reprocess_note lived only on the
-- originally flagged (page_id, model_tag) row, and mark_extraction_reprocessed()
-- only fired when that exact same row transitioned back to status='success'.
--
-- Now:
--   1. Any active model can claim and reprocess a page that has a pending
--      reprocess_requested_at on any non-human extraction.
--   2. When a different model succeeds on that page, mark_extraction_reprocessed()
--      marks the new row as reprocessed (reprocessed_at, reprocess_count,
--      reprocess_note), and clear_cross_model_reprocess_flags() clears
--      reprocess_requested_at on the old row(s) and copies llm_extraction_previous
--      onto the new row if needed so QC comparison works across models.
--   3. select_canonical_extraction() ranks reprocessed extractions above
--      un-reprocessed ones (human:review > reprocessed > textparse:* > other).

create or replace function mark_extraction_reprocessed()
returns trigger as $$
DECLARE
    v_other_note text;
BEGIN
    IF OLD.reprocess_requested_at IS NOT NULL THEN
        NEW.reprocessed_at := now();
        NEW.reprocess_count := COALESCE(OLD.reprocess_count, 0) + 1;
        NEW.reprocess_requested_at := NULL;
    ELSIF NEW.model_tag <> 'human:review'
      AND NEW.model_tag NOT IN ('gemma-4-31b-it', 'gemma-4-26b-a4b-it') THEN
        SELECT r.reprocess_note
        INTO v_other_note
        FROM llm_extractions r
        WHERE r.page_id = NEW.page_id
          AND r.id <> NEW.id
          AND r.model_tag <> 'human:review'
          AND r.reprocess_requested_at IS NOT NULL
        ORDER BY r.reprocess_requested_at DESC
        LIMIT 1;

        IF FOUND THEN
            NEW.reprocessed_at := now();
            NEW.reprocess_count := COALESCE(OLD.reprocess_count, 0) + 1;
            NEW.reprocess_note := COALESCE(NEW.reprocess_note, v_other_note);
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

drop trigger if exists trigger_mark_extraction_reprocessed on llm_extractions;
create trigger trigger_mark_extraction_reprocessed
before insert or update on llm_extractions
for each row
when (NEW.status = 'success')
execute function mark_extraction_reprocessed();


create or replace function clear_cross_model_reprocess_flags()
returns trigger as $$
DECLARE
    v_old_id bigint;
BEGIN
    IF NEW.model_tag = 'human:review'
       OR NEW.model_tag IN ('gemma-4-31b-it', 'gemma-4-26b-a4b-it') THEN
        RETURN NULL;
    END IF;

    -- Find a pending cross-model request on this page (if any)
    SELECT r.id INTO v_old_id
    FROM llm_extractions r
    WHERE r.page_id = NEW.page_id
      AND r.id <> NEW.id
      AND r.model_tag <> 'human:review'
      AND r.reprocess_requested_at IS NOT NULL
    ORDER BY r.reprocess_requested_at DESC
    LIMIT 1;

    IF v_old_id IS NOT NULL THEN
        -- Carry the previous snapshot forward onto the new extraction if it
        -- doesn't already have one, so QC previous-vs-current comparison works.
        INSERT INTO llm_extraction_previous (extraction_id, snapshot_at, raw_text, entry_count, entries)
        SELECT NEW.id, p.snapshot_at, p.raw_text, p.entry_count, p.entries
        FROM llm_extraction_previous p
        WHERE p.extraction_id = v_old_id
        ON CONFLICT (extraction_id) DO NOTHING;

        UPDATE llm_extractions
        SET reprocess_requested_at = NULL
        WHERE page_id = NEW.page_id
          AND id <> NEW.id
          AND reprocess_requested_at IS NOT NULL;
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

drop trigger if exists trigger_clear_cross_model_reprocess_flags on llm_extractions;
create trigger trigger_clear_cross_model_reprocess_flags
after insert or update on llm_extractions
for each row
when (NEW.status = 'success' AND NEW.reprocessed_at IS NOT NULL)
execute function clear_cross_model_reprocess_flags();


-- Canonical precedence:
--   1: human:review (human correction)
--   2: reprocessed extraction (latest reprocessed_at wins)
--   3: textparse:* (text-based parsing after full OCR)
--   4: first successful vision/other model attempt
create or replace function select_canonical_extraction(
    p_page_id bigint DEFAULT NULL
)
returns table (
    page_id bigint,
    extraction_id bigint,
    model_tag text,
    priority int,
    entry_count int
) as $$
WITH ranked_extractions AS (
  SELECT
    le.page_id,
    le.id as extraction_id,
    le.model_tag,
    COUNT(ce.id) as entry_count,
    CASE
      WHEN le.model_tag = 'human:review' THEN 1
      WHEN le.reprocessed_at IS NOT NULL THEN 2
      WHEN le.model_tag LIKE 'textparse:%' THEN 3
      ELSE 4
    END as priority,
    ROW_NUMBER() OVER (
      PARTITION BY le.page_id,
        CASE
          WHEN le.model_tag = 'human:review' THEN 1
          WHEN le.reprocessed_at IS NOT NULL THEN 2
          WHEN le.model_tag LIKE 'textparse:%' THEN 3
          ELSE 4
        END
      ORDER BY le.reprocessed_at DESC NULLS LAST, le.created_at ASC
    ) as attempt_order
  FROM llm_extractions le
  LEFT JOIN catalogue_entries ce ON ce.extraction_id = le.id
  WHERE le.status = 'success'
    AND (p_page_id IS NULL OR le.page_id = p_page_id)
  GROUP BY le.id, le.page_id, le.model_tag, le.reprocessed_at, le.created_at
),
best_per_page AS (
  SELECT
    page_id,
    extraction_id,
    model_tag,
    entry_count,
    priority,
    ROW_NUMBER() OVER (
      PARTITION BY page_id
      ORDER BY priority ASC, attempt_order ASC
    ) as rank
  FROM ranked_extractions
)
SELECT
  page_id,
  extraction_id,
  model_tag,
  priority,
  entry_count
FROM best_per_page
WHERE rank = 1
$$ LANGUAGE SQL STABLE;
