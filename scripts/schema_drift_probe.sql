-- Read-only, aggregate-only schema drift probe for issue #168.
-- For every extracted field of catalogue_entries_canonical: how often is it filled in,
-- per decade (and per 5-year band for the transition years)?  A field that is ~0% in
-- one period and ~100% in another is a layout change in the catalogue, an extraction
-- gap, or a transitional field.  Counts and percentages only -- no row dumps.
--
-- Period of an entry = year of its quarter ("1910Q2"), else the start year of the
-- catalogue date, else the first year of the source PDF's name.
-- Derived date_* columns other than date_iso are left out (they are always filled by the parser).
-- New columns on the table are picked up automatically (the field list comes from to_jsonb).

\echo '== 0. Entries per decade =='
CREATE TEMP VIEW _drift_base AS
SELECT c.*,
       coalesce(nullif(substring(c.quarter from '^\d{4}'), '')::int,
                extract(year FROM c.date_start)::int,
                (SELECT y_from FROM catalogue_pdf_year_window(c.source_pdf))) AS yr
FROM catalogue_entries_canonical c;

SELECT coalesce((yr / 10 * 10)::text, 'unknown') AS decade,
       count(*) AS entries,
       count(DISTINCT page_id) AS pages,
       count(DISTINCT source_pdf) AS pdfs
FROM _drift_base GROUP BY 1 ORDER BY 1;

\echo '== 1. Fill rate (% of entries with a non-empty value) per field and decade (decades with >= min_entries entries) =='
-- Decades with fewer than :min_entries entries (OCR'd bad years such as 1340 or 5410) are left out
-- of sections 1-2: a 1-4 row "decade" would dominate the spread and jump columns with noise.
\if :{?min_entries}
\else
\set min_entries 100
\endif
CREATE TEMP TABLE _drift_fill AS
WITH ex AS (
    SELECT coalesce((b.yr / 10 * 10)::text, 'unknown') AS decade, e.key, e.value
    FROM _drift_base b
    CROSS JOIN LATERAL jsonb_each_text(to_jsonb(b)) e
    WHERE coalesce((b.yr / 10 * 10)::text, 'unknown') IN
              (SELECT coalesce((yr / 10 * 10)::text, 'unknown') FROM _drift_base
               GROUP BY 1 HAVING count(*) >= :min_entries)
      AND e.key !~ '^date_(?!iso$)' AND e.key NOT IN ('id', 'page_id', 'entry_index', 'source_extraction_id', 'created_at',
                        'yr', 'priority', 'model_tag')
),
n AS (SELECT coalesce((yr / 10 * 10)::text, 'unknown') AS decade, count(*) AS n FROM _drift_base GROUP BY 1 HAVING count(*) >= :min_entries)
SELECT ex.key AS field, ex.decade,
       round(100.0 * count(*) FILTER (WHERE ex.value IS NOT NULL AND btrim(ex.value) NOT IN ('', 'null', '[]', 'false'))
             / n.n, 1) AS pct_filled
FROM ex JOIN n USING (decade)
GROUP BY ex.key, ex.decade, n.n;

SELECT field,
       max(pct_filled) FILTER (WHERE decade = '1860') AS "1860s",
       max(pct_filled) FILTER (WHERE decade = '1870') AS "1870s",
       max(pct_filled) FILTER (WHERE decade = '1880') AS "1880s",
       max(pct_filled) FILTER (WHERE decade = '1890') AS "1890s",
       max(pct_filled) FILTER (WHERE decade = '1900') AS "1900s",
       max(pct_filled) FILTER (WHERE decade = '1910') AS "1910s",
       max(pct_filled) FILTER (WHERE decade = '1920') AS "1920s",
       max(pct_filled) FILTER (WHERE decade = '1930') AS "1930s",
       max(pct_filled) FILTER (WHERE decade = '1940') AS "1940s",
       max(pct_filled) FILTER (WHERE decade = 'unknown') AS unknown,
       max(pct_filled) - min(pct_filled) FILTER (WHERE decade <> 'unknown') AS spread
FROM _drift_fill
GROUP BY field
ORDER BY spread DESC NULLS LAST, field;

\echo '== 2. Fields whose fill rate jumps >= 40 points between adjacent decades =='
SELECT a.field, a.decade AS from_decade, a.pct_filled AS from_pct,
       b.decade AS to_decade, b.pct_filled AS to_pct
FROM _drift_fill a
JOIN _drift_fill b ON b.field = a.field AND b.decade::int = a.decade::int + 10
WHERE a.decade <> 'unknown' AND b.decade <> 'unknown'
  AND abs(a.pct_filled - b.pct_filled) >= 40
ORDER BY a.field, a.decade;

\echo '== 3. Distinct values of low-cardinality fields per decade (lang, char_qualifier, educ, method, format) =='
SELECT coalesce((yr / 10 * 10)::text, 'unknown') AS decade,
       count(DISTINCT lang) AS lang_values,
       count(DISTINCT char_qualifier) AS char_values,
       count(DISTINCT topic) AS topic_values,
       count(DISTINCT educ) AS educ_values,
       count(DISTINCT method) AS method_values,
       count(DISTINCT format) AS format_values
FROM _drift_base GROUP BY 1 ORDER BY 1;

\echo '== 4. Section header shapes (how often a lang/topic is folded into the section text) =='
SELECT coalesce((yr / 10 * 10)::text, 'unknown') AS decade,
       count(*) FILTER (WHERE section ~* 'periodical') AS section_periodical,
       count(*) FILTER (WHERE section ~* 'bilingual|polyglot|and english|/') AS section_multi_lang_like,
       count(*) FILTER (WHERE section ~* 'concluded') AS section_concluded,
       count(*) FILTER (WHERE nullif(btrim(section), '') IS NULL) AS section_empty
FROM _drift_base GROUP BY 1 ORDER BY 1;
