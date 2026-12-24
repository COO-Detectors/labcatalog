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

-- Small tables a profile declares (`tables:`), one row per table HDU. Compact JSON:
--   {"key": col, "label": col|null, "columns": [...], "rows": [[key, label, v1, v2, ...], ...]}
-- Columns are read by name; values are plain JSON (NaN -> null).
-- Stored once per distinct table (table_blob, keyed by a hash of data_json): the same
-- controller table repeats per amplifier and across every file of an exposure, often of a run.
CREATE TABLE IF NOT EXISTS table_blob (
    blob_hash TEXT PRIMARY KEY,         -- sha256 hex of data_json
    data_json TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS table_data (
    content_id TEXT NOT NULL,
    hdu_index  INTEGER NOT NULL,
    extname    TEXT NOT NULL,
    n_rows     INTEGER NOT NULL,
    blob_hash  TEXT NOT NULL REFERENCES table_blob(blob_hash),
    PRIMARY KEY (content_id, hdu_index)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_table_data_blob ON table_data(blob_hash);

-- Which table specs have been read for a content, so a new or changed spec re-reads only tables.
CREATE TABLE IF NOT EXISTS table_extraction (
    content_id   TEXT PRIMARY KEY,
    spec_hash    TEXT NOT NULL,     -- hash of the declared specs used
    extractor    TEXT NOT NULL,     -- reader name:tables_version
    extracted_at TEXT NOT NULL,
    n_tables     INTEGER,
    error        TEXT               -- NULL on success
);

-- Parsed sidecars (profile `sidecars:`), one row per (content, form). form (column `parser`) =
-- the parser name, plus "~<hash>" of the declaration's drop list, or "~all" (drop: all: no data,
-- tag 'none'). data_json is the parser's output minus dropped paths; tag = "<plugin>:<version>"
-- of the parser, so a new parser version re-parses. Forms no catalog link uses are pruned.
CREATE TABLE IF NOT EXISTS sidecar (
    content_id TEXT NOT NULL,
    parser     TEXT NOT NULL,
    tag        TEXT NOT NULL,
    parsed_at  TEXT NOT NULL,
    data_json  TEXT,                -- NULL when the parser failed
    error      TEXT,
    PRIMARY KEY (content_id, parser)
) WITHOUT ROWID;
