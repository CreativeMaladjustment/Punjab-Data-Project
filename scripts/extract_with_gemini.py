"""Extract catalogue entries from rendered page images using Google's hosted
Gemini API, as an additional model alongside the local-Ollama vision models
extract_with_llm.py runs. Reads the page images process_pcloud.py already
uploaded to B2 (looked up via Postgres) and writes the result -- one row per
extracted catalogue entry, following pipeline/schema.md's field shape --
into Postgres (Supabase). See supabase/migrations/20260909140000_init_
processing_schema.sql.

Why a separate script rather than a code path inside extract_with_llm.py:
that script's whole shape (wait_for_ollama, an Ollama /api/generate call, an
18-worker matrix) is local-CPU-inference-specific; Gemini is a hosted API
with its own auth, request shape, and -- the reason this script exists at
all -- its own per-minute and per-day free-tier rate limits that have no
Ollama equivalent to design around. Keeping them separate means neither
script's control flow has to carry conditionals for the other's concerns.

Namespaced under model_tag = slugified GEMINI_MODEL (e.g. "gemini-3.1-
flash-lite") -- an ordinary peer in the same llm_extractions/model_tag bake-off
as glm-ocr, minicpm-v4.6, etc., not a reserved namespace like
HUMAN_MODEL_TAG or scripts/parse_ocr_text.py's "textparse:" prefix, since
this genuinely is another model's own attempt at the same structured
extraction task.

Rate limits are the entire reason this script's shape differs from
extract_with_llm.py beyond swapping Ollama for Gemini:

  - GEMINI_MODEL_PACING below sets a floor pace (a minimum spacing between
    requests) per model, chosen from Google's published free-tier requests-
    per-minute ceiling for that model tier -- confirm the current numbers at
    https://ai.google.dev/gemini-api/docs/rate-limits before relying on
    them, Google revises these over time and this script deliberately
    doesn't try to auto-detect them. This is a *floor*, not the actual
    protection -- _gemini_post() below still handles a real 429 or 5xx
    with backoff (honoring Retry-After when Google sends one) regardless
    of pacing, since the pacing number can drift stale in either direction.
  - Single worker, not a matrix (see .github/workflows/extract-pages-
    gemini.yml) -- unlike Ollama's per-runner CPU inference, N parallel
    Gemini callers would each independently pace against the SAME shared
    per-project rate limit, so more workers here doesn't mean more
    throughput, just N times the 429s.
  - A full-page OCR pass runs too (see gemini_ocr_full_page(), mirroring
    extract_with_llm.py's ocr_full_page()) -- a second full API call per
    page, which roughly halves how many pages a day's free-tier quota
    reaches. Accepted deliberately: page_ocr_text is worth having rather
    than re-spending a whole image call through scripts/parse_ocr_text.py
    later just to get the same transcription from text already sitting in
    Postgres. Both calls share the same pace()/retry handling below, so
    the accounting for "how much quota does one page cost" already
    reflects two calls, not one.

    Exception: GEMMA_OCR_ONLY_TAGS below (gemma-4-31b-it, gemma-4-26b-a4b-
    it) skip the second call entirely -- live runs showed gemini_generate()
    (the JSON-mode structured-extraction call) succeeding on 0 of several
    hundred real attempts across both tags, while the plain-text OCR call
    succeeded on roughly half. Gemma served this way evidently doesn't
    reliably honor generationConfig.responseMimeType: "application/json" --
    it responds with prose reasoning about the page instead. So these two
    tags are OCR-only: one call per page, and their actual catalogue-entry
    contribution comes later, via scripts/parse_ocr_text.py's textparse:*
    pipeline reading their page_ocr_text rows with a text-only (non-vision)
    model that's already proven to honor JSON mode reliably.

Default candidate selection, rescue mode (SOURCE_MODEL), and
ALLOW_ALREADY_EXTRACTED all work exactly like extract_with_llm.py's own --
see that module's docstring for the full reasoning; duplicated here rather
than imported for the same reason parse_ocr_text.py duplicates them: that
module does real work at import time (connecting to B2, requiring
OLLAMA_MODEL) this script has no reason to need.
"""
import base64
import contextlib
import json
import logging
import os
import pathlib
import re
import socket
import sys
import time

import boto3
import psycopg2
import requests
from botocore.config import Config
from psycopg2.extras import Json
from reprocess_support import REPROCESS_ONLY, fetch_reprocess_note, with_reviewer_note

# Configure logging for GitHub Actions visibility
# Only set our logger to INFO, not root (to avoid verbose dependency logs)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(name)s: %(message)s'))
logger.addHandler(handler)
# Prevent duplicate logs by not propagating to root
logger.propagate = False

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
MODEL_TAG = re.sub(r"[^A-Za-z0-9._-]", "-", GEMINI_MODEL)

# See the module docstring's "rate limits" section. A model not listed here
# (e.g. a new release) falls back to the conservative pace below rather than
# assuming a generous one.
#
# gemini-2.5-flash/-pro and gemini-1.5-flash/-pro have been retired by
# Google (confirmed via a live 404 from the API itself: "This model ... is
# no longer available to new users"). gemini-3.6-flash was tried next but
# turned out to have a much tighter free-tier daily quota than assumed --
# a 5-hour run only cleared ~24 pages, almost entirely stuck retrying 429s
# (see git history for that run's logs). gemini-3.1-flash-lite is the
# current default instead: every source describing its free tier reports a
# materially higher RPM/RPD ceiling than flash. Numbers still vary
# noticeably by source, so this pace is a conservative starting floor, not
# a guarantee -- real protection is the 429/5xx-retry-with-backoff in
# _gemini_post(), not this number.
GEMINI_MODEL_PACING = {
    "gemini-3.1-flash-lite": 4.0,
    "gemini-3.6-flash": 4.0,
    "gemini-3.5-flash-lite": 4.0,
    # gemma-4-31b-it/gemma-4-26b-a4b-it: served through this same
    # generateContent endpoint (Google hosts Gemma directly on the Gemini
    # API, not via HF Inference Providers -- see the distinct
    # google-gemma-4-*-it tags for that other path), confirmed via the
    # account's own AI Studio rate-limits page under "Other models": RPM
    # 30, RPD 14,400 -- by far the most generous RPD of anything in this
    # table. 2.0s = 60/30 matches this file's usual floor-from-RPM
    # derivation. TPM there is only 16K though (vs. 250K for the Gemini
    # text-out models above), tighter than RPM in absolute terms -- a
    # single page's system prompt + image + generation output could
    # plausibly bump into that TPM ceiling before RPM does, so treat this
    # pace as even less of a guarantee than usual; the retry-with-backoff
    # in _gemini_post() is still what actually protects a run, not this
    # floor.
    "gemma-4-31b-it": 2.0,
    "gemma-4-26b-a4b-it": 2.0,
}
PACE_SECONDS = float(os.environ.get("GEMINI_PACE_SECONDS", GEMINI_MODEL_PACING.get(GEMINI_MODEL, 20.0)))

# See extract_with_llm.py's own SOURCE_MODEL/rescue-mode comment -- same
# mechanic, provider-agnostic: model_tag alone decides what's rescuable, so
# this can rescue an Ollama model's (or another Gemini model's) capped
# content failures exactly the same way.
SOURCE_MODEL = os.environ.get("SOURCE_MODEL", "").strip()
if SOURCE_MODEL == "(none)":
    SOURCE_MODEL = ""
SOURCE_MODEL_TAG = re.sub(r"[^A-Za-z0-9._-]", "-", SOURCE_MODEL) if SOURCE_MODEL else None
if SOURCE_MODEL_TAG is not None and SOURCE_MODEL_TAG == MODEL_TAG:
    raise ValueError(
        f"SOURCE_MODEL ({SOURCE_MODEL!r}) slugifies to the same tag as GEMINI_MODEL "
        f"({GEMINI_MODEL!r}) -- a model can't rescue its own capped content failures "
        "under its own tag; set GEMINI_MODEL to a different model"
    )

