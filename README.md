# labcatalog (skeleton)

Metadata catalog for lab detector test data. FITS first, storage- and instrument-agnostic.

## Layout

- `sources.example.yml`: deployment-level. Where files live (posix, annex, later s3) and how they are identified.
- `profiles/*.yml`: how to interpret files (filename patterns, grouping, sidecars). Profiles compose with `extends`
  and only ever see repo-relative paths.
- `src/labcatalog/identity.py`: `content_id = "sha256:<hex>"`, annex key parsing.
- `src/labcatalog/backends/`: `Backend` interface (`enumerate`, `content_id`, `open`) with posix and annex.
- `src/labcatalog/schema.sql`: `file_content` (one row per hash), `file_path`, `location`, `exposure`.
- `src/labcatalog/scan.py`, `cli.py`: bind a source to profiles and write rows.
- `src/labcatalog/extract.py`: headers-only extraction of every card of every HDU into a separate
  raw-header DB (`raw_schema.sql`), keyed by content_id; hashes content that has no ID yet.
- `src/labcatalog/discover.py`: attribute registry per profile and HDU scope (type, unit guess,
  presence, cardinality, min/max, constant/per_run/per_file/per_hdu, duplicates, aliases, relations to
  filename fields) and a commented draft profile for human review.

## Try it

```
pip install -e '.[dev]'
pytest
labcatalog scan --sources sources.example.yml --profiles profiles --db catalog.db
labcatalog extract --sources sources.yml --profiles profiles --db catalog.db --raw-db raw.db --scan
labcatalog discover --db catalog.db --raw-db raw.db --profiles profiles --out discovered/
```

Zero-config: `--root DIR` instead of `--sources` treats one directory as a source (git-annex is detected).
`discover` prints an inventory and writes `<profile>.registry.yml` (full registry, also stored in the
`attribute` table) and `<profile>.draft.yml` (proposals: canonical candidates, typed fields, constants).
Files no profile matched are discovered as `_unprofiled`.

## Not built yet

Sidecar parsing, background hasher, exposure/run grouping rows,
annotations, Datasette config generation, Tiled adapter. The `stable_keys` and `independent_variable`
entries in `dtu_ptc_v0.yml` are placeholders until `metadata.yml` and real headers are seen.
