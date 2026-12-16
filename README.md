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

## Try it

```
pip install -e '.[dev]'
pytest
labcatalog scan --sources sources.example.yml --profiles profiles --db catalog.db
```

## Not built yet

Header extraction (needs real headers), sidecar parsing, background hasher, exposure/run grouping rows,
annotations, Datasette config generation, Tiled adapter. The `stable_keys` and `independent_variable`
entries in `dtu_ptc_v0.yml` are placeholders until `metadata.yml` and real headers are seen.