# See extract_with_llm.py's own ALLOW_ALREADY_EXTRACTED comment -- same
# default-skip-elsewhere-successful behavior, same opt-out for a deliberate
# comparison run.
ALLOW_ALREADY_EXTRACTED = os.environ.get("ALLOW_ALREADY_EXTRACTED", "").strip().lower() in ("true", "1", "yes")

# gemini-3.1-flash-lite and gemini-3.5-flash-lite process 100% of unapproved pages
# (anything without an 'approved' verdict), ignoring whether other models have
# already successfully extracted them. All other models use the default behavior:
# skip pages that already have a successful extraction from any source.
USE_APPROVAL_CHECK = MODEL_TAG in ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")

SUPABASE_DB_URL = os.environ["SUPABASE_DB_URL"]


def load_b2_accounts():
    """Identical to extract_with_llm.py's load_b2_accounts() -- see there
    for the full reasoning; duplicated for the same not-importing-that-
    module rationale the rest of this file's docstring gives."""
    def _account(suffix):
        endpoint = os.environ.get(f"B2_ENDPOINT{suffix}", "")
        key_id = os.environ.get(f"B2_KEY_ID{suffix}", "")
        app_key = os.environ.get(f"B2_APPLICATION_KEY{suffix}", "")
        bucket = os.environ.get(f"B2_BUCKET_NAME{suffix}", "")
        if not (endpoint and key_id and app_key and bucket):
            return None
        if not endpoint.startswith(("http://", "https://")):
            endpoint = f"https://{endpoint}"
        return {"endpoint": endpoint, "key_id": key_id, "app_key": app_key, "bucket": bucket}

    accounts = {}
    primary = _account("")
    if primary is None:
        raise RuntimeError(
            "B2 account 1 is not fully configured (need B2_ENDPOINT, B2_KEY_ID, "
            "B2_APPLICATION_KEY, B2_BUCKET_NAME)"
        )
    accounts["1"] = primary
    secondary = _account("_2")
    if secondary is not None:
        accounts["2"] = secondary
    return accounts


B2_ACCOUNTS = load_b2_accounts()

MAX_RUNTIME_SECONDS = 18000  # 5 hours; same runner guard as extract_with_llm.py
RUNTIME_GUARD_EXIT_CODE = 42
# Distinct from RUNTIME_GUARD_EXIT_CODE: both mean "stopped early on
# purpose, not a bug, nothing to fix" to the calling workflow (see
# .github/workflows/extract-pages-gemini.yml), but they're different
# situations worth telling apart in the job summary -- one hit a runner
# wall-clock cap, the other hit Gemini's own free-tier daily quota.
GEMINI_RATE_LIMIT_EXIT_CODE = 43
MAX_PAGES_PER_WORKER = int(os.environ.get("MAX_PAGES_PER_WORKER", "0"))
START_TIME = time.time()

GEMINI_CONNECT_TIMEOUT_SECONDS = 10
# Raised 120 -> 240 -> 600 (10 minutes) after live gemma-4-31b-it/gemma-4-
# 26b-a4b-it runs kept timing out even at 240: the full-page OCR call was
# still hitting the ceiling on a large share of pages, and completed calls
# (OCR and generateContent alike) were observed up to ~160s with no upper
# bound established -- Google's own docs don't publish a per-request
# latency ceiling for these two tags, so there's no real "max" to target
# short of requests' own lack of a hard cap. 600s is a practical ceiling,
# not a technical ones: this script makes up to 2 calls per page (OCR +
# generateContent), each individually retried up to GEMINI_MAX_RETRIES
# times, so a worst-case page (every call and every retry timing out) can
# now eat a large chunk of a single worker's runtime -- accepted
# deliberately, since a page that keeps timing out just gets picked back
# up next run either way (see claim_next_page()), and the alternative
# (timing out a call that was seconds from succeeding) was the actual
# problem being fixed. Still nowhere near the CPU-inference timeouts
# extract_with_llm.py needs for local Ollama -- this is a hosted API, just
# one that's evidently much slower per request for these two Gemma tags
# than the Gemini flash-lite models this constant was originally tuned for.
GEMINI_READ_TIMEOUT_SECONDS = 600

SCHEMA_PATH = pathlib.Path(__file__).resolve().parent.parent / "pipeline" / "schema.md"

GEMINI_SYSTEM_PROMPT = """You transcribe entries from a scanned page of a British \
colonial-era "Catalogue of Books registered" print register. Output ONLY a \
JSON array of entry objects following the schema below. Transcribe verbatim; \
never correct or invent. Flag every uncertain reading in `flags`. If the page \
has no catalog entries (cover, blank, title page, index), output [].

Read the printed page number directly off the page image if one is visible \
(printed in a margin, header, or footer) and put it in `printed_page` as an \
integer. If none is visible, use 0 and add a `flags` entry noting the printed \
page number wasn't visible. Leave `quarter` as "" — it isn't known for this \
source. Output the JSON array only, no commentary.

SCHEMA:
""" + SCHEMA_PATH.read_text(encoding="utf-8")

# Mirrors extract_with_llm.py's FULL_PAGE_OCR_PROMPT exactly -- see there
# for the full reasoning (a separate, unconstrained transcription of
# everything on the page, not just the catalogue entries the schema-
# constrained prompt above asks for).
GEMINI_OCR_PROMPT = """Transcribe every word of text visible on this page \
image, exactly as printed, verbatim, preserving line breaks and reading \
order top to bottom. Include running headers, page numbers, and any text \
outside the catalogue entries -- not just the entries themselves. Output \
plain text only: no JSON, no commentary, no markdown formatting."""


def elapsed():
    return time.time() - START_TIME


_B2_REGION_RE = re.compile(r"^s3\.([a-z0-9-]+)\.backblazeb2\.com$")


def _b2_region(endpoint):
    host = endpoint.split("://", 1)[-1]
    match = _B2_REGION_RE.match(host)
    return match.group(1) if match else "us-east-1"


def b2_client(account):
    return boto3.client(
        "s3",
        endpoint_url=account["endpoint"],
        aws_access_key_id=account["key_id"],
        aws_secret_access_key=account["app_key"],
        region_name=_b2_region(account["endpoint"]),
        config=Config(signature_version="s3v4"),
    )


def b2_get_bytes(client, bucket, key):
    return client.get_object(Bucket=bucket, Key=key)["Body"].read()


DB_CONNECT_MAX_ATTEMPTS = 5


def db_connect():
    for attempt in range(1, DB_CONNECT_MAX_ATTEMPTS + 1):
        try:
            return psycopg2.connect(SUPABASE_DB_URL)
        except psycopg2.OperationalError as exc:
            if attempt == DB_CONNECT_MAX_ATTEMPTS:
                raise
            print(
                f"DB connect attempt {attempt}/{DB_CONNECT_MAX_ATTEMPTS} failed ({exc}); retrying",
                file=sys.stderr,
            )
            time.sleep(2**attempt)


@contextlib.contextmanager
def db_connection():
    conn = db_connect()
    try:
        yield conn
    finally:
        conn.close()


SUSPICIOUS_OCR_PATTERNS = [
    '%transcribe the text%',
    '%provided image%',
    '%user wants me%',
    '%image analysis%',
    '%transcription plan%',
    '%correction/review%',
]


def has_suspicious_ocr_content(text):
    if not text or len(text) < 1000:
        return False
    text_lower = text.lower()
    suspicious_keywords = [
        'transcribe the text',
        'provided image',
        'user wants me',
        'image analysis',
        'transcription plan',
        'correction/review',
    ]
    return any(kw in text_lower for kw in suspicious_keywords)


