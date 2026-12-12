"""Start the reprocessing workflows for models that have flagged extractions waiting.

Run by .github/workflows/reprocess-flagged-pages.yml on a schedule. A QC reviewer's "needs
reprocessing" verdict flags an extraction (llm_extractions.reprocess_requested_at); the
extraction workflows redo it when started with reprocess_only (see REPROCESSING.md). This script
is what starts them without a person:

  1. find the model_tags that have flagged extractions no worker is currently holding;
  2. map each tag to the workflow and model input that produces it -- derived from the
     workflows' own `model` / `text_model` choice lists, so it can't drift from them;
  3. `gh workflow run <workflow> -f <input>=<model> -f reprocess_only=true`, unless that
     workflow already has a run queued or in progress.

A model tag that no workflow can run (a retired model, an OCR-only Gemma model, a Hugging Face
bake-off) is reported and skipped. Nothing is dispatched when the queue is empty, so an idle
night costs one short job.

Environment: SUPABASE_DB_URL, GH_TOKEN (for `gh`), DRY_RUN=true to print the plan only, and
optionally REPROCESS_MAX_DB_MB -- skip dispatching while the database is larger than this
many MB (unset or 0 = no limit; the size is always printed).
"""
import json
import os
import pathlib
import re
# Only ever runs the fixed `gh` commands built below, with no shell.
import subprocess  # nosec B404
import sys

import psycopg2
import yaml

WORKFLOW_DIR = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows"

# workflow file -> (name of its model input, prefix of the model_tag its extractions get)
WORKFLOWS = {
    "extract-pages-gemini.yml": ("model", ""),
    "extract-pages.yml": ("model", ""),
    "parse-ocr-text.yml": ("text_model", "textparse:"),
}

# These only OCR; they never produce catalogue entries, so there is nothing to reprocess.
OCR_ONLY_TAGS = {"gemma-4-31b-it", "gemma-4-26b-a4b-it"}

# claim timeout the extraction workers use: a 'claimed' row older than this is abandoned
CLAIM_TIMEOUT_HOURS = 3

QUEUE_SQL = """
    SELECT le.model_tag, count(*) AS waiting
    FROM llm_extractions le
    JOIN pages p ON p.id = le.page_id
    WHERE le.reprocess_requested_at IS NOT NULL
      AND le.model_tag <> 'human:review'
      AND p.excluded_at IS NULL
      AND (le.status <> 'claimed' OR le.claimed_at < now() - %s * interval '1 hour')
    GROUP BY le.model_tag
    ORDER BY waiting DESC, le.model_tag
"""

ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "requested", "pending"}


def slug(model):
    """The model_tag a worker gives its rows -- same rule the extraction scripts use."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", model)


def load_model_options():
    """{model_tag: (workflow_file, input_name, model_value)} from the workflows' choice lists."""
    mapping = {}
    for filename, (input_name, tag_prefix) in WORKFLOWS.items():
        doc = yaml.safe_load((WORKFLOW_DIR / filename).read_text())
        triggers = doc.get(True) or doc.get("on")  # PyYAML reads the key `on` as True
        options = triggers["workflow_dispatch"]["inputs"][input_name].get("options", [])
        for option in options:
            if option == "(none)":
                continue
            tag = tag_prefix + slug(option)
            if tag in OCR_ONLY_TAGS:
                continue
            mapping.setdefault(tag, (filename, input_name, option))
    return mapping


def run(cmd):
    # cmd is always a list starting with the literal "gh"; its variable parts (workflow file name,
    # model option) come from the repository's own workflow files, never from user input, and no
    # shell is involved.
    return subprocess.run(cmd, capture_output=True, text=True)  # nosec B603


def workflow_is_busy(filename):
    result = run(["gh", "run", "list", "--workflow", filename, "--limit", "20",
                  "--json", "status,databaseId"])
    if result.returncode != 0:
        print(f"WARNING: could not list runs of {filename}: {result.stderr.strip()}")
        return True  # unknown: don't start a second run on top of a possible first
    return any(r["status"] in ACTIVE_STATUSES for r in json.loads(result.stdout or "[]"))


def main():
    dry_run = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    max_db_mb = int(os.environ.get("REPROCESS_MAX_DB_MB") or 0)

    with psycopg2.connect(os.environ["SUPABASE_DB_URL"]) as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_database_size(current_database()) / 1024 / 1024")
        (db_mb,) = cur.fetchone()
        cur.execute(QUEUE_SQL, (CLAIM_TIMEOUT_HOURS,))
        queue = cur.fetchall()

    print(f"Database size: {db_mb} MB" + (f" (limit for dispatching: {max_db_mb} MB)" if max_db_mb else ""))
    lines = ["| model | waiting | action |", "|---|---:|---|"]
    if not queue:
        print("Nothing is waiting for reprocessing.")
        lines.append("| (none) | 0 | nothing to do |")
    elif max_db_mb and db_mb > max_db_mb:
        print(f"Database is over the {max_db_mb} MB dispatch limit; not starting any reprocessing.")
        lines.append(f"| (all) | {sum(n for _, n in queue)} | skipped: database {db_mb} MB > {max_db_mb} MB |")
        queue = []

    mapping = load_model_options()
    fallback_model = os.environ.get("REPROCESS_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip()
    fallback_target = mapping.get(fallback_model)
    failures = 0
    busy_cache = {}
    for model_tag, waiting in queue:
        target = mapping.get(model_tag)
        via_fallback = False
        if target is None and fallback_target is not None:
            target = fallback_target
            via_fallback = True
        if target is None:
            print(f"SKIP {model_tag}: no reprocessing workflow runs this model ({waiting} waiting).")
            lines.append(f"| {model_tag} | {waiting} | skipped: no workflow runs this model |")
            continue
        filename, input_name, option = target
        if filename not in busy_cache:
            busy_cache[filename] = workflow_is_busy(filename)
        if busy_cache[filename]:
            print(f"SKIP {model_tag}: {filename} already has a run queued or in progress.")
            lines.append(f"| {model_tag} | {waiting} | skipped: {filename} already running |")
            continue
        cmd = ["gh", "workflow", "run", filename, "--ref", "main",
               "-f", f"{input_name}={option}", "-f", "reprocess_only=true"]
        if dry_run:
            print(f"DRY RUN would start: {' '.join(cmd)}  ({waiting} waiting)")
            lines.append(f"| {model_tag} | {waiting} | dry run: would start {filename} ({option}) |")
            continue
        result = run(cmd)
        if result.returncode == 0:
            busy_cache[filename] = True  # one run per workflow per pass
            print(f"STARTED {filename} model={option} ({waiting} waiting)")
            lines.append(f"| {model_tag} | {waiting} | started {filename} ({option}) |")
        else:
            failures += 1
            print(f"ERROR starting {filename} for {model_tag}: {result.stderr.strip()}")
            lines.append(f"| {model_tag} | {waiting} | ERROR: {result.stderr.strip()[:120]} |")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("## Reprocessing dispatcher\n\n" + "\n".join(lines) + "\n")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
