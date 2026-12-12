"""Read-only prototype for multi-pass layout & table-structure evaluation (#166).

Samples N pages from canonical extractions (or a specific comma-separated
PAGE_IDS list), runs a lightweight layout + row-count pass via Gemini, and
compares the predicted row_count against the stored canonical entry_count.
Writes nothing to the database.
"""
import json
import os
import sys

import boto3
import psycopg2
import requests

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
SUPABASE_DB_URL = os.environ.get("SUPABASE_DB_URL", "")
SAMPLE_LIMIT = int(os.environ.get("SAMPLE_LIMIT", "10"))
PAGE_IDS = [int(x) for x in os.environ.get("PAGE_IDS", "").split(",") if x.strip()]

LAYOUT_PROMPT = """Inspect this scanned catalogue page and return ONLY a JSON object with:
{
  "layout_kind": "paragraph" | "table" | "mixed" | "front_matter" | "blank",
  "column_count": <int or null if not a table>,
  "row_count": <int: number of distinct catalogue entries on this page>,
  "spans_gutter": <bool: true if a table visibly spans across a two-page gutter>,
  "notes": "<short observation>"
}
Count only actual catalogue entries (exclude page headers, column headers, and section headings)."""


def main():
    if not GEMINI_API_KEY or not SUPABASE_DB_URL:
        sys.exit("Set GEMINI_API_KEY and SUPABASE_DB_URL to run this prototype.")

    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["B2_ENDPOINT"],
        aws_access_key_id=os.environ["B2_KEY_ID"],
        aws_secret_access_key=os.environ["B2_APPLICATION_KEY"],
    )

    with psycopg2.connect(SUPABASE_DB_URL) as conn, conn.cursor() as cur:
        if PAGE_IDS:
            cur.execute(
                """
                SELECT p.id, p.b2_bucket, p.image_key, pec.entry_count
                FROM pages p
                JOIN page_extractions_canonical pec ON pec.page_id = p.id
                WHERE p.id = ANY(%s)
                ORDER BY p.id
                """,
                (PAGE_IDS,),
            )
        else:
            cur.execute(
                """
                SELECT p.id, p.b2_bucket, p.image_key, pec.entry_count
                FROM pages p
                JOIN page_extractions_canonical pec ON pec.page_id = p.id
                WHERE p.image_uploaded_at IS NOT NULL AND p.excluded_at IS NULL
                ORDER BY random()
                LIMIT %s
                """,
                (SAMPLE_LIMIT,),
            )
        rows = cur.fetchall()

    import base64

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}

    results = []
    for page_id, bucket, key, canonical_count in rows:
        img_bytes = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        body = {
            "contents": [{
                "parts": [
                    {"inline_data": {"mime_type": "image/webp", "data": base64.b64encode(img_bytes).decode()}},
                    {"text": LAYOUT_PROMPT},
                ],
            }],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        resp = requests.post(url, json=body, headers=headers, timeout=60)
        resp.raise_for_status()
        text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(text)
        diff = (parsed.get("row_count") or 0) - (canonical_count or 0)
        results.append({"page_id": page_id, "canonical_count": canonical_count, **parsed, "diff": diff})
        print(f"page {page_id}: layout={parsed.get('layout_kind')} row_count={parsed.get('row_count')} canonical={canonical_count} diff={diff:+d} gutter={parsed.get('spans_gutter')}")

    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
