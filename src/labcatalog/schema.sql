-- Identity is content_id ("sha256:<hex>"). Paths and locations are separate from content.
CREATE TABLE IF NOT EXISTS file_content (
    content_id   TEXT PRIMARY KEY,
    size         INTEGER,
    extracted_at TEXT,
    profile      TEXT,
    attrs_json   TEXT          -- normalized attributes; raw headers go in a separate DB later
);

-- One row per (source, rel_path). content_id is NULL while the hash is pending.
CREATE TABLE IF NOT EXISTS file_path (
    source_id   TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    content_id  TEXT REFERENCES file_content(content_id),
    size        INTEGER,
    mtime       REAL,
    profile     TEXT,
    fields_json TEXT,          -- values parsed from the filename
    status      TEXT NOT NULL DEFAULT 'indexed',  -- indexed | pending_hash | unmatched
    PRIMARY KEY (source_id, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_file_path_content ON file_path(content_id);
CREATE INDEX IF NOT EXISTS idx_file_path_status  ON file_path(status);

CREATE TABLE IF NOT EXISTS location (
    content_id  TEXT NOT NULL,
    source_id   TEXT NOT NULL,
    uri         TEXT,
    verified_at TEXT,
    PRIMARY KEY (content_id, source_id)
);

CREATE TABLE IF NOT EXISTS exposure (
    exposure_key TEXT NOT NULL,   -- run-scoped key from the profile's exposure_key
    run_key      TEXT NOT NULL,
    profile      TEXT,
    fields_json  TEXT,
    PRIMARY KEY (run_key, exposure_key)
);
