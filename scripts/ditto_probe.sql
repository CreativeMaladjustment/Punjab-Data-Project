-- Read-only, aggregate-only probe for issue #164: how detectable are ditto
-- records in the canonical layer? Returns a handful of count rows -- no
-- row dumps. Safe on the free tier (one pass over catalogue_entries_canonical).

\echo '== overall =='
SELECT count(*) AS entries, count(DISTINCT page_id) AS pages
FROM catalogue_entries_canonical;

\echo '== entries whose printer_verbatim still shows a ditto mark =='
SELECT count(*) AS entries, count(DISTINCT page_id) AS pages
FROM catalogue_entries_canonical
WHERE printer_verbatim ~* '(ditto|(^|[ ,])do\.?($|[ ,])|-do-)';

\echo '== entries with an UNRESOLVED ditto left in a resolved field =='
SELECT f.field, count(*) AS entries, count(DISTINCT c.page_id) AS pages
FROM catalogue_entries_canonical c
CROSS JOIN LATERAL (VALUES
    ('author', c.author), ('printer', c.printer), ('pcity', c.pcity),
    ('publisher', c.publisher), ('pubcity', c.pubcity),
    ('title', c.title), ('date', c.date)
) AS f(field, val)
WHERE f.val ~* '^\s*(ditto\.?|do\.?|-do-)\s*$'
GROUP BY f.field
ORDER BY entries DESC;

\echo '== first-on-page entries carrying a ditto printer_verbatim =='
SELECT count(*) AS entries, count(DISTINCT page_id) AS pages
FROM catalogue_entries_canonical
WHERE entry_index = 0
  AND printer_verbatim ~* '(ditto|(^|[ ,])do\.?($|[ ,])|-do-)';

\echo '== top 10 distinct ditto spellings in printer_verbatim (prefix only) =='
SELECT lower(left(printer_verbatim, 12)) AS starts_with, count(*) AS n
FROM catalogue_entries_canonical
WHERE printer_verbatim ~* '(ditto|(^|[ ,])do\.?($|[ ,])|-do-)'
GROUP BY 1
ORDER BY n DESC
LIMIT 10;