def db_save_page_ocr_text(page_id, model, model_tag, raw_text, image_bytes=None):
    text_size = len(raw_text.encode('utf-8')) if raw_text else 0
    logger.info(f"[db_save_page_ocr_text] page_id={page_id}, model_tag={model_tag}, text_size={text_size} bytes")

    # Check if output contains suspicious meta-content (transcription instructions, etc.)
    # This typically affects gemma models where API response contains reasoning text mixed with OCR
    if has_suspicious_ocr_content(raw_text) and image_bytes is not None:
        logger.warning(f"[db_save_page_ocr_text] Suspicious content detected in {model_tag} OCR for page {page_id}, "
                      f"retrying immediately...")
        try:
            # Retry OCR once to compare against suspicious output
            raw_text_retry = gemini_ocr_full_page(image_bytes, context=f"page_id={page_id}")
            retry_size = len(raw_text_retry.encode('utf-8')) if raw_text_retry else 0

            # If retry also has suspicious content, keep original
            if has_suspicious_ocr_content(raw_text_retry):
                logger.warning(f"[db_save_page_ocr_text] Retry also suspicious (size={retry_size}), keeping original")
            # If retry is cleaner (no suspicious content), use it instead
            elif not has_suspicious_ocr_content(raw_text_retry):
                logger.info(f"[db_save_page_ocr_text] Retry clean (size={retry_size}), replacing original")
                raw_text = raw_text_retry
                text_size = retry_size
            # If suspicious in different way, keep original (smaller/shorter is preferable when both bad)
            elif retry_size > text_size:
                logger.warning(f"[db_save_page_ocr_text] Retry larger and also suspicious, keeping original")
            else:
                logger.info(f"[db_save_page_ocr_text] Retry smaller, using it")
                raw_text = raw_text_retry
                text_size = retry_size
        except Exception as e:
            logger.warning(f"[db_save_page_ocr_text] Retry failed ({type(e).__name__}), keeping original: {e}")

    try:
        start_time = time.time()
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO page_ocr_text (page_id, model, model_tag, status, raw_text) "
                "VALUES (%s, %s, %s, 'success', %s) "
                "ON CONFLICT (page_id, model_tag) DO UPDATE SET "
                "status = 'success', raw_text = EXCLUDED.raw_text, error_message = NULL",
                (page_id, model, model_tag, raw_text),
            )
            conn.commit()
        elapsed = time.time() - start_time
        logger.info(f"[db_save_page_ocr_text] SUCCESS: page_id={page_id}, text_size={text_size}, elapsed={elapsed:.3f}s")
    except Exception as e:
        logger.error(f"[db_save_page_ocr_text] FAILED: page_id={page_id}, error={type(e).__name__}: {e}", exc_info=True)
        raise


def db_save_page_ocr_failure(page_id, model, model_tag, error_message):
    logger.info(f"[db_save_page_ocr_failure] page_id={page_id}, model_tag={model_tag}, error_msg_len={len(error_message) if error_message else 0}")
    try:
        start_time = time.time()
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO page_ocr_text (page_id, model, model_tag, status, error_message) "
                "VALUES (%s, %s, %s, 'failed', %s) "
                "ON CONFLICT (page_id, model_tag) DO UPDATE SET "
                "status = 'failed', error_message = EXCLUDED.error_message",
                (page_id, model, model_tag, error_message),
            )
            conn.commit()
        elapsed = time.time() - start_time
        logger.info(f"[db_save_page_ocr_failure] SUCCESS: page_id={page_id}, elapsed={elapsed:.3f}s")
    except Exception as e:
        logger.error(f"[db_save_page_ocr_failure] FAILED: page_id={page_id}, error={type(e).__name__}: {e}", exc_info=True)
        raise


# Mirrors extract_with_llm.py's CLAIM_TIMEOUT_SECONDS/MAX_ATTEMPTS_PER_PAGE
# exactly -- must stay numerically identical: the dashboard interprets
# every model_tag's claimed/failed rows against these same two numbers,
# this one included.
CLAIM_TIMEOUT_SECONDS = 3 * 60 * 60
CLAIM_MAX_ATTEMPTS = 5
MAX_ATTEMPTS_PER_PAGE = 2

MAX_B2_FAILURES_PER_WORKER = int(os.environ.get("MAX_B2_FAILURES_PER_WORKER", "10"))

# Deliberately much lower than MAX_B2_FAILURES_PER_WORKER above: a single
# page whose Gemini call outlasts GEMINI_MAX_RETRIES worth of backoff (up
# to ~12.5 minutes already spent per call, twice over if both the OCR and
# extraction calls hit it) on a 429 *or* a retryable 5xx is strong
# evidence the free tier's *daily* request quota is exhausted for the
# rest of the day, not a one-off blip -- retrying more pages against it
# just repeats the same wait for nothing while still paying a fresh B2
# download each time. See _gemini_post()'s .gemini_rate_limited comment
# for why 5xx counts here too, not just 429.
MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER = int(os.environ.get("MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER", "1"))

# Both queries below are fully static string literals -- no str.format(),
# f-string, or concatenation of any kind, after an earlier version of each
# (first .format()-based, then plain-concatenation-based) both tripped a
# code-scanning Bandit rule (B608) that pattern-matches *any* dynamic
# string construction flowing into SQL-keyword-shaped text, concatenation
# included, regardless of whether what's spliced in is actually request/
# user-controlled. Rather than keep chasing that pattern, the "is rescue
# mode on" and "should an already-extracted-elsewhere page be skipped"
# conditionals that used to select between two pre-built text fragments in
# Python are now baked directly into the SQL as ordinary bind parameters
# (%(source_model_tag)s, %(allow_already_extracted)s) with a leading
# short-circuit check -- `%(source_model_tag)s IS NULL OR EXISTS (...)`
# reproduces "only require the EXISTS when rescue mode is actually on"
# exactly, since SOURCE_MODEL_TAG is None (-> SQL NULL) whenever rescue
# mode is off; `%(allow_already_extracted)s OR NOT EXISTS (...)`
# reproduces the skip-filter toggle the same way. Both params are always
# passed by claim_next_page() below, so this isn't optional plumbing.
#
# The `le.id IS NULL AND (...)` grouping still scopes the skip-check to
# only the never-attempted branch, not a page this model_tag has already
# claimed or failed on -- see extract_with_llm.py's own
# _SKIP_ALREADY_EXTRACTED_FILTER comment for why (the stale-claim-
# stranding bug a Copilot review caught there applies here identically).
CLAIM_NEXT_PAGE_SQL = """
    WITH candidate AS (
        SELECT p.id
        FROM pages p
        LEFT JOIN llm_extractions le
            ON le.page_id = p.id AND le.model_tag = %(model_tag)s
        WHERE p.image_uploaded_at IS NOT NULL
          AND p.excluded_at IS NULL
          AND (
            (le.id IS NULL
             AND (
               %(allow_already_extracted)s
               OR (
                 %(use_approval_check)s
                 AND NOT EXISTS (
                   SELECT 1 FROM qc_reviews qr
                   WHERE qr.extraction_id IN (SELECT id FROM llm_extractions WHERE page_id = p.id)
                     AND qr.verdict = 'approved'
                 )
               )
               OR (
                 NOT %(use_approval_check)s
                 AND NOT EXISTS (
                   SELECT 1 FROM llm_extractions any_le
                   WHERE any_le.page_id = p.id AND any_le.status = 'success'
                     AND any_le.model_tag NOT IN (SELECT UNNEST(%(gemma_ocr_only_tags)s))
                 )
               )
             ))
            OR (le.status = 'claimed'
                AND le.claimed_at < now() - %(claim_timeout)s * interval '1 second')
            OR (le.status = 'failed'
                AND le.claimed_at < now() - %(claim_timeout)s * interval '1 second'
                AND (NOT le.content_failure OR le.attempt_count < %(max_attempts)s))
            OR (%(reprocess_only)s AND le.id IS NOT NULL
                AND (le.status <> 'claimed' OR le.claimed_at < now() - %(claim_timeout)s * interval '1 second'))
          )
          AND (NOT %(reprocess_only)s OR EXISTS (
            SELECT 1 FROM llm_extractions req
            WHERE req.page_id = p.id
              AND req.reprocess_requested_at IS NOT NULL
              AND req.model_tag <> 'human:review'
          ))
          AND (
            %(source_model_tag)s IS NULL
            OR EXISTS (
              SELECT 1 FROM llm_extractions src
              WHERE src.page_id = p.id
                AND src.model_tag = %(source_model_tag)s
                AND src.status = 'failed'
                AND src.content_failure
                AND src.attempt_count >= %(max_attempts)s
            )
          )
        ORDER BY CASE WHEN le.id IS NULL THEN 0 ELSE 1 END, (p.id %% %(worker_hash)s)
        LIMIT 1
        FOR UPDATE OF p SKIP LOCKED
    ),
    inserted AS (
        INSERT INTO llm_extractions (page_id, model, model_tag, status, claimed_at, attempt_count)
        SELECT candidate.id, %(model)s, %(model_tag)s, 'claimed', now(), 1
        FROM candidate
        ON CONFLICT (page_id, model_tag) DO UPDATE SET
            status = 'claimed', claimed_at = now(), error_message = NULL,
            raw_text = NULL,
            attempt_count = CASE
                WHEN llm_extractions.status = 'failed' AND llm_extractions.content_failure
                    THEN llm_extractions.attempt_count + 1
                ELSE llm_extractions.attempt_count
            END
        WHERE (
            (llm_extractions.status = 'claimed'
             AND llm_extractions.claimed_at < now() - %(claim_timeout)s * interval '1 second')
            OR (llm_extractions.status = 'failed'
                AND llm_extractions.claimed_at < now() - %(claim_timeout)s * interval '1 second'
                AND (NOT llm_extractions.content_failure OR llm_extractions.attempt_count < %(max_attempts)s))
            OR (%(reprocess_only)s
                AND (llm_extractions.status <> 'claimed'
                     OR llm_extractions.claimed_at < now() - %(claim_timeout)s * interval '1 second')
                AND EXISTS (
                    SELECT 1 FROM llm_extractions req
                    WHERE req.page_id = llm_extractions.page_id
                      AND req.reprocess_requested_at IS NOT NULL
                      AND req.model_tag <> 'human:review'
                ))
        )
        RETURNING page_id
    )
    SELECT (SELECT page_id FROM inserted) AS page_id
"""

