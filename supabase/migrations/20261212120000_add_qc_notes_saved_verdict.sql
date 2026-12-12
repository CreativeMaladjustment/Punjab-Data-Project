-- Adds a third QC verdict, 'notes_saved': a reviewer records a note on an
-- extraction without finishing the review (half-done). Unlike 'approved' or
-- 'needs_reprocessing' it never resets the extraction, and the QC "needs
-- review" queue still treats the extraction as unreviewed (see queries.py).
alter table qc_reviews drop constraint qc_reviews_verdict_check;
alter table qc_reviews
    add constraint qc_reviews_verdict_check
    check (verdict in ('approved', 'needs_reprocessing', 'notes_saved'));
