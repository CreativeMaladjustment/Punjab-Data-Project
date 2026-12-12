# Multi-pass extraction design (Issue #166)

Evaluates structured pre-passes for complex Punjab catalogue layouts
(see [Issue #166](https://github.com/CreativeMaladjustment/Punjab-Data-Project/issues/166)
and [pipeline/schema.md](pipeline/schema.md)).

## Motivation
Currently, `extract_with_llm.py` and `extract_with_gemini.py` run a single
vision-to-JSON pass per page. As noted in [pipeline/schema.md](pipeline/schema.md),
earlier quarters print entries as **paragraphs** while later quarters print
entries as **multi-column tables** (sometimes spanning across a **two-page
gutter**). When a table page drops a row or shifts columns, there is no
independent structural count to catch it automatically.

## Proposed passes

### Pass 1 — Layout classification (`paragraph` vs. `table` vs. `mixed`)
- Lightweight classification (`layout_kind`: `paragraph`, `table`, `mixed`, `front_matter`, `blank`).
- Routes `paragraph` and `table` pages to layout-specific prompt hints without
  changing the output schema.

### Pass 2 — Table structure pre-pass (columns & record count)
- On `table` pages, ask the vision model *only* for:
  - `column_count` and column headers
  - `row_count` (count of data rows on the page, excluding section/column headers)
  - `spans_gutter` (`true` if the table visibly continues across a two-page gutter)
- **Validation gate:** compare `row_count` against `len(entries)` from the
  text-extraction pass. A mismatch (`abs(row_count - len(entries)) > 0`) flags
  the page for QC review or automatic retry with the expected count injected
  into the prompt.

### Pass 3 — Two-page gutter handling
- When `spans_gutter = true` (or consecutive pages in the same `pcloud_fileid`
  carry half-tables, e.g. left page has columns 1–4 and right page has columns
  5–8), pass the facing page image alongside the target page (or crop/deskew
  the gutter margin) so column alignment is preserved.

## Prototype
See [scripts/eval_multipass_layout.py](scripts/eval_multipass_layout.py) for a
non-destructive, read-only prototype that runs Pass 1 + Pass 2 on a sample of
pages and compares `row_count` against the stored canonical `entry_count`.