# See CLAIM_NEXT_PAGE_SQL's own comment just above -- same fully-static,
# bind-parameter-only construction, same two conditionals baked in the
# same way.
PENDING_EXISTS_SQL = """
    SELECT EXISTS (
        SELECT 1
        FROM pages p
        LEFT JOIN llm_extractions le
            ON le.page_id = p.id AND le.model_tag = %(model_tag)s
        WHERE p.image_uploaded_at IS NOT NULL
          AND p.excluded_at IS NULL
          AND (
            (le.id IS NULL
             AND (
               %(allow_already_extracted)s
               OR (
                 %(use_approval_check)s
                 AND NOT EXISTS (
                   SELECT 1 FROM qc_reviews qr
                   WHERE qr.extraction_id IN (SELECT id FROM llm_extractions WHERE page_id = p.id)
                     AND qr.verdict = 'approved'
                 )
               )
               OR (
                 NOT %(use_approval_check)s
                 AND NOT EXISTS (
                   SELECT 1 FROM llm_extractions any_le
                   WHERE any_le.page_id = p.id AND any_le.status = 'success'
                     AND any_le.model_tag NOT IN (SELECT UNNEST(%(gemma_ocr_only_tags)s))
                 )
               )
             ))
            OR le.status = 'claimed'
            OR (le.status = 'failed'
                AND (NOT le.content_failure OR le.attempt_count < %(max_attempts)s))
            OR (%(reprocess_only)s AND le.id IS NOT NULL)
          )
          AND (NOT %(reprocess_only)s OR EXISTS (
            SELECT 1 FROM llm_extractions req
            WHERE req.page_id = p.id
              AND req.reprocess_requested_at IS NOT NULL
              AND req.model_tag <> 'human:review'
          ))
          AND (
            %(source_model_tag)s IS NULL
            OR EXISTS (
              SELECT 1 FROM llm_extractions src
              WHERE src.page_id = p.id
                AND src.model_tag = %(source_model_tag)s
                AND src.status = 'failed'
                AND src.content_failure
                AND src.attempt_count >= %(max_attempts)s
            )
          )
    )
"""

CLAIM_CONTENDED = object()


def claim_next_page():
    """Atomically claim one page still needing extraction under MODEL_TAG.
    See extract_with_llm.py's claim_next_page() for the full reasoning --
    identical shape, just no `model`/`model_tag` parameters since this
    script only ever runs against the one GEMINI_MODEL its process is
    configured for."""
    logger.info(f"[claim_next_page] ENTRY: model_tag={MODEL_TAG}, model={GEMINI_MODEL}")
    start_time = time.time()

    try:
        # Worker hash for deterministic page distribution across concurrent workers.
        # Replaced random() with (p.id % worker_hash) for 97% performance improvement.
        worker_hash = (hash(socket.gethostname() + str(os.getpid())) % 10007) or 10007
        logger.debug(f"[claim_next_page] Worker hash calculated: {worker_hash}")

        params = {
            "model_tag": MODEL_TAG,
            "model": GEMINI_MODEL,
            "claim_timeout": CLAIM_TIMEOUT_SECONDS,
            "max_attempts": MAX_ATTEMPTS_PER_PAGE,
            "worker_hash": worker_hash,
            "source_model_tag": SOURCE_MODEL_TAG,
            "allow_already_extracted": ALLOW_ALREADY_EXTRACTED,
            "use_approval_check": USE_APPROVAL_CHECK,
            # These two tags' own 'success' rows are an OCR-completion marker
            # with zero catalogue_entries, not a real extraction verdict -- see
            # GEMMA_OCR_ONLY_TAGS' comment -- so they're excluded from the
            # any_le check above: a page Gemma merely OCR'd (nothing has
            # actually extracted structured data from yet) shouldn't look
            # "already covered" to gemini-3.1/3.5-flash-lite's own default run.
            "gemma_ocr_only_tags": list(GEMMA_OCR_ONLY_TAGS),
            # True only for a REPROCESS_ONLY run: claim just the extractions a QC
            # reviewer flagged for reprocessing -- see reprocess_support.py.
            "reprocess_only": REPROCESS_ONLY,
        }
        logger.debug(f"[claim_next_page] Parameters prepared: {len(params)} keys")

        with db_connection() as conn:
            for attempt in range(CLAIM_MAX_ATTEMPTS):
                query_start = time.time()
                try:
                    with conn.cursor() as cur:
                        logger.debug(f"[claim_next_page] Attempt {attempt+1}/{CLAIM_MAX_ATTEMPTS}: Executing CLAIM_NEXT_PAGE_SQL")
                        cur.execute(CLAIM_NEXT_PAGE_SQL, params)
                        (page_id,) = cur.fetchone()
                    query_time = time.time() - query_start
                    logger.info(f"[claim_next_page] CLAIM query executed in {query_time:.3f}s, page_id={page_id}")
                    conn.commit()
                    if page_id is not None:
                        break
                except Exception as e:
                    logger.error(f"[claim_next_page] Error on attempt {attempt+1}: {type(e).__name__}: {e}", exc_info=True)
                    raise
            else:
                logger.info(f"[claim_next_page] No page claimed after {CLAIM_MAX_ATTEMPTS} attempts, checking if pending pages exist")
                with conn.cursor() as cur:
                    query_start = time.time()
                    cur.execute(PENDING_EXISTS_SQL, params)
                    (pending_exists,) = cur.fetchone()
                    query_time = time.time() - query_start
                    logger.info(f"[claim_next_page] PENDING_EXISTS query executed in {query_time:.3f}s, pending_exists={pending_exists}")
                conn.commit()
                return CLAIM_CONTENDED if pending_exists else None

            logger.debug(f"[claim_next_page] Fetching page metadata for page_id={page_id}")
            with conn.cursor() as cur:
                query_start = time.time()
                cur.execute(
                    "SELECT p.page_no, p.b2_account, p.b2_bucket, p.image_key, pf.folder, pf.name "
                    "FROM pages p JOIN pcloud_files pf ON pf.pcloud_fileid = p.pcloud_fileid "
                    "WHERE p.id = %s",
                    (page_id,),
                )
                page_no, account, bucket, image_key, folder, name = cur.fetchone()
                query_time = time.time() - query_start
                logger.debug(f"[claim_next_page] Metadata query executed in {query_time:.3f}s")
            conn.rollback()

        result = {
            "page_id": page_id,
            "page_no": page_no,
            "account": account,
            "bucket": bucket,
            "image_key": image_key,
            "folder": folder,
            "stem": pathlib.Path(name).stem,
        }
        elapsed = time.time() - start_time
        logger.info(f"[claim_next_page] EXIT (success): page_no={page_no}, total_time={elapsed:.3f}s")
        return result

    except Exception as e:
        elapsed = time.time() - start_time
        logger.error(f"[claim_next_page] EXIT (error): {type(e).__name__}: {e}, elapsed={elapsed:.3f}s", exc_info=True)
        raise


