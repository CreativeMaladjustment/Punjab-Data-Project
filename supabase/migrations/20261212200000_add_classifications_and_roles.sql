-- Migration 2 for issue #169: Periodicals/books classification and entities/roles.
--
-- Keeps catalogue_entries verbatim per D-001 and derives:
--   1. canonical_entry_classifications: publication_kind ('book',
--      'periodical_issue', 'monograph', 'unknown') and series_key, keyed by
--      record_uid (no ON DELETE CASCADE to catalogue_entries_canonical so
--      sync_canonical_entries() DELETE+INSERT does not wipe LLM overrides).
--   2. entities + entry_roles: unifies printers, publishers, booksellers,
--      authors, translators, editors, and compilers across field_value_map.
--
-- No full-table backfill inside the migration (to stay well under Supabase's
-- ~2-minute statement timeout); run scripts/backfill_migration2.sql via the
-- "Backfill classifications and roles" workflow after merging.

create table if not exists canonical_entry_classifications (
    record_uid uuid primary key,
    page_id bigint not null references pages (id) on delete cascade,
    publication_kind text not null check (publication_kind in ('book', 'periodical_issue', 'monograph', 'unknown')),
    series_key text,
    classification_basis text not null,
    updated_at timestamptz not null default now()
);

create index if not exists canonical_entry_classifications_page_idx
    on canonical_entry_classifications (page_id);
create index if not exists canonical_entry_classifications_kind_idx
    on canonical_entry_classifications (publication_kind);

create table if not exists entities (
    id bigint generated always as identity primary key,
    norm_key text not null unique,
    canonical_name text not null,
    primary_city text,
    created_at timestamptz not null default now()
);

create table if not exists entry_roles (
    id bigint generated always as identity primary key,
    record_uid uuid not null,
    page_id bigint not null references pages (id) on delete cascade,
    entity_id bigint references entities (id) on delete set null,
    role text not null check (role in (
        'printer', 'publisher', 'bookseller', 'author',
        'translator', 'editor', 'compiler', 'self_published'
    )),
    raw_value text not null,
    city text,
    quarter text,
    unique (record_uid, role, raw_value)
);

create index if not exists entry_roles_page_idx on entry_roles (page_id);
create index if not exists entry_roles_entity_idx on entry_roles (entity_id);
create index if not exists entry_roles_role_city_idx on entry_roles (role, city);


-- Deterministic first-pass classification for canonical entries.
-- Preserves any rows whose classification_basis = 'llm' or 'human'.
create or replace function classify_canonical_entries(p_page_id bigint DEFAULT NULL)
returns void as $$
BEGIN
    DELETE FROM canonical_entry_classifications c
    WHERE (p_page_id IS NULL OR c.page_id = p_page_id)
      AND c.classification_basis NOT IN ('llm', 'human');

    WITH scoped AS (
        SELECT
            cec.record_uid,
            cec.page_id,
            cec.lang,
            cec.section,
            cec.title,
            cec.edition,
            cec.notes,
            count(*) OVER (
                PARTITION BY cec.page_id, normalize_value_key(cec.title)
            ) AS same_title_on_page
        FROM catalogue_entries_canonical cec
        WHERE cec.record_uid IS NOT NULL
          AND (p_page_id IS NULL OR cec.page_id = p_page_id)
    ),
    classified AS (
        SELECT
            s.record_uid,
            s.page_id,
            CASE
                WHEN s.section ~* '(periodical|newspaper|journal|magazine|gazette)' THEN 'periodical_issue'
                WHEN s.title ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly|gazette|journal|magazine|akhbar|risala)\M'
                  OR s.edition ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly)\M'
                  OR s.notes ~* '\m(vol\.?|no\.?|part|issue|periodical|monthly|weekly|quarterly)\M'
                    THEN 'periodical_issue'
                WHEN nullif(btrim(s.title), '') IS NOT NULL AND s.same_title_on_page > 1
                    THEN 'periodical_issue'
                ELSE 'book'
            END AS publication_kind,
            CASE
                WHEN s.section ~* '(periodical|newspaper|journal|magazine|gazette)' THEN 'section_header'
                WHEN s.title ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly|gazette|journal|magazine|akhbar|risala)\M'
                  OR s.edition ~* '\m(vol\.?|no\.?|part|issue|monthly|weekly|quarterly)\M'
                  OR s.notes ~* '\m(vol\.?|no\.?|part|issue|periodical|monthly|weekly|quarterly)\M'
                    THEN 'issue_marker'
                WHEN nullif(btrim(s.title), '') IS NOT NULL AND s.same_title_on_page > 1
                    THEN 'repeated_title'
                ELSE 'default_book'
            END AS classification_basis,
            s.lang,
            s.title
        FROM scoped s
    )
    INSERT INTO canonical_entry_classifications (
        record_uid, page_id, publication_kind, series_key, classification_basis
    )
    SELECT
        c.record_uid,
        c.page_id,
        c.publication_kind,
        CASE
            WHEN c.publication_kind = 'periodical_issue' THEN
                coalesce(normalize_value_key(c.lang), '') || ':' ||
                coalesce(normalize_value_key(
                    regexp_replace(coalesce(c.title, ''), '\s*\m(vol\.?|no\.?|part|issue)\M.*$', '', 'i')
                ), '')
            ELSE NULL
        END AS series_key,
        c.classification_basis
    FROM classified c
    ON CONFLICT (record_uid) DO NOTHING;
