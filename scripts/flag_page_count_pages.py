"""Send pages whose entries have a page count in the wrong column back for reprocessing (#167).

A page count ("10p.", "#.p.") in title, publisher, author, printer or a city column means the
extraction misread the table: the entry's real value is gone and only a redo can recover it. For
each such page this script does what a QC reviewer's "Needs reprocessing" verdict does, using the
same steps as api/queries.py's apply_qc_verdict():

  1. keeps the extraction being rejected in llm_extraction_previous (for the QC comparison),
  2. records a needs_reprocessing verdict in qc_reviews with the note,
  3. flags the page's canonical (winning) extraction: reprocess_requested_at + reprocess_note,
     and resets it to a stale failure so a worker can claim it.

The note tells the model exactly which entry and column held the page count. The daily dispatcher
(reprocess-flagged-pages.yml) then starts the matching workflow; the redo gets the note in its prompt.

Never touches: a page whose winner is a human correction, an extraction a worker currently has
claimed, one already waiting for reprocessing, or (by default) one that was already reprocessed once.

Environment: SUPABASE_DB_URL; DRY_RUN=true to only list what would be flagged; KINDS = "whole"
(the whole value is a page count -- default) or "whole_and_suffix" (also text ending in one);
MAX_PAGES (default 25, 0 = no limit); INCLUDE_REPROCESSED=true to also flag pages already redone.
"""
import os
import pathlib
import sys

import psycopg2
from psycopg2 import sql

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "api"))
from queries import (  # noqa: E402
    CLAIM_TIMEOUT_SECONDS,
    GEMMA_OCR_ONLY_TAGS,
    HUMAN_MODEL_TAG,
    PAGE_COUNT_COLUMNS,
    PAGE_COUNT_KINDS,
)

MAX_EXAMPLES_IN_NOTE = 6

TARGETS_SQL = """
    SELECT pec.page_id, pec.extraction_id, le.model_tag, hit.entry_index, hit.col, hit.val
    FROM page_extractions_canonical pec
    JOIN llm_extractions le ON le.id = pec.extraction_id
    JOIN pages p ON p.id = pec.page_id
    JOIN catalogue_entries_canonical cec ON cec.page_id = pec.page_id
    CROSS JOIN LATERAL (VALUES {values}) AS hit(col, val, entry_index)
    WHERE ({match})
      AND p.excluded_at IS NULL
      AND le.model_tag <> %(human_tag)s
      AND le.model_tag <> ALL(%(ocr_only)s)
      AND le.status = 'success'
      AND le.reprocess_requested_at IS NULL
      AND (%(include_reprocessed)s OR le.reprocess_count = 0)
    ORDER BY pec.page_id, hit.entry_index, hit.col
"""


def build_targets_query(kinds):
    """(composed statement, params) selecting every (page, entry, column, value) that holds a page
    count. Column names come from the constant PAGE_COUNT_COLUMNS list and are quoted as
    identifiers; the patterns are bound parameters."""
    # one (column, value, entry_index) row per checked column of each canonical entry
    values = sql.SQL(", ").join(
        sql.SQL("({name}, cec.{col}, cec.entry_index)").format(name=sql.Literal(c), col=sql.Identifier(c))
        for c in PAGE_COUNT_COLUMNS
    )
    wanted = ["whole"] + (["suffix"] if kinds == "whole_and_suffix" else [])
    clauses, params = [], {}
    for kind in wanted:
        _label, regex, excluded = PAGE_COUNT_KINDS[kind]
        params[f"re_{kind}"] = regex
        clause = f"hit.val ~* %(re_{kind})s"
        if excluded is not None:
            params[f"re_{kind}_not"] = excluded
            clause += f" AND hit.val !~* %(re_{kind}_not)s"
        clauses.append(f"({clause})")
    query = sql.SQL(TARGETS_SQL).format(values=values, match=sql.SQL(" OR ".join(clauses)))
    return query, params


def make_note(hits):
    """What the model is told: which entries had a page count where a real value belongs."""
    parts = [f'entry {number} {column} "{value.strip()}"' for number, column, value in hits[:MAX_EXAMPLES_IN_NOTE]]
    more = len(hits) - MAX_EXAMPLES_IN_NOTE
    listing = "; ".join(parts) + (f"; and {more} more" if more > 0 else "")
    return (
        "A page count (like 10p. or #.p.) was extracted into a column where a real value belongs: "
        f"{listing}. Page counts go in the pagination field only -- never in title, publisher, author, "
        "printer or a city. Read the printed title, publisher, author, printer and place for those "
        "entries from the page."
    )