def flag_if_printed_page_missing(entry):
    pp = entry.get("printed_page")
    if isinstance(pp, str):
        pp = pp.strip()
    looks_valid = (isinstance(pp, int) and not isinstance(pp, bool)) or (
        isinstance(pp, str) and pp.isdigit()
    )
    if not looks_valid:
        flags = entry.get("flags")
        if not isinstance(flags, list):
            flags = []
        flags.append({"field": "printed_page", "issue": "not visible or unparsable on page"})
        entry["flags"] = flags
    return entry


# Deliberate duplicate of extract_with_llm.py's ENTRY_FIELD_NAMES/
# _looks_like_entry_list/_coerce_to_entry_list -- see that module for the
# full reasoning behind each recovered shape. Kept in sync by hand.
ENTRY_FIELD_NAMES = {
    "quarter", "pdf_page", "printed_page", "section", "lang", "char", "topic",
    "serial", "reg", "copies", "printer_verbatim", "printer", "pcity", "author",
    "title", "title_native", "gloss", "pp_verbatim", "publisher", "pubcity",
    "date", "price", "edition", "format", "method", "educ", "copyright",
    "notes", "marks", "flags",
}


def _looks_like_entry_list(value):
    return (
        isinstance(value, list)
        and len(value) > 0
        and all(isinstance(e, dict) and (e.keys() & ENTRY_FIELD_NAMES) for e in value)
    )


def _coerce_to_entry_list(parsed):
    if isinstance(parsed, list):
        result = parsed
    elif not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON array, got {type(parsed).__name__}")
    else:
        list_items = [(k, v) for k, v in parsed.items() if isinstance(v, list)]
        has_dict_value = any(isinstance(v, dict) for v in parsed.values())

        is_entries_envelope = False
        if len(list_items) == 1 and not has_dict_value:
            sole_key, sole_value = list_items[0]
            if len(sole_value) == 0:
                is_entries_envelope = sole_key not in ENTRY_FIELD_NAMES
            else:
                is_entries_envelope = _looks_like_entry_list(sole_value)

        if is_entries_envelope:
            list_key, entries = list_items[0]
            backfill = {k: v for k, v in parsed.items() if k != list_key and k in ENTRY_FIELD_NAMES}
            for entry in entries:
                for k, v in backfill.items():
                    entry.setdefault(k, v)
            result = entries
        else:
            known_keys = parsed.keys() & ENTRY_FIELD_NAMES
            if known_keys and not has_dict_value:
                result = [parsed]
            elif not known_keys and not has_dict_value:
                if len(list_items) != 1:
                    raise ValueError(f"expected a JSON array, got dict with keys {sorted(parsed.keys())}")
                result = list_items[0][1]
            else:
                raise ValueError(f"expected a JSON array, got dict with keys {sorted(parsed.keys())}")

    bad_types = sorted({type(e).__name__ for e in result if not isinstance(e, dict)})
    if bad_types:
        raise ValueError(f"expected a list of entry objects, got element type(s) {bad_types}")
    return result


_LAST_CALL_AT = [0.0]  # mutable single-element box; a plain module global
# reassigned from inside pace() would need a `global` statement at every
# call site otherwise -- this is simpler for a script with exactly one
# in-process caller (no threads/workers here, single-worker by design).

# Token & cost counters across all API calls in this worker run (issue #171).
_TOKEN_USAGE = {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0}
GEMINI_INPUT_COST_PER_1M = float(os.environ.get("GEMINI_INPUT_COST_PER_1M", "0"))
GEMINI_OUTPUT_COST_PER_1M = float(os.environ.get("GEMINI_OUTPUT_COST_PER_1M", "0"))


def pace():
    """Sleep just enough to keep requests at least PACE_SECONDS apart,
    measured from the *end* of the previous call to the *start* of this
    one -- not a blind sleep(PACE_SECONDS) before every call, so a call
    that itself took longer than the pace interval (a large/dense page)
    doesn't add needless extra delay on top."""
    wait = PACE_SECONDS - (time.time() - _LAST_CALL_AT[0])
    if wait > 0:
        time.sleep(wait)


GEMINI_MAX_RETRIES = 5

