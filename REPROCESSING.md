# Reprocessing loop

How a reviewer sends an extraction back, how it gets redone with the reviewer's note, and
how the redo is compared with the version it replaced. Built for issue #165.

## The loop

1. **Flag it.** On a QC page (`/qc/<page>`), write what's wrong in the note box and press
   **Needs reprocessing**. The database records, on that extraction (`llm_extractions`):
   `reprocess_requested_at`, `reprocess_note`. The extraction is reset to a stale failure, as
   before, so a worker can claim it. The version being rejected is saved first, in
   `llm_extraction_previous` (parsed entries + the model's raw reply; one row per extraction,
   the latest rejected version).
2. **Redo it.** Start the extraction workflow for that model with **`reprocess_only`** ticked
   (`extract-pages.yml` for Ollama vision models, `extract-pages-gemini.yml` for Gemini,
   `parse-ocr-text.yml` for the `textparse:*` models). A `REPROCESS_ONLY=1` worker claims *only*
   flagged extractions for its model — no new pages — reads the reviewer's note and appends it to
   the model's system prompt (`scripts/reprocess_support.py`), then saves as usual.
   Without the tick, flagged rows are still picked up, but only after new pages.
3. **It's marked reprocessed.** A database trigger (`mark_extraction_reprocessed`) fires when a
   flagged extraction is saved as a success again: it sets `reprocessed_at`, adds one to
   `reprocess_count` and clears `reprocess_requested_at`. The note stays on the row for display.
4. **Review the redo.** QC review has a **Reprocessed** filter (Prev/Next and "go to N" respect
   it), and the page itself shows a *Reprocessed* banner with the note the model was given and a
   **previous vs current** table (entries matched by position, changed values struck through).
   The *Needs review only* filter lists the redone extraction again, because a verdict only
   counts for the output it was written about.
5. **Loop.** If it's still wrong, press **Needs reprocessing** again with a new note. The previous
   version is then the redo you just rejected, and the cycle repeats.

## The Reprocessing page (`/reprocessing`)

- **Queue** per model: waiting, in progress, reprocessed, awaiting re-review, sent back again.
- **Before / after record counts**: total entries before → after for redone extractions whose
  previous version was kept. A redo should normally capture a few more entries; redos with
  **fewer** entries, or **twice as many or more**, are listed to check.
- **Pages matching known failure patterns**: empty extractions, repeated content failures, titles
  starting "Price", unreadable dates — with links to the views where you can open each page and
  send it back. (Identification only; nothing is flagged automatically.)
- **Still unprocessed, by source folder**, plus a **Native States** section listing files whose
  name or folder contains "native". If none exist the page says so — those volumes (ruled by
  independent local Rajas and Sultans) are then not in the dataset yet and not in any total.
  "Extracted" means the page has a canonical extraction.

## Pages already marked before this existed

The migration (`20261213100000_reprocessing_loop.sql`) back-fills `needs_reprocessing` verdicts
from `qc_reviews`: ones not yet redone go into the queue with their note (and a snapshot of the
entries they still hold); ones already redone are marked reprocessed with no previous version
(the old output was overwritten), and say so on the Reprocessing page.

## Limits and notes

- **Which scripts use the note and `reprocess_only`:** `extract_with_llm.py`, `extract_with_gemini.py`
  and `parse_ocr_text.py`. `extract_with_hf.py` and `extract_with_hf_space.py` would still reclaim a
  flagged row and the database would still mark it reprocessed, but without the note or the
  reprocess-only mode.
- **Scheduled runs are off** (see `SUPABASE_STORAGE.md`), so redoes happen when someone starts the
  workflow with `reprocess_only`.
- **Comparison matches entries by position.** If the redo inserts or drops an entry early on,
  everything after it shows as changed; the entry counts at the top are still right.
- **Space:** the new columns are small and `llm_extraction_previous` only holds flagged pages
  (a few KB each). It matters because the free-tier database is nearly full.
- **Notes reach the model verbatim** (capped at 2,000 characters) inside the system prompt, so
  write them as instructions about this page ("the last two entries are missing", "dates are
  d/m/y, not m/d/y").