END;
$$ LANGUAGE plpgsql;


-- Extract entities and per-entry roles from canonical printer, publisher, and author.
create or replace function populate_entry_roles(p_page_id bigint DEFAULT NULL)
returns void as $$
BEGIN
    DELETE FROM entry_roles er
    WHERE (p_page_id IS NULL OR er.page_id = p_page_id);

    -- 1. Ensure entities exist for all non-empty printer/publisher/author names.
    WITH raw_names AS (
        SELECT
            coalesce(mr.canonical_value, cec.printer) AS name,
            coalesce(mpc.canonical_value, cec.pcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mr  ON mr.field  = 'printer' AND mr.raw_value  = cec.printer
        LEFT JOIN field_value_map mpc ON mpc.field = 'pcity'   AND mpc.raw_value = cec.pcity
        WHERE cec.record_uid IS NOT NULL
          AND (p_page_id IS NULL OR cec.page_id = p_page_id)
          AND nullif(btrim(cec.printer), '') IS NOT NULL
        UNION ALL
        SELECT
            coalesce(mp.canonical_value, cec.publisher) AS name,
            coalesce(mc.canonical_value, cec.pubcity) AS city
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mp ON mp.field = 'publisher' AND mp.raw_value = cec.publisher
        LEFT JOIN field_value_map mc ON mc.field = 'pubcity'   AND mc.raw_value = cec.pubcity
        WHERE cec.record_uid IS NOT NULL
          AND (p_page_id IS NULL OR cec.page_id = p_page_id)
          AND nullif(btrim(cec.publisher), '') IS NOT NULL
          AND cec.publisher !~* '^\s*author\s*$'
        UNION ALL
        SELECT
            btrim(regexp_replace(cec.author, '\s*\([^)]*\)\s*$', '')) AS name,
            NULL::text AS city
        FROM catalogue_entries_canonical cec
        WHERE cec.record_uid IS NOT NULL
          AND (p_page_id IS NULL OR cec.page_id = p_page_id)
          AND nullif(btrim(cec.author), '') IS NOT NULL
    ),
    keyed AS (
        SELECT
            normalize_value_key(name) AS norm_key,
            name,
            city
        FROM raw_names
        WHERE nullif(normalize_value_key(name), '') IS NOT NULL
    ),
    deduped AS (
        SELECT DISTINCT ON (norm_key)
            norm_key,
            name AS canonical_name,
            nullif(btrim(city), '') AS primary_city
        FROM keyed
        ORDER BY norm_key, (city IS NOT NULL) DESC, length(name) DESC
    )
    INSERT INTO entities (norm_key, canonical_name, primary_city)
    SELECT norm_key, canonical_name, primary_city
    FROM deduped
    ON CONFLICT (norm_key) DO NOTHING;

    -- 2. Populate entry_roles for printer, publisher / self_published / bookseller, and author / translator / editor / compiler.
    WITH base AS (
        SELECT
            cec.record_uid,
            cec.page_id,
            cec.quarter,
            cec.printer,
            coalesce(mr.canonical_value, cec.printer) AS printer_canon,
            coalesce(mpc.canonical_value, cec.pcity) AS printer_city,
            cec.publisher,
            coalesce(mp.canonical_value, cec.publisher) AS publisher_canon,
            coalesce(mc.canonical_value, cec.pubcity) AS publisher_city,
            cec.author,
            btrim(regexp_replace(coalesce(cec.author, ''), '\s*\([^)]*\)\s*$', '')) AS author_clean
        FROM catalogue_entries_canonical cec
        LEFT JOIN field_value_map mr  ON mr.field  = 'printer'   AND mr.raw_value  = cec.printer
        LEFT JOIN field_value_map mpc ON mpc.field = 'pcity'     AND mpc.raw_value = cec.pcity
        LEFT JOIN field_value_map mp  ON mp.field  = 'publisher' AND mp.raw_value  = cec.publisher
        LEFT JOIN field_value_map mc  ON mc.field  = 'pubcity'   AND mc.raw_value  = cec.pubcity
        WHERE cec.record_uid IS NOT NULL
          AND (p_page_id IS NULL OR cec.page_id = p_page_id)
    ),
    role_rows AS (
        -- Printer
        SELECT
            b.record_uid, b.page_id, 'printer'::text AS role,
            b.printer AS raw_value,
            normalize_value_key(b.printer_canon) AS norm_key,
            nullif(btrim(b.printer_city), '') AS city,
            b.quarter
        FROM base b
        WHERE nullif(btrim(b.printer), '') IS NOT NULL

        UNION ALL
        -- Self-published ("Author" in publisher column)
        SELECT
            b.record_uid, b.page_id, 'self_published'::text AS role,
            b.publisher AS raw_value,
            normalize_value_key(b.author_clean) AS norm_key,
            nullif(btrim(b.publisher_city), '') AS city,
            b.quarter
        FROM base b
        WHERE b.publisher ~* '^\s*author\s*$'

        UNION ALL
        -- Publisher (excluding bare "Author")
        SELECT
            b.record_uid, b.page_id, 'publisher'::text AS role,
            b.publisher AS raw_value,
            normalize_value_key(b.publisher_canon) AS norm_key,
            nullif(btrim(b.publisher_city), '') AS city,
            b.quarter
        FROM base b
        WHERE nullif(btrim(b.publisher), '') IS NOT NULL
          AND b.publisher !~* '^\s*author\s*$'

        UNION ALL
        -- Bookseller (when explicitly noted in publisher)
        SELECT
            b.record_uid, b.page_id, 'bookseller'::text AS role,
            b.publisher AS raw_value,
            normalize_value_key(b.publisher_canon) AS norm_key,
            nullif(btrim(b.publisher_city), '') AS city,
            b.quarter
        FROM base b
        WHERE b.publisher ~* '(bookseller|book-seller|book seller)'

        UNION ALL
        -- Author / Translator / Editor / Compiler
        SELECT
            b.record_uid, b.page_id,
            CASE
                WHEN b.author ~* '\((tr\.|trans\.|translator)' THEN 'translator'
                WHEN b.author ~* '\((ed\.|editor)'             THEN 'editor'
                WHEN b.author ~* '\((comp\.|compiler)'         THEN 'compiler'
                ELSE 'author'
            END AS role,
            b.author AS raw_value,
            normalize_value_key(b.author_clean) AS norm_key,
            NULL::text AS city,
            b.quarter
        FROM base b
        WHERE nullif(btrim(b.author), '') IS NOT NULL
    )
    INSERT INTO entry_roles (record_uid, page_id, entity_id, role, raw_value, city, quarter)
    SELECT
        r.record_uid,
        r.page_id,
        e.id,
        r.role,
        r.raw_value,
        r.city,
        r.quarter
    FROM role_rows r
    LEFT JOIN entities e ON e.norm_key = r.norm_key
    ON CONFLICT (record_uid, role, raw_value) DO NOTHING;
END;
$$ LANGUAGE plpgsql;


-- Wire incremental classification + role extraction into sync_canonical_entries().
create or replace function sync_canonical_entries(p_page_id bigint DEFAULT NULL)
returns void as $$
BEGIN
    UPDATE page_extractions_canonical pec
    SET entry_count = (SELECT COUNT(*) FROM catalogue_entries ce WHERE ce.extraction_id = pec.extraction_id)
    WHERE pec.extraction_id IS NOT NULL
      AND (p_page_id IS NULL OR pec.page_id = p_page_id);

    DELETE FROM catalogue_entries_canonical cec
    WHERE (p_page_id IS NULL OR cec.page_id = p_page_id);

    INSERT INTO catalogue_entries_canonical (
        page_id, entry_index, record_uid, source_extraction_id, model_tag, priority,
        quarter, pdf_page, printed_page, section, lang, char_qualifier, topic,
        serial, reg, copies, printer_verbatim, printer, pcity, author, title,
        title_native, gloss, pp_verbatim, publisher, pubcity, date, price,
        edition, format, method, educ, copyright, notes, marks, flags,
        source_folder, source_pdf
    )
    SELECT
        pec.page_id, ce.entry_index, ce.record_uid, pec.extraction_id, pec.model_tag, pec.priority,
        ce.quarter, ce.pdf_page, ce.printed_page, ce.section, ce.lang, ce.char_qualifier, ce.topic,
        ce.serial, ce.reg, ce.copies, ce.printer_verbatim, ce.printer, ce.pcity, ce.author, ce.title,
        ce.title_native, ce.gloss, ce.pp_verbatim, ce.publisher, ce.pubcity, ce.date, ce.price,
        ce.edition, ce.format, ce.method, ce.educ, ce.copyright, ce.notes, ce.marks, ce.flags,
        ce.source_folder, ce.source_pdf
    FROM page_extractions_canonical pec
    JOIN catalogue_entries ce ON ce.extraction_id = pec.extraction_id
    WHERE (p_page_id IS NULL OR pec.page_id = p_page_id);

    PERFORM map_new_field_values(p_page_id);
    PERFORM apply_catalogue_dates(p_page_id);
    PERFORM infer_catalogue_dates(p_page_id);
    PERFORM classify_canonical_entries(p_page_id);
    PERFORM populate_entry_roles(p_page_id);
END;
$$ LANGUAGE plpgsql;