# 503 ("This model is currently experiencing high demand ... try again
# later") and the other 5xx codes are explicitly transient by Google's own
# wording, same as a 429 -- retried with the same backoff instead of
# burning an attempt_count immediately. 500/502/504 aren't observed in
# practice as of this writing but are included on the same reasoning.
GEMINI_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _gemini_post(body, context):
    """Shared POST-with-pace-and-retry core for both gemini_generate()
    and gemini_ocr_full_page() below -- pacing and backoff apply per HTTP
    call, not per logical operation, and both make one call each, so they
    share this rather than each keeping its own copy of the retry loop.
    Returns the model's raw text response; raises (no .raw_text attached,
    i.e. transient by is_content_failure()'s convention) on anything short
    of a clean 200 with a text candidate in it."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}

    backoff = 30
    for attempt in range(1, GEMINI_MAX_RETRIES + 1):
        pace()
        resp = requests.post(
            url, json=body, headers=headers,
            timeout=(GEMINI_CONNECT_TIMEOUT_SECONDS, GEMINI_READ_TIMEOUT_SECONDS),
        )
        _LAST_CALL_AT[0] = time.time()
        if resp.status_code in GEMINI_RETRYABLE_STATUS_CODES:
            retry_after = resp.headers.get("Retry-After")
            wait = float(retry_after) if retry_after else backoff
            print(f"    {resp.status_code} from Gemini for {context} (attempt {attempt}/{GEMINI_MAX_RETRIES}); waiting {wait:.0f}s")
            time.sleep(wait)
            backoff = min(backoff * 2, 300)
            continue
        break
    else:
        exc = RuntimeError(f"Gemini kept returning {resp.status_code} after {GEMINI_MAX_RETRIES} retries")
        # Originally only a 429 set this (the assumption being a 5xx is
        # "This model is currently experiencing high demand" -- generic
        # infra, not quota). A live run against gemini-3.7-flash (RPD 20)
        # disproved that: once its daily quota actually hit 20/20, Google
        # returned a *mix* of 429 and 503 for the same underlying
        # exhaustion within the same retry loop (503, 429, 503, ...) --
        # not a clean, consistent 429. So the status code alone can't
        # distinguish "real quota exhaustion" from "genuine infra
        # blip" here. What still can: GEMINI_MAX_RETRIES worth of
        # exponential backoff (up to 300s per attempt, ~12.5 minutes
        # cumulative) surviving intact. A real transient blip clears
        # within a retry or two; nothing Google-side stays broken for
        # 12+ minutes on every single attempt. So ANY status in
        # GEMINI_RETRYABLE_STATUS_CODES exhausting all retries is now
        # treated the same as a 429 -- tagged here, checked in
        # process_page()/main(), so a whole run doesn't keep claiming
        # pages (each costing a real B2 download) against a quota that's
        # already known to be dead for the rest of the day. See the
        # module docstring's "gemini-3.6-flash ... almost entirely stuck
        # retrying 429s" note for what happens without this guard.
        exc.gemini_rate_limited = True
        raise exc

    if not resp.ok:
        # Anything other than a clean 200 (auth, bad request, 5xx) is
        # transient/infra by the same convention extract_with_llm.py uses
        # for a non-ok Ollama response -- retried indefinitely, not capped.
        raise RuntimeError(f"Gemini generateContent returned {resp.status_code}: {resp.text[:2000]}")

    payload = resp.json()
    usage = payload.get("usageMetadata") or {}
    _TOKEN_USAGE["calls"] += 1
    _TOKEN_USAGE["prompt_tokens"] += int(usage.get("promptTokenCount") or 0)
    _TOKEN_USAGE["output_tokens"] += int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
    _TOKEN_USAGE["total_tokens"] += int(usage.get("totalTokenCount") or 0)
    try:
        return payload["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError) as exc:
        raise RuntimeError(f"Gemini response had no text candidate: {json.dumps(payload)[:2000]}") from exc


def gemini_generate(image_bytes, context="", reviewer_note=None):
    """The structured-extraction call: JSON mode, schema-constrained
    prompt. Returns (entries, raw_text); raises with .raw_text attached on
    a parse/shape failure, same contract as extract_with_llm.py's
    extract_page()."""
    image_size = len(image_bytes)
    logger.debug(f"[gemini_generate] ENTRY: context={context}, image_size={image_size}")

    b64 = base64.b64encode(image_bytes).decode()
    body = {
        "system_instruction": {"parts": [{"text": with_reviewer_note(GEMINI_SYSTEM_PROMPT, reviewer_note)}]},
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/webp", "data": b64}},
                {"text": "Output the JSON array for this page only."},
            ],
        }],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    started = time.time()
    try:
        raw_text = _gemini_post(body, context)
        api_time = time.time() - started
        text = raw_text.strip()
        text = re.sub(r"^```(json)?|```$", "", text, flags=re.M).strip()
        print(f"    gemini response for {context} in {api_time:.1f}s total ({len(text)} chars): {text[:300]!r}")
        logger.info(f"[gemini_generate] API call succeeded: context={context}, response_size={len(raw_text)}, time={api_time:.3f}s")

        try:
            parsed = json.loads(text)
            entries = _coerce_to_entry_list(parsed)
            logger.debug(f"[gemini_generate] Parsed {len(entries)} entries from response")
        except Exception as exc:
            exc.raw_text = raw_text
            logger.error(f"[gemini_generate] Parse error: {type(exc).__name__}: {exc}")
            raise
        logger.info(f"[gemini_generate] EXIT (success): context={context}, entries={len(entries)}")
        return entries, raw_text
    except Exception as e:
        logger.error(f"[gemini_generate] EXIT (error): context={context}, error={type(e).__name__}: {str(e)[:100]}")
        raise


def gemini_ocr_full_page(image_bytes, context=""):
    """Independent of gemini_generate(): a verbatim transcription of
    everything on the page, not just the catalogue entries the schema-
    constrained prompt asks for. See extract_with_llm.py's ocr_full_page()
    for the full reasoning -- identical shape, just plain text instead of
    JSON mode, and no system_instruction (the OCR prompt is the only
    instruction this call needs)."""
    image_size = len(image_bytes)
    logger.debug(f"[gemini_ocr_full_page] ENTRY: context={context}, image_size={image_size}")

    b64 = base64.b64encode(image_bytes).decode()
    body = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/webp", "data": b64}},
                {"text": GEMINI_OCR_PROMPT},
            ],
        }],
    }
    started = time.time()
    try:
        raw_text = _gemini_post(body, context)
        api_time = time.time() - started
        print(f"    full-page OCR for {context} in {api_time:.1f}s total ({len(raw_text)} chars)")
        logger.info(f"[gemini_ocr_full_page] EXIT (success): context={context}, text_size={len(raw_text)}, time={api_time:.3f}s")
        return raw_text
    except Exception as e:
        api_time = time.time() - started
        logger.error(f"[gemini_ocr_full_page] EXIT (error): context={context}, error={type(e).__name__}: {str(e)[:100]}, time={api_time:.3f}s")
        raise


def _text(entry, key):
    v = entry.get(key)
    return None if v is None else str(v)


def _int_or_none(entry, key):
    v = entry.get(key)
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    return None


def _bool_or_none(entry, key):
    v = entry.get(key)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        low = v.strip().lower()
        if low in ("true", "yes", "1"):
            return True
        if low in ("false", "no", "0", ""):
            return False
    return None


def build_entry_row(extraction_id, entry_index, entry):
    return (
        extraction_id,
        entry_index,
        _text(entry, "quarter"),
        _int_or_none(entry, "pdf_page"),
        _int_or_none(entry, "printed_page"),
        _text(entry, "section"),
        _text(entry, "lang"),
        _text(entry, "char"),
        _text(entry, "topic"),
        _int_or_none(entry, "serial"),
        _text(entry, "reg"),
        _text(entry, "copies"),
        _text(entry, "printer_verbatim"),
        _text(entry, "printer"),
        _text(entry, "pcity"),
        _text(entry, "author"),
        _text(entry, "title"),
        _bool_or_none(entry, "title_native"),
        _text(entry, "gloss"),
        _text(entry, "pp_verbatim"),
        _text(entry, "publisher"),
        _text(entry, "pubcity"),
        _text(entry, "date"),
        _text(entry, "price"),
        _text(entry, "edition"),
        _text(entry, "format"),
        _text(entry, "method"),
        _text(entry, "educ"),
        _text(entry, "copyright"),
        _text(entry, "notes"),
        _text(entry, "marks"),
        Json(entry.get("flags") or []),
        _text(entry, "source_folder"),
        _text(entry, "source_pdf"),
    )


INSERT_ENTRY_SQL = """
    INSERT INTO catalogue_entries (
        extraction_id, entry_index, quarter, pdf_page, printed_page, section, lang,
        char_qualifier, topic, serial, reg, copies, printer_verbatim, printer, pcity,
        author, title, title_native, gloss, pp_verbatim, publisher, pubcity, date,
        price, edition, format, method, educ, copyright, notes, marks, flags,
        source_folder, source_pdf
    ) VALUES (
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
    )
