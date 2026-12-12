# Schema design evaluation (Issue #169)

This document evaluates three schema enhancements requested in
[Issue #169](https://github.com/CreativeMaladjustment/Punjab-Data-Project/issues/169)
against the current processing and canonical layers (`supabase/migrations/`,
[CANONICAL.md](CANONICAL.md), [pipeline/schema.md](pipeline/schema.md)). Following
[D-001](DECISIONS.md), all proposed additions keep the verbatim extracted columns in
`catalogue_entries` untouched and place derived/normalized structures in the
canonical or analytical layers.

---

## 1. Record identifiers: `(page_id, entry_index)` vs. stable GUID

### Current state
- **`catalogue_entries`**: `id bigint generated always as identity primary key`,
  `unique (extraction_id, entry_index)`.
- **`catalogue_entries_canonical`**: `id bigint generated always as identity primary key`,
  `unique (page_id, entry_index)`. However, `sync_canonical_entries()` does
  `DELETE FROM catalogue_entries_canonical ...; INSERT INTO catalogue_entries_canonical ...;`
  on every canonical refresh or trigger update (`20261025140000_canonical_entries_copy.sql`).
  As a result, **`catalogue_entries_canonical.id` is regenerated on every sync** and
  cannot be used as a stable foreign key or external reference.
- **`canonical_entry_notes`**: keyed by `(page_id, entry_index)` (`20261025190000_add_canonical_entry_notes.sql`).
- **`llm_extraction_previous`**: snapshots `catalogue_entries` as JSONB without `id`
  (`20261213100000_reprocessing_loop.sql`), and `api/index.py`'s `_compare_entries()`
  aligns previous vs. current entries purely by array index (`entry_index`).

### Where `(page_id, entry_index)` breaks
1. **Unstable surrogate ID:** Any external export, citation, or downstream GIS/network
   table pointing at `catalogue_entries_canonical.id` breaks whenever a page re-syncs.
2. **Index shift on reprocessing or edits:** If a reprocessed extraction captures one
   previously missed entry in the middle of a page, every subsequent `entry_index` on
   that page shifts by `+1`. Notes in `canonical_entry_notes` and positional diffs in
   `_compare_entries()` then attach to the wrong entry.
3. **Cross-extraction grouping:** Two different models extracting the same page can
   split or merge entries differently, so `entry_index = 3` in `glm-ocr` is not
   guaranteed to be `entry_index = 3` in `gemini-3.5-flash-lite`.

### Recommendation
1. **Add `record_uid uuid not null default gen_random_uuid()`** to `catalogue_entries`
   and copy it into `catalogue_entries_canonical.record_uid` (with a unique index).
   Because `sync_canonical_entries()` copies `ce.record_uid` from the winning
   extraction instead of generating a new ID, `record_uid` stays stable across
   canonical syncs.
2. **Carry `record_uid` forward on `human:review` edits** (when `save_human_edit()`
   saves a correction seeded from a model's extraction, preserve the source
   `record_uid` for unchanged/edited rows and generate new UUIDs only for newly
   added rows).
3. **Do not rely on `record_uid` alone to match *across* independent model runs:**
   a fresh LLM extraction creates new `catalogue_entries` rows with new UUIDs.
   Cross-extraction comparison (`_compare_entries()`) and note re-attachment should
   match by `(reg, serial)` first (when present) and fall back to `(entry_index)` /
   title similarity.

---

## 2. Periodicals / zines vs. books and monographs

### Current state
`catalogue_entries` has no `publication_kind` or series/work column. Periodicals
and multi-issue serials appear in the same flat table as standalone books and
monographs. Clues are currently spread across:
- `section` (section headers sometimes explicitly indicate periodicals)
- `title`, `edition`, `notes`, and `gloss` (e.g. `Vol.`, `No.`, `Part`, `Issue`,
  `Monthly`, `Weekly`, `Quarterly`, `Gazette`, `Journal`, `Magazine`, `Akhbar`,
  `Risala`)
- Repeated consecutive entries on a page with the same title / `Ditto` in `title`
  or `author` representing consecutive issues registered in the same quarter.

### Recommendation
Keep `catalogue_entries` verbatim and add a **canonical classification + series layer**:
1. **Derived `publication_kind` on `catalogue_entries_canonical`** (or a companion
   `canonical_entry_classifications` table to avoid bloating `catalogue_entries_canonical`):
   - Values: `'book'`, `'periodical_issue'`, `'monograph'`, `'unknown'`.
   - Populated in two passes:
     1. Deterministic SQL/regex rules (section header, issue/volume markers in
        `title`/`edition`/`notes`, consecutive same-title entries).
     2. Optional LLM classification pass on ambiguous entries (passing `section`,
        `title`, `edition`, `pp_verbatim`, `gloss`, `notes`).
2. **`periodical_series` lookup + link:**
   - Group recurring issues under a normalized `series_key` (normalized title +
     language) so analysis can distinguish "10 issues of one periodical" from "10
     distinct books" without deleting or merging the underlying issue rows.

---

## 3. Role overlaps (printer, publisher, bookseller, author, translator)

### Current state
As documented in [pipeline/schema.md](pipeline/schema.md):
- `publisher` may hold `"Author"` (self-published) or a bookseller's name/note.
- `author` may carry inline role annotations such as `(tr. ...)` or `(ed. ...)`.
- The same organization or person frequently acts as **both** `printer` and
  `publisher`, or switches roles over time and across cities (e.g. Lahore vs.
  Multan).
- `field_value_map` (`20261025160000_add_field_value_map.sql`) currently normalizes
  `lang`, `pubcity`, `pcity`, `publisher`, and `printer` independently per field — so
  the same press appearing in `printer` and `publisher` has two separate
  `field_value_map` entries with no shared entity ID.

### Recommendation
Keep raw `printer`, `publisher`, `author` columns verbatim, and introduce a
lightweight **entity + role** model on top of `field_value_map`:
1. **`entities` table** (`id`, `canonical_name`, `entity_type`, `primary_city`):
   unifies a press, publisher, bookseller, or person across `printer`, `publisher`,
   and `author` (for example, linking `field_value_map` rows for `field IN ('printer', 'publisher')`
   that share the same `norm_key` + city).
2. **`entry_roles` (or materialized view) keyed by `record_uid`:**
   - `(record_uid, entity_id, role, city, quarter)` where `role` is one of
     `printer`, `publisher`, `bookseller`, `author`, `translator`, `editor`,
     `self_published`.
   - Role qualifiers like `(tr. ...)`, `(ed. ...)`, `bookseller`, and `publisher = 'Author'`
     are parsed into explicit `role` rows rather than overwriting the raw strings.
3. **Analytical payoff:** Enables direct SQL/graph queries for:
   - Printer–publisher loyalty by city and quarter (`printer` entity vs. `publisher`
     entity, including self-loops where `printer_entity_id = publisher_entity_id`).
   - Role transitions over time (when a bookseller or printer begins appearing as
     a publisher).

---

## Measured corpus baseline (2026-12-12)

From `scripts/schema_169_probe.sql` (run `49002469518`) over
`catalogue_entries_canonical` (**59,674 entries** across **22,428 pages**):

| Area | Metric | Count | Share / Notes |
|---|---|---:|---|
| Record IDs | `has_reg` | 2,423 | 4.1% |
| Record IDs | `has_serial` | 18,260 | 30.6% |
| Record IDs | `has_both` | 2,372 | 4.0% (~69% have neither) |
| Periodicals | `section` mentions periodical/journal/magazine/gazette/newspaper | 1,621 | 2.7% |
| Periodicals | `title`/`edition`/`notes` issue markers (`vol.`, `no.`, `akhbar`, `risala`, etc.) | 5,680 | 9.5% |
| Periodicals | Unresolved `title` is ditto | 0 | All resolved |
| Role overlaps | Same `printer` and `publisher` on same entry | 2,840 | 4.8% |
| Role overlaps | `publisher` is `"Author"` | 1,849 | 3.1% |
| Role overlaps | `bookseller` mentioned in `publisher` or `notes` | 1,829 | 3.1% |
| Role overlaps | `author` has role note (`(tr.)`, `(ed.)`, `(comp.)`) | 599 | 1.0% |
| Role overlaps | Distinct normalized names appearing as **both** `printer` (8,516) and `publisher` (16,724) | 2,437 | ~28.6% of distinct printers |

## Implementation plan
1. **Migration 1 (`record_uid`):** Add `record_uid uuid` to `catalogue_entries` and
   `catalogue_entries_canonical`, surface it in `canonical_entries_view`, and
   backfill existing rows via `scripts/backfill_record_uid.sql` (kept out of the
   migration to stay under Supabase's statement timeout).
2. **Migration 2 (Periodicals & roles):** Add derived `publication_kind` /
   `periodical_series` and `entities` / `entry_roles` on top of `record_uid` and
   `field_value_map`.
