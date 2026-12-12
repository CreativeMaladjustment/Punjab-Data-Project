# Schema audit — Davis microfiche spreadsheets vs. our extraction schema (issue #168)

Status: **first pass, spreadsheet side done; corpus side needs one workflow run; several
points need Prof. Davis.** Only aggregate findings are recorded here — the spreadsheet itself
(`Punjabi_Books_20240401b.xlsx`) is not committed and no row data is reproduced.

## 1. What the spreadsheet is

One workbook, four sheets, one per decade: `1910`, `1920`, `1930`, `1940`
(320 / 683 / 54 / 112 = **1,169 records**). Plain values only (no formulas, comments, merged or
hidden cells). It is a *sample slice* of the catalogue, not the whole 1867–1942 run, so it is
useful for cross-validation (D-002, D-006) and for a field comparison, not as a gold set.

## 2. Column layout per sheet (the drift)

| Sheet | Columns |
|---|---|
| 1910 | Lang, Char, Topic, Printer, City, Copies, **Serial, Registr**, Vol, #, Pg, Pp, Author, Publisher, City, Educ, **Housekeeping**, *(unlabeled)* |
| 1920 | Lang, Char, Topic, Printer, City, Copies, **Register**, Vol, #, Pg, Pp, Author, Publisher, City, Educ, **Housekeeping**, *(unlabeled)* |
| 1930 | Lang, Char, Topic, Printer, City, Copies, **Register**, Vol, #, Pg, Pp, Author, Publisher, City, Educ, **Note** |
| 1940 | same as 1930 |

So his own field set changes between decades even though it looks uniform.

## 3. Field-by-field mapping

| Davis column | Our field(s) | Notes |
|---|---|---|
| Lang | `lang` | **Not equivalent.** Folds in publication type and bilingual cases ("Periodicals Urdu", "Bilingual (Arabic Urdu)"…): 22 distinct values in 1910, 37 in 1920, 2 in 1930, 3 in 1940. We split language from section/topic. Related to #169. |
| Char | `char_qualifier` | Davis: Persian/Arabic/Hindi/Gurmukhi; ours: "Persian character" style. Needs a value map. |
| Topic | `topic` | Label drift between sheets: "Science (Mathematical)" / "Science Mathematical" / "Science Mathematical and Mechanical", a typo variant of "Natural and Other", "History & Geography" vs "History and Geography". Our `field_value_map` already handles this class of problem. |
| Printer | `printer` (`printer_verbatim`) | |
| City (1st) | `pcity` | |
| Copies | `copies` | |
| Serial (1910 only) | `serial` | running counter, +1 on 248 of 319 steps, 24 resets |
| Registr (1910) / Register (1920+) | `reg` | **1910:** genuine registration numbers (6 are "?", 7 non-numeric). **1920+:** "Register" behaves like a running serial (mostly +1 steps), so the true registration number is absent. See Q2. |
| Vol, # | *(none)* | One value pair per sheet-block (e.g. 1910: Vol 2 / # 353 or 354). Meaning unknown — looks like a location in his microfiche/volume run. Our nearest equivalent is provenance (`source_pdf`, `pdf_page`, `quarter`). See Q1. |
| Pg | `printed_page` | **Swapped in 1940.** |
| Pp | `pp_verbatim` | **Swapped in 1940.** In 1910/1920/1930, Pg = page of the register (≤ 43 / 79 / 4) and Pp = book pagination (max 2600/960/752). In 1940 Pg = book pagination (median 144) and Pp = register page (≤ 7). |
| Author | `author` | |
| Publisher | `publisher` | "Author"/"Compiler" convention matches ours. |
| City (2nd) | `pubcity` | |
| Educ | `educ` | values Y / y / Juv (ours: "Y") |
| Housekeeping (1910, 1920) / Note (1930, 1940) | `title` + `gloss` | short English title/description. Renamed between 1920 and 1930. |
| *(unlabeled)* | `notes` | 3 cells in 1910, 26 in 1920, ad-hoc annotations ("Science?", "Quran", "Vol. 1"). |
| markers `?`, `NA`, `Gap` | `flags` | 18 / 22 / 14 cells; ours uses structured flags instead of in-cell markers. |

**In our schema but not in his sheets:** `quarter`, `section`, `title` (romanized verbatim) vs
`title_native`, `date` (+ derived `date_*`), `price`, `edition`, `format`, `method`,
`copyright`, `marks`, `flags`, `printer_verbatim`, provenance (`source_folder`, `source_pdf`,
`pdf_page`). Notably his sheets carry **no date and no price**, so they cannot validate those.