"""


def db_save_extraction_success(page_id, entries, raw_text):
    logger.info(f"[db_save_extraction_success] page_id={page_id}, entries={len(entries)}, raw_text_size={len(raw_text.encode('utf-8')) if raw_text else 0}")
    try:
        start_time = time.time()
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO llm_extractions (page_id, model, model_tag, status, raw_text) "
                "VALUES (%s, %s, %s, 'success', %s) "
                "ON CONFLICT (page_id, model_tag) DO UPDATE SET "
                "status = 'success', "
                "raw_text = EXCLUDED.raw_text, error_message = NULL, created_at = now() "
                "RETURNING id",
                (page_id, GEMINI_MODEL, MODEL_TAG, raw_text),
            )
            extraction_id = cur.fetchone()[0]
            cur.execute("DELETE FROM catalogue_entries WHERE extraction_id = %s", (extraction_id,))
            for idx, entry in enumerate(entries):
                cur.execute(INSERT_ENTRY_SQL, build_entry_row(extraction_id, idx, entry))
            conn.commit()
        elapsed = time.time() - start_time
        logger.info(f"[db_save_extraction_success] SUCCESS: page_id={page_id}, extraction_id={extraction_id}, time={elapsed:.3f}s")
    except Exception as e:
        logger.error(f"[db_save_extraction_success] FAILED: page_id={page_id}, error={type(e).__name__}: {e}", exc_info=True)
        raise


def db_save_extraction_failure(page_id, error_message, raw_text, content_failure):
    logger.info(f"[db_save_extraction_failure] page_id={page_id}, content_failure={content_failure}, error_len={len(error_message) if error_message else 0}, raw_text_size={len(raw_text.encode('utf-8')) if raw_text else 0}")
    try:
        start_time = time.time()
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO llm_extractions "
                "(page_id, model, model_tag, status, error_message, raw_text, content_failure) "
                "VALUES (%s, %s, %s, 'failed', %s, %s, %s) "
                "ON CONFLICT (page_id, model_tag) DO UPDATE SET "
                "status = 'failed', error_message = EXCLUDED.error_message, "
                "raw_text = EXCLUDED.raw_text, content_failure = EXCLUDED.content_failure, "
                "created_at = now()",
                (page_id, GEMINI_MODEL, MODEL_TAG, error_message, raw_text, content_failure),
            )
            conn.commit()
        elapsed = time.time() - start_time
        logger.info(f"[db_save_extraction_failure] SUCCESS: page_id={page_id}, time={elapsed:.3f}s")
    except Exception as e:
        logger.error(f"[db_save_extraction_failure] FAILED: page_id={page_id}, error={type(e).__name__}: {e}", exc_info=True)
        raise


def is_content_failure(exc):
    return getattr(exc, "raw_text", None) is not None


# See the module docstring's "rate limits" section, the OCR-only exception
# there. Both tags' gemini_generate() success rate was 0 across live runs
# (hundreds of real attempts) -- Gemma served this way doesn't reliably
# honor JSON mode -- so structured extraction is skipped for them entirely;
# process_page() below branches on this set.
GEMMA_OCR_ONLY_TAGS = {"gemma-4-31b-it", "gemma-4-26b-a4b-it"}


def process_page(clients, claim):
    """Extract one already-claimed page. See extract_with_llm.py's
    process_page() -- identical shape, including the full-page OCR call,
    minus the model/model_tag parameters this script doesn't need."""
    page_id = claim["page_id"]
    page_no = claim["page_no"]
    account = claim["account"]
    bucket = claim["bucket"]
    image_key = claim["image_key"]
    folder = claim["folder"]
    stem = claim["stem"]
    context = f"{folder}/{stem} page {page_no}"

    process_start = time.time()
    logger.info(f"[process_page] ENTRY: page_id={page_id}, page_no={page_no}, account={account}, folder={folder}")
    print(f"  page {page_no}: b2 account={account} bucket={bucket} key={image_key}")
    raw_text = None
    # Set from either the OCR call below or the extraction call further
    # down (whichever exhausts its retries first, on a 429 or a 5xx) --
    # surfaced to main() so a whole run stops claiming further pages once
    # the daily quota looks dead, rather than paying a B2 download for
    # each one only to retry into the same wall. See _gemini_post()'s
    # .gemini_rate_limited comment for why a 5xx exhaustion counts the
    # same as a 429 one.
    ocr_rate_limited = False
    try:
        try:
            client = clients[account]
        except KeyError:
            raise RuntimeError(
                f"page {folder}/{stem} page_no={page_no} is recorded in account "
                f"{account!r}, but that account isn't configured in this run's secrets"
            )
        try:
            image_bytes = b2_get_bytes(client, bucket, image_key)
        except Exception as exc:
            exc.b2_download_failure = True
            raise

        if MODEL_TAG in GEMMA_OCR_ONLY_TAGS:
            # OCR *is* the whole job for these two tags -- see
            # GEMMA_OCR_ONLY_TAGS' comment above. Unlike the best-effort OCR
            # call further down (which can't fail the page, since
            # gemini_generate() alone decides success/failure there), a
            # failure here IS the page's failure: there's no second call to
            # fall back on, so it propagates to the except block below like
            # any other page failure.
            page_text = gemini_ocr_full_page(image_bytes, context=context)
            db_save_page_ocr_text(page_id, GEMINI_MODEL, MODEL_TAG, page_text, image_bytes=image_bytes)
            # Zero entries deliberately -- see GEMMA_OCR_ONLY_TAGS' comment.
            # This llm_extractions row exists only so claim_next_page()'s
            # existing claim/retry machinery keeps working unchanged (a
            # 'success' row is never reclaimed); it never carries real
            # catalogue data for these two tags.
            db_save_extraction_success(page_id, [], page_text)
            print(f"done (OCR-only): {context}")
            return True, False, False

        # Full-page OCR: independent of the structured extraction below --
        # best-effort, and deliberately not allowed to affect this page's
        # success/failure/retry accounting (MAX_ATTEMPTS_PER_PAGE,
        # content_failure, MAX_B2_FAILURES_PER_WORKER all stay scoped to
        # gemini_generate()'s outcome only), exactly like
        # extract_with_llm.py's process_page() treats its own OCR call.
        try:
            page_text = gemini_ocr_full_page(image_bytes, context=context)
            db_save_page_ocr_text(page_id, GEMINI_MODEL, MODEL_TAG, page_text, image_bytes=image_bytes)
        except Exception as exc:
            ocr_rate_limited = getattr(exc, "gemini_rate_limited", False)
            print(f"WARNING: full-page OCR failed for {context}: {exc}")
            db_save_page_ocr_failure(page_id, GEMINI_MODEL, MODEL_TAG, str(exc))
        # A page a reviewer sent back for reprocessing carries their note; tell the
        # model what was wrong the first time (None for a normal first attempt).
        reviewer_note = fetch_reprocess_note(db_connection, page_id, MODEL_TAG)
        if reviewer_note:
            print(f"    reprocessing with reviewer note: {reviewer_note[:200]!r}")
        entries, raw_text = gemini_generate(image_bytes, context=context, reviewer_note=reviewer_note)
        for entry in entries:
            entry.setdefault("source_folder", folder)
            entry.setdefault("source_pdf", stem)
            entry["pdf_page"] = page_no - 1
            flag_if_printed_page_missing(entry)
        entries_json = json.dumps(entries)
        entries_size = len(entries_json.encode('utf-8'))
        print(f"    saving {len(entries)} entries for {context}: {entries_json[:500]!r}")
        logger.info(f"[process_page] Extracted {len(entries)} entries, json_size={entries_size} bytes")
        db_save_extraction_success(page_id, entries, raw_text)
        print(f"done: {context}")
        elapsed = time.time() - process_start
        logger.info(f"[process_page] EXIT (success): page_id={page_id}, page_no={page_no}, entries={len(entries)}, time={elapsed:.3f}s")
        return True, False, ocr_rate_limited
    except Exception as exc:
        content_failure = is_content_failure(exc)
        b2_download_failure = getattr(exc, "b2_download_failure", False)
        gemini_rate_limited = ocr_rate_limited or getattr(exc, "gemini_rate_limited", False)
        raw_text = getattr(exc, "raw_text", raw_text)
        print(f"WARNING: page {page_no} of {folder}/{stem} failed: {exc}; will retry next run")
        elapsed = time.time() - process_start
        logger.error(f"[process_page] EXIT (error): page_id={page_id}, page_no={page_no}, error={type(exc).__name__}: {str(exc)[:100]}, b2_fail={b2_download_failure}, gemini_limited={gemini_rate_limited}, time={elapsed:.3f}s")
        db_save_extraction_failure(page_id, str(exc), raw_text, content_failure)
        return False, b2_download_failure, gemini_rate_limited


def count_capped_failures():
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM llm_extractions "
            "WHERE model_tag = %s AND status = 'failed' AND content_failure "
            "AND attempt_count >= %s",
            (MODEL_TAG, MAX_ATTEMPTS_PER_PAGE),
        )
        return cur.fetchone()[0]


