-- Add a stable UUID (record_uid) to catalogue_entries and propagate it to
-- catalogue_entries_canonical and canonical_entries_view (issue #169).
--
-- Why nullable first + separate backfill:
--   Adding a column with DEFAULT gen_random_uuid() rewrites the entire table in
--   Postgres (because gen_random_uuid() is volatile), which risks hitting
--   Supabase's ~2-minute migration statement timeout and temporarily doubling
--   table size on the 500 MB free tier. Adding a nullable column + setting
--   DEFAULT for future inserts is instant; existing rows are backfilled in
--   batches via scripts/backfill_record_uid.sql.

alter table catalogue_entries add column if not exists record_uid uuid;
alter table catalogue_entries alter column record_uid set default gen_random_uuid();
create unique index if not exists catalogue_entries_record_uid_idx
    on catalogue_entries (record_uid)
    where record_uid is not null;

alter table catalogue_entries_canonical add column if not exists record_uid uuid;
create unique index if not exists catalogue_entries_canonical_record_uid_idx
    on catalogue_entries_canonical (record_uid)
    where record_uid is not null;

-- Keep sync_canonical_entries() in sync: copy ce.record_uid so canonical rows
-- retain a stable identifier across DELETE + INSERT resyncs.
create or replace function sync_canonical_entries(p_page_id bigint DEFAULT NULL)
returns void as $$
BEGIN
    UPDATE page_extractions_canonical pec
    SET entry_count = (SELECT COUNT(*) FROM catalogue_entries ce WHERE ce.extraction_id = pec.extraction_id)
    WHERE pec.extraction_id IS NOT NULL
      AND (p_page_id IS NULL OR pec.page_id = p_page_id);

    DELETE FROM catalogue_entries_canonical cec
    WHERE (p_page_id IS NULL OR cec.page_id = p_page_id);

    INSERT INTO catalogue_entries_canonical (
        page_id, entry_index, record_uid, source_extraction_id, model_tag, priority,
        quarter, pdf_page, printed_page, section, lang, char_qualifier, topic,
        serial, reg, copies, printer_verbatim, printer, pcity, author, title,
        title_native, gloss, pp_verbatim, publisher, pubcity, date, price,
        edition, format, method, educ, copyright, notes, marks, flags,
        source_folder, source_pdf
    )
    SELECT
        pec.page_id, ce.entry_index, ce.record_uid, pec.extraction_id, pec.model_tag, pec.priority,
        ce.quarter, ce.pdf_page, ce.printed_page, ce.section, ce.lang, ce.char_qualifier, ce.topic,
        ce.serial, ce.reg, ce.copies, ce.printer_verbatim, ce.printer, ce.pcity, ce.author, ce.title,
        ce.title_native, ce.gloss, ce.pp_verbatim, ce.publisher, ce.pubcity, ce.date, ce.price,
        ce.edition, ce.format, ce.method, ce.educ, ce.copyright, ce.notes, ce.marks, ce.flags,
        ce.source_folder, ce.source_pdf
    FROM page_extractions_canonical pec
    JOIN catalogue_entries ce ON ce.extraction_id = pec.extraction_id
    WHERE (p_page_id IS NULL OR pec.page_id = p_page_id);

    PERFORM map_new_field_values(p_page_id);
    PERFORM apply_catalogue_dates(p_page_id);
    PERFORM infer_catalogue_dates(p_page_id);
END;
$$ LANGUAGE plpgsql;

-- Expose record_uid in canonical_entries_view (appended at end so CREATE OR
-- REPLACE VIEW works cleanly without dropping dependents).
create or replace view canonical_entries_view as
select
    cec.page_id,
    cec.entry_index,
    cec.model_tag,
    cec.priority,
    cec.serial,
    cec.reg,
    cec.title,
    tt.english_translation as title_en,
    cec.author,
    cec.gloss,
    coalesce(mp.canonical_value, cec.publisher) as publisher,
    coalesce(mc.canonical_value, cec.pubcity) as pubcity,
    cec.pp_verbatim,
    coalesce(mr.canonical_value, cec.printer) as printer,
    coalesce(mpc.canonical_value, cec.pcity) as pcity,
    cec.printer_verbatim,
    cec.date,
    cec.date_iso,
    cec.date_end,
    cec.date_precision,
    cec.date_status,
    cec.date_basis,
    cec.date_est_from,
    cec.date_est_to,
    cec.date_era,
    en.note as reviewer_note,
    cec.copies,
    cec.price,
    cec.edition,
    cec.format,
    cec.method,
    cec.educ,
    cec.copyright,
    coalesce(ml.canonical_value, cec.lang) as lang,
    cec.char_qualifier,
    cec.title_native,
    cec.topic,
    cec.section,
    cec.quarter,
    cec.pdf_page,
    cec.printed_page,
    cec.marks,
    cec.flags,
    cec.notes,
    cec.record_uid
from catalogue_entries_canonical cec
left join title_translations tt on tt.original_title = cec.title and not tt.is_english
left join field_value_map ml  on ml.field  = 'lang'      and ml.raw_value  = cec.lang
left join field_value_map mc  on mc.field  = 'pubcity'   and mc.raw_value  = cec.pubcity
left join field_value_map mpc on mpc.field = 'pcity'     and mpc.raw_value = cec.pcity
left join field_value_map mp  on mp.field  = 'publisher' and mp.raw_value  = cec.publisher
left join field_value_map mr  on mr.field  = 'printer'   and mr.raw_value  = cec.printer
left join canonical_entry_notes en on en.page_id = cec.page_id and en.entry_index = cec.entry_index;
