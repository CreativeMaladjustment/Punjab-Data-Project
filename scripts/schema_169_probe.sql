-- Read-only, aggregate-only probe for issue #169:
--   1. How often (reg, serial) are populated for cross-extraction matching
--   2. How many canonical entries show periodical/issue clues
--   3. How often printer / publisher / author roles overlap
-- Safe on the free tier (aggregate counts only, no row dumps).

\echo '== 1. Record identifier coverage (catalogue_entries_canonical) =='
SELECT
    count(*) AS total_entries,
    count(DISTINCT page_id) AS total_pages,
    count(*) FILTER (WHERE nullif(trim(reg), '') IS NOT NULL) AS has_reg,
    count(*) FILTER (WHERE serial IS NOT NULL) AS has_serial,
    count(*) FILTER (WHERE nullif(trim(reg), '') IS NOT NULL AND serial IS NOT NULL) AS has_both
FROM catalogue_entries_canonical;

\echo '== 2. Periodical / issue clues (counts only) =='
SELECT
    count(*) FILTER (
        WHERE section ~* '(periodical|newspaper|journal|magazine|gazette)'
    ) AS section_periodical,
    count(*) FILTER (
        WHERE title ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly|gazette|journal|magazine|akhbar|risala)\M'
           OR edition ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly)\M'
           OR notes ~* '\m(vol\.?|no\.?|part|issue|periodical|monthly|weekly|quarterly)\M'
    ) AS text_issue_clues,
    count(*) FILTER (
        WHERE title ~* '^\s*(ditto\.?|do\.?|-+do-+)\s*$'
    ) AS title_is_ditto
FROM catalogue_entries_canonical;

\echo '== 3. Role overlap clues (printer / publisher / author) =='
SELECT
    count(*) FILTER (
        WHERE nullif(trim(printer), '') IS NOT NULL
          AND nullif(trim(publisher), '') IS NOT NULL
          AND lower(trim(printer)) = lower(trim(publisher))
    ) AS same_printer_and_publisher,
    count(*) FILTER (
        WHERE publisher ~* '^\s*author\s*$'
    ) AS publisher_is_author,
    count(*) FILTER (
        WHERE publisher ~* '(bookseller|book-seller|book seller)'
           OR notes ~* '(bookseller|book-seller|book seller)'
    ) AS bookseller_mentioned,
    count(*) FILTER (
        WHERE author ~* '\((tr\.|trans\.|translator|ed\.|editor|comp\.|compiler)'
    ) AS author_has_role_note
FROM catalogue_entries_canonical;

\echo '== 4. Distinct normalized publisher names that also appear as printer =='
WITH pubs AS (
    SELECT DISTINCT lower(trim(publisher)) AS name
    FROM catalogue_entries_canonical
    WHERE nullif(trim(publisher), '') IS NOT NULL
),
prns AS (
    SELECT DISTINCT lower(trim(printer)) AS name
    FROM catalogue_entries_canonical
    WHERE nullif(trim(printer), '') IS NOT NULL
)
SELECT
    (SELECT count(*) FROM pubs) AS distinct_publishers,
    (SELECT count(*) FROM prns) AS distinct_printers,
    count(*) AS overlap_names
FROM pubs
JOIN prns USING (name);