def flag_page(cur, extraction_id, note):
    """The same steps as apply_qc_verdict() for a needs_reprocessing verdict. Returns False if the
    extraction can't be flagged right now (claimed by a worker, or it changed since selection)."""
    cur.execute(
        "SELECT status, reprocess_requested_at FROM llm_extractions WHERE id = %s FOR UPDATE",
        (extraction_id,),
    )
    row = cur.fetchone()
    if row is None or row[0] != "success" or row[1] is not None:
        return False
    cur.execute(
        """
        INSERT INTO llm_extraction_previous (extraction_id, raw_text, entry_count, entries)
        SELECT le.id, le.raw_text, count(ce.id),
               COALESCE(jsonb_agg(to_jsonb(ce) - 'id' - 'extraction_id' - 'created_at'
                                  ORDER BY ce.entry_index) FILTER (WHERE ce.id IS NOT NULL), '[]'::jsonb)
        FROM llm_extractions le
        LEFT JOIN catalogue_entries ce ON ce.extraction_id = le.id
        WHERE le.id = %s
        GROUP BY le.id, le.raw_text
        ON CONFLICT (extraction_id) DO UPDATE SET
            snapshot_at = now(), raw_text = EXCLUDED.raw_text,
            entry_count = EXCLUDED.entry_count, entries = EXCLUDED.entries
        """,
        (extraction_id,),
    )
    cur.execute(
        "INSERT INTO qc_reviews (extraction_id, verdict, note) VALUES (%s, 'needs_reprocessing', %s)",
        (extraction_id, note),
    )
    cur.execute(
        """
        UPDATE llm_extractions
        SET status = 'failed', content_failure = false,
            claimed_at = now() - (%s + 1) * interval '1 second',
            reprocess_requested_at = now(), reprocess_note = %s
        WHERE id = %s
        """,
        (CLAIM_TIMEOUT_SECONDS, note, extraction_id),
    )
    return True


def main():
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    kinds = os.environ.get("KINDS", "whole").strip()
    if kinds not in ("whole", "whole_and_suffix"):
        sys.exit(f"KINDS must be 'whole' or 'whole_and_suffix', got {kinds!r}")
    max_pages = int(os.environ.get("MAX_PAGES") or 0)
    include_reprocessed = os.environ.get("INCLUDE_REPROCESSED", "").strip().lower() in ("1", "true", "yes")

    query, params = build_targets_query(kinds)
    params.update(human_tag=HUMAN_MODEL_TAG, ocr_only=list(GEMMA_OCR_ONLY_TAGS),
                  include_reprocessed=include_reprocessed)

    conn = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
    try:
        with conn.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
        pages = {}
        for page_id, extraction_id, model_tag, entry_index, column, value in rows:
            page = pages.setdefault(page_id, {"extraction_id": extraction_id, "model_tag": model_tag, "hits": []})
            page["hits"].append((entry_index + 1, column, value))
        print(f"{len(pages)} page(s) have a page count in the wrong column (kinds={kinds}).")
        selected = list(pages.items())
        if max_pages and len(selected) > max_pages:
            selected = selected[:max_pages]
            print(f"Limiting to the first {max_pages} (MAX_PAGES={max_pages}).")

        lines = ["| page | model | entries hit | action |", "|---:|---|---:|---|"]
        flagged = 0
        for page_id, info in selected:
            note = make_note(info["hits"])
            if dry_run:
                print(f"DRY RUN page {page_id} ({info['model_tag']}): {note}")
                lines.append(f"| {page_id} | {info['model_tag']} | {len(info['hits'])} | dry run |")
                continue
            with conn.cursor() as cur:
                ok = flag_page(cur, info["extraction_id"], note)
            if ok:
                conn.commit()
                flagged += 1
                print(f"FLAGGED page {page_id} ({info['model_tag']}): {len(info['hits'])} entr(ies)")
                lines.append(f"| {page_id} | {info['model_tag']} | {len(info['hits'])} | flagged |")
            else:
                conn.rollback()
                print(f"SKIPPED page {page_id}: claimed by a worker or already flagged")
                lines.append(f"| {page_id} | {info['model_tag']} | {len(info['hits'])} | skipped (busy or already flagged) |")
        print(f"Flagged {flagged} page(s) for reprocessing." if not dry_run else "Dry run: nothing changed.")
    finally:
        conn.close()

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("## Page-count pages flagged for reprocessing\n\n"
                     f"{len(pages)} page(s) match; {'dry run' if dry_run else f'{flagged} flagged'}.\n\n"
                     + "\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
