-- Defer canonical sync to transaction commit and run at most once per page
-- per transaction (issue #174).
--
-- Previously, saving one extraction of N entries fired
-- trigger_llm_extraction_canonical once, trigger_canonical_entries_del once,
-- and trigger_canonical_entries_ins N times (once per INSERT statement), causing
-- N+2 full DELETE+INSERT syncs of catalogue_entries_canonical and leaving
-- ~N*(N+1)/2 dead tuples behind.
--
-- Switching both triggers to DEFERRABLE INITIALLY DEFERRED constraint triggers
-- guarded by a transaction-local setting (app.canonical_synced_pages) ensures
-- that all inserts/updates/deletes in a transaction complete first, and
-- refresh_canonical_extractions(page_id) runs once per affected page at COMMIT.

drop trigger if exists trigger_llm_extraction_canonical on llm_extractions;
drop trigger if exists trigger_canonical_entries_ins on catalogue_entries;
drop trigger if exists trigger_canonical_entries_upd on catalogue_entries;
drop trigger if exists trigger_canonical_entries_del on catalogue_entries;

create or replace function _canonical_sync_once_for_page(p_page_id bigint)
returns void as $$
DECLARE
    v_seen text;
BEGIN
    IF p_page_id IS NULL THEN
        RETURN;
    END IF;

    v_seen := coalesce(current_setting('app.canonical_synced_pages', true), '');
    IF position(',' || p_page_id::text || ',' in v_seen) > 0 THEN
        RETURN;
    END IF;

    PERFORM set_config(
        'app.canonical_synced_pages',
        CASE
            WHEN v_seen = '' THEN ',' || p_page_id::text || ','
            ELSE v_seen || p_page_id::text || ','
        END,
        true
    );

    PERFORM refresh_canonical_extractions(p_page_id);
END;
$$ LANGUAGE plpgsql;

create or replace function trigger_refresh_canonical_on_extraction()
returns trigger as $$
BEGIN
    IF NEW.status = 'success' THEN
        PERFORM _canonical_sync_once_for_page(NEW.page_id);
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

create or replace function trigger_sync_canonical_from_entry_deferred()
returns trigger as $$
DECLARE
    v_extraction_id bigint;
    v_page_id bigint;
    v_status text;
BEGIN
    v_extraction_id := COALESCE(NEW.extraction_id, OLD.extraction_id);
    IF v_extraction_id IS NULL THEN
        RETURN NULL;
    END IF;

    SELECT page_id, status
    INTO v_page_id, v_status
    FROM llm_extractions
    WHERE id = v_extraction_id;

    IF v_page_id IS NOT NULL AND v_status = 'success' THEN
        PERFORM _canonical_sync_once_for_page(v_page_id);
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

create constraint trigger trigger_llm_extraction_canonical
after insert or update on llm_extractions
deferrable initially deferred
for each row
execute function trigger_refresh_canonical_on_extraction();

create constraint trigger trigger_catalogue_entries_canonical
after insert or update or delete on catalogue_entries
deferrable initially deferred
for each row
execute function trigger_sync_canonical_from_entry_deferred();