def main():
    logger.info(f"[main] ENTRY: model={GEMINI_MODEL}, model_tag={MODEL_TAG}, pace={PACE_SECONDS}s")
    main_start = time.time()

    clients = {aid: b2_client(acct) for aid, acct in B2_ACCOUNTS.items()}
    logger.debug(f"[main] B2 clients initialized: {list(clients.keys())}")

    print(f"model: {GEMINI_MODEL} (tag: {MODEL_TAG}); pace: {PACE_SECONDS}s between requests")
    logger.info(f"[main] Configuration: MODEL_TAG={MODEL_TAG}, PACE_SECONDS={PACE_SECONDS}")
    if SOURCE_MODEL_TAG:
        print(f"rescue mode: only claiming pages capped out as content failures under source model tag {SOURCE_MODEL_TAG!r}")
        logger.info(f"[main] Rescue mode enabled: SOURCE_MODEL_TAG={SOURCE_MODEL_TAG}")
    if ALLOW_ALREADY_EXTRACTED:
        print("ALLOW_ALREADY_EXTRACTED set: will claim pages another model/textparse/human already succeeded on")
        logger.info(f"[main] ALLOW_ALREADY_EXTRACTED=True")
    elif USE_APPROVAL_CHECK:
        print("approval-check mode: processing all pages without an 'approved' verdict, ignoring other models' extractions")
        logger.info(f"[main] USE_APPROVAL_CHECK=True")
    else:
        print("default: skipping pages that already have a successful extraction from any source")
        logger.info(f"[main] Default mode: skipping already-extracted pages")
    if MAX_PAGES_PER_WORKER:
        print(f"MAX_PAGES_PER_WORKER set: stopping after {MAX_PAGES_PER_WORKER} page(s)")
        logger.info(f"[main] MAX_PAGES_PER_WORKER={MAX_PAGES_PER_WORKER}")

    processed = 0
    any_incomplete = False
    limited = False
    contended = False
    b2_capped = False
    b2_failures = 0
    gemini_rate_capped = False
    gemini_rate_limit_failures = 0
    loop_start = time.time()
    while True:
        if elapsed() > MAX_RUNTIME_SECONDS:
            print(f"runtime guard tripped after {elapsed():.0f}s; stopping before claiming another page")
            sys.exit(RUNTIME_GUARD_EXIT_CODE)
        if MAX_PAGES_PER_WORKER and processed >= MAX_PAGES_PER_WORKER:
            print(f"MAX_PAGES_PER_WORKER limit ({MAX_PAGES_PER_WORKER}) reached; stopping")
            limited = True
            break

        claim = claim_next_page()
        if claim is None:
            break
        if claim is CLAIM_CONTENDED:
            print("gave up after repeated claim contention, not confirmed exhaustion; other workers or a later run may still find pages")
            contended = True
            break
        ok, b2_download_failure, gemini_rate_limited = process_page(clients, claim)
        if not ok:
            any_incomplete = True
            if b2_download_failure:
                b2_failures += 1
        # Deliberately NOT nested under `if not ok:` above -- the OCR call
        # is best-effort (see process_page()'s own comment) and its
        # failure never flips a page to ok=False, so a page whose OCR
        # call exhausted retries on a 429/5xx but whose extraction call
        # then succeeded anyway still reports gemini_rate_limited=True on
        # the ok=True path. Nesting this here missed exactly that case in
        # production (run 35461856969: page 95's OCR exhausted retries,
        # extraction succeeded two retries later, the page counted as a
        # success, and the guard below never tripped -- the run ground on
        # for another ~140 minutes and 70+ pages against an already-dead
        # daily quota until someone cancelled it by hand).
        if gemini_rate_limited:
            gemini_rate_limit_failures += 1
        processed += 1
        print(f"count of pages processed so far: {processed}")
        if MAX_B2_FAILURES_PER_WORKER and b2_failures >= MAX_B2_FAILURES_PER_WORKER:
            print(f"{b2_failures} B2 download failures this run; stopping before claiming another page")
            b2_capped = True
            break
        if MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER and gemini_rate_limit_failures >= MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER:
            print(
                f"{gemini_rate_limit_failures} page(s) exhausted retries on a Gemini 429/5xx this run "
                f"(MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER={MAX_GEMINI_RATE_LIMIT_FAILURES_PER_WORKER}); "
                "treating this as the daily free-tier quota, not claiming another page"
            )
            gemini_rate_capped = True
            break

    loop_elapsed = time.time() - loop_start
    print(f"processed {processed} page(s) total; stopped for the reason logged above")
    if processed > 0 and loop_elapsed > 0:
        pages_per_hr = processed / (loop_elapsed / 3600.0)
        avg_s = loop_elapsed / processed
        in_tok = _TOKEN_USAGE["prompt_tokens"]
        out_tok = _TOKEN_USAGE["output_tokens"]
        tot_tok = _TOKEN_USAGE["total_tokens"]
        print(
            f"benchmark: {pages_per_hr:.1f} pages/hr ({avg_s:.2f}s/page) | "
            f"calls={_TOKEN_USAGE['calls']} | tokens in={in_tok:,} out={out_tok:,} total={tot_tok:,}"
        )
        if GEMINI_INPUT_COST_PER_1M or GEMINI_OUTPUT_COST_PER_1M:
            est_cost = (in_tok / 1_000_000.0) * GEMINI_INPUT_COST_PER_1M + (out_tok / 1_000_000.0) * GEMINI_OUTPUT_COST_PER_1M
            per_1k = est_cost / processed * 1000.0
            print(f"estimated cost: ${est_cost:.4f} (${per_1k:.2f} per 1,000 pages)")
    logger.info(f"[main] Processing complete: processed={processed}, any_incomplete={any_incomplete}, loop_time={loop_elapsed:.1f}s")

    if gemini_rate_capped:
        print("stopping now rather than exiting non-zero at the bottom: the daily Gemini quota, not a bug, is why pages are failing")
        logger.warning(f"[main] EXIT: GEMINI_RATE_LIMIT (code={GEMINI_RATE_LIMIT_EXIT_CODE}), failures={gemini_rate_limit_failures}")
        sys.exit(GEMINI_RATE_LIMIT_EXIT_CODE)
    if limited:
        print(f"limited run: stopped at MAX_PAGES_PER_WORKER ({MAX_PAGES_PER_WORKER}); whether more pages remain is unknown")
        logger.info(f"[main] EXIT: Limited run, MAX_PAGES_PER_WORKER={MAX_PAGES_PER_WORKER}")
    elif contended:
        print("stopped on claim contention; backlog status unknown, not confirmed exhausted")
        logger.warning(f"[main] EXIT: Claim contention detected")
    elif b2_capped:
        print(f"stopped after {b2_failures} B2 download failures (MAX_B2_FAILURES_PER_WORKER={MAX_B2_FAILURES_PER_WORKER})")
        logger.warning(f"[main] EXIT: B2 capped, failures={b2_failures}")
    else:
        capped = count_capped_failures()
        if capped:
            print(
                f"claimable backlog exhausted, but {capped} page(s) had content the model "
                f"couldn't produce a usable response for after {MAX_ATTEMPTS_PER_PAGE} attempts "
                "and need manual review or a different model"
            )
            logger.info(f"[main] EXIT: Backlog exhausted, capped_failures={capped}")
        else:
            print("all pages processed")
            logger.info(f"[main] EXIT: All pages processed successfully")

    total_elapsed = time.time() - main_start
    if any_incomplete:
        print("one or more pages failed extraction; exiting non-zero so this is visible")
        logger.error(f"[main] EXIT (error): Some pages failed, total_time={total_elapsed:.1f}s")
        sys.exit(1)
    else:
        logger.info(f"[main] EXIT (success): total_time={total_elapsed:.1f}s, processed={processed}")
        sys.exit(0)


if __name__ == "__main__":
    main()