## 4. Transitional vs. final fields (proposal — Davis/owner to confirm)

* **Final analytical:** `lang`, `char_qualifier`, `topic`, `serial`, `reg`, `copies`,
  `printer`, `pcity`, `author`, `title` (+ `title_en`), `gloss`, `publisher`, `pubcity`,
  `date_start/end/iso/precision` (parsed), `price`, `edition`, `format`, `method`, `educ`,
  `copyright`, `notes`, pagination (`printed_page`; `pp_verbatim` → numeric page count).
* **Transitional / working (keep for audit, not for analysis):** `printer_verbatim`,
  `date` (verbatim text; superseded by parsed `date_*`), `title_native`, `flags`, `marks`,
  `section` (source of lang/topic), `model_tag`/`priority`/`source_extraction_id`,
  `reprocess_*`, raw OCR text.
* **Provenance:** `source_folder`, `source_pdf`, `pdf_page`, `quarter`, `page_id`.
* **Davis-only / unresolved:** `Vol`, `#`, the unlabeled column, `Housekeeping`/`Note`
  (maybe the basis of a `title_en` cross-check).

## 5. Findings for the existing Davis diff (`pipeline/validate.py`)

It assumes the 1910 layout (cols 0–16). On the 1920–1940 sheets, `Register` lands in the
`Serial` slot and everything after shifts by one, and in 1940 `Pg`/`Pp` are swapped. Before it is
used beyond 1910 it needs per-sheet column maps (header-name driven, not positional) and the
1940 swap. Not changed in this PR.

## 6. Corpus-side drift (our data)

Run the **Schema drift probe** workflow (`.github/workflows/schema-drift-probe.yml`,
`scripts/schema_drift_probe.sql`; read-only, aggregates only). It reports, per decade:
entries/pages/PDFs; fill rate of every canonical field (sorted by how much it varies);
fields jumping ≥ 40 points between adjacent decades; distinct-value counts for lang / char /
topic / educ / method / format; and how often section headers fold in periodical / bilingual
wording. Paste the summary into #168 to complete task 2 (does the field set change across
periods?).

### 6.1 Results of the first run (about 60,000 canonical entries, 1860s–1940s)

* **Fill rates are low in every decade** (most fields 20–50%; `section` empty on ~65–70% of
  entries; `lang` ~26% in the 1920s). That points at header context not being carried across
  pages (an extraction gap, cf. #166), not at the catalogue dropping columns.
* **Fill rises steadily with the decade** (date 15% → 72%, copies 14% → 52%, format 5% → 48%
  from the 1860s to the 1940s), consistent with the move from paragraph to table layouts.
* **`reg` collapses in the 1920s** (6–9% in the 1870s–1900s, 0.7% in the 1920s, ~3% after),
  matching the spreadsheet, where "Register" from 1920 is really a running serial.
* **`method` falls** from 15–20% (1870s–1900s) to ~8% from the 1910s.
* **Value messiness peaks in the 1910s–1930s**: 264 distinct `lang` values in the 1910s, and
  over 1,000 distinct `format` values per decade — candidates for `field_value_map`.
* **Periodical/bilingual wording in section headers** is concentrated in the 1910s–1930s
  (511 / 478 / 305 periodical headers) — relevant to #169.
* **Bad years**: a handful of entries land in 1340, 1350, 1690, 1980 and 5410 (likely Hijri
  years or OCR errors in `quarter`/date). The probe now leaves decades under `min_entries`
  (default 100) out of the fill-rate tables so they do not dominate the spread.

## 7. Questions for Prof. Davis

1. What do **Vol** and **#** mean (microfiche reel/frame? volume of what?) and do they repeat
   per block by design?
2. From 1920, is **Register** a serial or a registration number? Was the registration number
   dropped, or kept elsewhere?
3. Is the **1940 Pg/Pp swap** intentional, or a data-entry slip to correct?
4. What goes in the **unlabeled** last column, and why does it disappear after 1920?
5. **Housekeeping** vs **Note**: same thing, or different?
6. Meaning of **Gap**, **NA**, **?** markers.
7. Was **Lang** meant to double as publication type (periodical/bilingual)? Which of these
   should map to a separate field (#169)?
8. Which sheets are final and which are working copies? ("20240401b" suggests a revision.)
