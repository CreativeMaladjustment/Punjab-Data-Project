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

## Scheduled pickup

The workflow **Reprocess flagged pages (scheduled dispatcher)** (`reprocess-flagged-pages.yml`)
runs every day at 07:23 UTC. It looks at the queue and, for each model that has flagged
extractions waiting, starts the matching extraction workflow with `reprocess_only` ticked
(`scripts/dispatch_reprocessing.py`):

| Flagged extraction's model | Workflow it starts |
|---|---|
| a Gemini model | Extract catalogue entries with Gemini |
| a local vision model (`glm-ocr`, ...) | Extract catalogue entries with a local LLM |
| `textparse:*` | Parse structured entries from OCR text |

It starts nothing when the queue is empty, skips a workflow that already has a run queued or in
progress, and reports models no workflow can run (retired models, the OCR-only Gemma models, the
Hugging Face bake-offs). The model-to-workflow mapping is read from the workflows' own `model` /
`text_model` choice lists, so it follows them when models are added.

- **New pages are still not extracted:** the normal extraction schedules stay off
  (`SUPABASE_STORAGE.md`); only flagged pages are redone.
- **Manual runs** of the dispatcher default to a dry run (prints what it would start).
- **Size guard:** set the repository variable `REPROCESS_MAX_DB_MB` to stop dispatching while the
  database is larger than that many MB. The size is printed on every run either way.
- **Approvals:** the dispatcher and the runs it starts use the `b2-upload` environment. If that
  environment requires reviewers, each run waits for approval in the Actions tab.
- To pause it, disable the workflow in the Actions tab, or comment out its `schedule:`.

## Flagging pages in bulk: page counts (#167)

The workflow **Flag page-count pages for reprocessing** (`flag-page-count-pages.yml`, manual)
sends pages back whose entries have a page count (`10p.`, `#.p.`) in `title`, `publisher`,
`author`, `printer`, `pubcity` or `pcity` (the **page counts** tab on Bulk errors shows the same
matches). For each page it does what a reviewer's *Needs reprocessing* verdict does: keeps the old
version for the comparison, records the verdict in `qc_reviews`, and flags the page's winning
extraction with a note that names the entry and column ("entry 2 publisher "#.p.""). The daily
dispatcher then redoes it with that note in the prompt.

- Dry run by default; a real run needs `dry_run` unticked and `FLAG` typed.
- `kinds`: `whole` (the whole value is a page count -- the real value was lost; default) or
  `whole_and_suffix` (also text that merely ends in one, where stripping the suffix is usually enough).
- `max_pages` (default 25, 0 = no limit): each redo costs a model call and database space; run it in
  batches and read the previous-vs-current comparison on the first few.
- Skips pages whose winner is a human correction or an OCR-only Gemma row, extractions a worker holds
  or that are already waiting, and (unless `include_reprocessed`) ones already redone once.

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
- **New-page extraction schedules are off** (see `SUPABASE_STORAGE.md`); redoes are started by the
  daily dispatcher above, or by hand with `reprocess_only`.
- **Comparison matches entries by position.** If the redo inserts or drops an entry early on,
  everything after it shows as changed; the entry counts at the top are still right.
- **Space:** the new columns are small and `llm_extraction_previous` only holds flagged pages
  (a few KB each). It matters because the free-tier database is nearly full.
- **Notes reach the model verbatim** (capped at 2,000 characters) inside the system prompt, so
  write them as instructions about this page ("the last two entries are missing", "dates are
  d/m/y, not m/d/y").
