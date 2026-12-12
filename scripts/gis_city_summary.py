"""Read-only city & publishing-flow summary for Python GIS prep (issue #170).

Queries canonical publisher cities (pubcity), printer cities (pcity), and
pubcity -> pcity origin-destination pairs (including self-loops such as
Lahore -> Lahore) using field_value_map canonical spellings.
"""
import os

import psycopg2

SUPABASE_DB_URL = os.environ["SUPABASE_DB_URL"]
TOP_LIMIT = int(os.environ.get("TOP_LIMIT", "25"))

FLOWS_SQL = """
    SELECT
        coalesce(mc.canonical_value, cec.pubcity) AS pub_city,
        coalesce(mpc.canonical_value, cec.pcity) AS prn_city,
        count(*) AS entries
    FROM catalogue_entries_canonical cec
    LEFT JOIN field_value_map mc  ON mc.field  = 'pubcity' AND mc.raw_value  = cec.pubcity
    LEFT JOIN field_value_map mpc ON mpc.field = 'pcity'   AND mpc.raw_value = cec.pcity
    WHERE nullif(btrim(cec.pubcity), '') IS NOT NULL
      AND nullif(btrim(cec.pcity), '') IS NOT NULL
    GROUP BY 1, 2
    ORDER BY entries DESC
    LIMIT %s
"""

DISTINCT_CITIES_SQL = """
    WITH cities AS (
        SELECT coalesce(mc.canonical_value, cec.pubcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mc ON mc.field = 'pubcity' AND mc.raw_value = cec.pubcity
        WHERE nullif(btrim(cec.pubcity), '') IS NOT NULL
        UNION
        SELECT coalesce(mpc.canonical_value, cec.pcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mpc ON mpc.field = 'pcity' AND mpc.raw_value = cec.pcity
        WHERE nullif(btrim(cec.pcity), '') IS NOT NULL
    )
    SELECT count(*) FROM cities
"""


def main():
    with psycopg2.connect(SUPABASE_DB_URL) as conn, conn.cursor() as cur:
        cur.execute(DISTINCT_CITIES_SQL)
        (distinct_cities,) = cur.fetchone()
        cur.execute(FLOWS_SQL, (TOP_LIMIT,))
        flows = cur.fetchall()

    lines = [
        "## GIS city & flow summary",
        "",
        f"- Distinct canonical cities (`pubcity` ∪ `pcity` to geocode): **{distinct_cities:,}**",
        "",
        f"### Top {TOP_LIMIT} `pubcity` → `pcity` flows",
        "",
        "| Publisher city | Printer city | Entries | Self-loop |",
        "|---|---|---:|---|",
    ]
    for pub_city, prn_city, entries in flows:
        self_loop = "yes" if pub_city.lower() == prn_city.lower() else "no"
        lines.append(f"| {pub_city} | {prn_city} | {entries:,} | {self_loop} |")

    report = "\n".join(lines)
    print(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(report + "\n")


if __name__ == "__main__":
    main()
