-- Reprocessing loop (issue #165): track which extractions a reviewer asked to have
-- redone, keep the previous version so the QC page can compare, remember the reviewer's
-- note so the extraction prompt can use it, and mark extractions once they were redone.
--
--   reprocess_requested_at  set when a reviewer marks "needs reprocessing"; cleared when the
--                           redo succeeds. While set, the page is in the reprocessing queue.
--   reprocess_note          the reviewer's note from the latest request; passed into the
--                           model's prompt on the redo and kept for display afterwards.
--   reprocessed_at          when the latest redo succeeded (the "reprocessed" flag).
--   reprocess_count         how many times this extraction has been redone.
--
-- llm_extraction_previous holds ONE superseded version per extraction (the latest one):
-- the parsed entries and the model's raw reply from before the redo. It is written when the
-- reviewer asks for reprocessing, i.e. before a worker claims the row and clears raw_text.
-- Kept to one row per extraction on purpose: the free-tier database is nearly full
-- (SUPABASE_STORAGE.md) and only flagged pages ever get a row.

alter table llm_extractions
    add column if not exists reprocess_requested_at timestamptz,
    add column if not exists reprocess_note text,
    add column if not exists reprocessed_at timestamptz,
    add column if not exists reprocess_count int not null default 0;

create index if not exists llm_extractions_reprocess_requested_idx
    on llm_extractions (reprocess_requested_at) where reprocess_requested_at is not null;
create index if not exists llm_extractions_reprocessed_idx
    on llm_extractions (reprocessed_at) where reprocessed_at is not null;

create table if not exists llm_extraction_previous (
    extraction_id bigint primary key references llm_extractions (id) on delete cascade,
    snapshot_at timestamptz not null default now(),
    raw_text text,
    entry_count int not null,
    entries jsonb not null
);


-- When a flagged extraction is saved as a success again, mark it reprocessed. Done in the
-- database, not in each extraction script, so every script that can reclaim a flagged row
-- (vision, Gemini, text parse, HF) marks it the same way. Fires for the DO UPDATE branch of
-- the scripts' INSERT ... ON CONFLICT upsert as well as for plain UPDATEs.
create or replace function mark_extraction_reprocessed()
returns trigger as $$
BEGIN
    NEW.reprocessed_at := now();
    NEW.reprocess_count := OLD.reprocess_count + 1;
    NEW.reprocess_requested_at := NULL;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

drop trigger if exists trigger_mark_extraction_reprocessed on llm_extractions;
create trigger trigger_mark_extraction_reprocessed
before update on llm_extractions
for each row
when (NEW.status = 'success' and OLD.reprocess_requested_at is not null)
execute function mark_extraction_reprocessed();


-- Backfill the pages that were already marked "needs reprocessing" before this existed.
-- Latest non-notes verdict per extraction decides.
with latest as (
    select distinct on (qr.extraction_id)
           qr.extraction_id, qr.verdict, qr.note, qr.created_at
    from qc_reviews qr
    where qr.verdict <> 'notes_saved'
    order by qr.extraction_id, qr.created_at desc, qr.id desc
),
flagged as (
    select le.id, l.note, l.created_at as flagged_at,
           (le.status = 'success' and le.created_at > l.created_at) as redone
    from latest l
    join llm_extractions le on le.id = l.extraction_id
    where l.verdict = 'needs_reprocessing' and le.model_tag <> 'human:review'
)
-- 1. not yet redone: back in the queue, with the note
update llm_extractions le
set reprocess_requested_at = f.flagged_at,
    reprocess_note = f.note
from flagged f
where le.id = f.id and not f.redone and le.reprocess_requested_at is null;

-- 2. already redone (the redo succeeded after the verdict): mark reprocessed
update llm_extractions le
set reprocessed_at = le.created_at,
    reprocess_count = 1,
    reprocess_note = f.note
from (
    select distinct on (qr.extraction_id) qr.extraction_id, qr.verdict, qr.note, qr.created_at
    from qc_reviews qr
    where qr.verdict <> 'notes_saved'
    order by qr.extraction_id, qr.created_at desc, qr.id desc
) f
where le.id = f.extraction_id and f.verdict = 'needs_reprocessing'
  and le.status = 'success' and le.created_at > f.created_at
  and le.reprocessed_at is null and le.model_tag <> 'human:review';

-- Snapshot the entries of queued extractions that still hold their old entries, so the
-- comparison works for the pages that were flagged before this migration.
insert into llm_extraction_previous (extraction_id, raw_text, entry_count, entries)
select le.id, le.raw_text, count(ce.id),
       coalesce(jsonb_agg(to_jsonb(ce) - 'id' - 'extraction_id' - 'created_at' order by ce.entry_index), '[]'::jsonb)
from llm_extractions le
join catalogue_entries ce on ce.extraction_id = le.id
where le.reprocess_requested_at is not null
group by le.id, le.raw_text
on conflict (extraction_id) do nothing;
