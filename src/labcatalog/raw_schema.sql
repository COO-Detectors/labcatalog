-- Raw header DB (separate from the catalog DB). Every card of every HDU, verbatim, keyed by
-- content_id. Cards are an ordered JSON list so duplicates and order survive:
--   [[keyword, vtype, value, comment], ...]   vtype: bool|int|float|str|complex|undef|commentary
CREATE TABLE IF NOT EXISTS extraction (
    content_id   TEXT PRIMARY KEY,
    extracted_at TEXT NOT NULL,
    extractor    TEXT NOT NULL,     -- extractor version, to re-run when it changes
    n_hdus       INTEGER,
    error        TEXT               -- NULL on success
);

CREATE TABLE IF NOT EXISTS hdu (
    content_id TEXT NOT NULL,
    hdu_index  INTEGER NOT NULL,
    kind       TEXT NOT NULL,       -- primary | image | compimage | bintable | table | other
    extname    TEXT,
    extver     INTEGER,
    n_cards    INTEGER NOT NULL,
    cards_json TEXT NOT NULL,
    PRIMARY KEY (content_id, hdu_index)
) WITHOUT ROWID;
