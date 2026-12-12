"""Shared helpers for the reprocessing loop (issue #165), used by the extraction scripts.

A reviewer who marks an extraction "needs reprocessing" in the QC page sets
llm_extractions.reprocess_requested_at and reprocess_note (see api/queries.py's
apply_qc_verdict() and supabase/migrations/20261213100000_reprocessing_loop.sql). The
normal claim loops already pick such a row up again (it is reset to a stale failure); this
module adds the two things they lacked:

  * REPROCESS_ONLY -- when REPROCESS_ONLY=1 a worker claims *only* flagged extractions, so a
    manual run can work through the reprocessing queue without also starting on new pages.
  * the reviewer's note -- fetched for the page being redone and appended to the model's
    system prompt, so the model is told what was wrong with the earlier attempt.

Marking the extraction "reprocessed" once the redo succeeds is done by a database trigger,
so nothing here (or in the scripts' save functions) has to.
"""
import logging
import os

logger = logging.getLogger(__name__)

REPROCESS_ONLY = os.environ.get("REPROCESS_ONLY", "").strip().lower() in ("1", "true", "yes")

MAX_NOTE_CHARS = 2000


def fetch_reprocess_note(db_connection, page_id, model_tag):
    """The reviewer's note for the pending reprocess of (page_id, model_tag), or None.
    db_connection is the calling script's own connection context manager. Never raises:
    a failure to read the note must not stop the page from being extracted."""
    try:
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT reprocess_note FROM llm_extractions "
                "WHERE page_id = %s AND model_tag = %s AND reprocess_requested_at IS NOT NULL",
                (page_id, model_tag),
            )
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001 - best effort by design
        logger.warning("could not read reprocess note for page %s (%s): %s", page_id, model_tag, exc)
        return None
    note = (row[0] if row else None) or ""
    note = note.strip()
    return note[:MAX_NOTE_CHARS] or None


def with_reviewer_note(system_prompt, note):
    """system_prompt with the reviewer's feedback appended; unchanged when there is no note."""
    if not note:
        return system_prompt
    return (
        f"{system_prompt}\n\n"
        "REVIEWER FEEDBACK ON THE PREVIOUS ATTEMPT AT THIS PAGE\n"
        "A human reviewer rejected an earlier extraction of this page and left this note:\n"
        f"\"\"\"\n{note}\n\"\"\"\n"
        "Read the page again and correct exactly what the note describes. Keep the output "
        "format above unchanged, and still transcribe only what is printed."
    )
