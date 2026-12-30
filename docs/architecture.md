# Architecture

How labcatalog is built, for people changing or extending it. Users start with the
[usage guide](usage.md). The design rules and detailed implementation notes are in
[CLAUDE.md](../CLAUDE.md).

## Design rules in brief

1. **No instrument knowledge in the code.** Keyword names, filename layouts, what a card means,
   sidecar files and their keys live in profiles (YAML) or instrument plugins (separate
   packages found through entry points). The core offers generic mechanisms: typed fields,
   expressions, grouping, parsers, join strategies.
2. **Zero-config works.** Without a profile, scan, extract and discover still give an inventory.
3. **Sources and profiles are separate.** Sources say where files are; profiles say how to read
   them and only see relative paths, so one profile serves the lab machine and the NAS.
4. **Profiles compose** (`extends`, `variants`); overlapping matches are reported, never resolved
   silently.
5. **Layered metadata:** raw cards (everything, kept) -> discovered (inventory, proposals) ->
   curated (profiles a person approved) -> a small core of concepts.

## Data flow

```
 source (posix / annex)
   │ enumerate, content_id
   ▼
 scan ───────────► catalog DB: file_content, file_path, location, superseded
   │
 extract ────────► raw DB: hdu (cards as JSON), table_data/table_blob, sidecar
   │                catalog DB: sidecar_link
 discover ───────► catalog DB: attribute; files <profile>.registry.yml / .draft.yml
   │
 resolve ────────► catalog DB: resolution, condition + run_condition (long), concept, run_sidecar, run_override,
   │                <profile>__files / __exposures / __runs / __<concept> (+ indexes)
 check ──────────► a report on each mapping (reads the catalog DB only)
 (resolve, datasette also rewrite catalog_guide: what every table and column means)
 datasette ──────► metadata.yml for Datasette (+ the display plugin at serve time)
```

Each step is incremental: it records what it did (content IDs extracted, mapping hashes
resolved, specs tables were built from) and redoes only what changed.

## Identity

A file is its content: `content_id = "sha256:<hex>"`, never a path or a row ID.

- git-annex SHA256/SHA256E keys give the ID without reading the file (from the symlink, even when
  the content is not fetched). Other checksum keys give a provisional ID (below); WORM and
  URL keys: the content is hashed when present.
- Posix files are hashed; size and mtime are only a hint to skip re-hashing.
- One `file_content` row per ID; `file_path` rows (source, relative path) point at it. The same
  bytes at two sources are one content with two locations, so migrating lab -> NAS re-reads
  nothing.
- New bytes at a path give a new ID; the old one goes to `superseded`.
- Provisional IDs (`annex:<BACKEND>-s<size>--<hex>`, identity.py) stand in for unfetched annex
  files with non-SHA256 checksum keys. `Catalog.rekey` replaces one by its `sha256:` ID when the
  bytes are read (content, paths, locations, superseded, sidecar links, run sidecars; merging
  with a row that already has that hash) and records it in `content_alias`; resolve then drops
  the old resolution as stale. Notes, Datasette pages, `ContentLocator` and Tiled `by_content`
  look keys up through `content_alias`.

## Data model

device -> campaign -> test run -> exposure -> file -> HDU (often one per amplifier).

- **Test run**: the file's directory (`run_key`, relative to the repo top).
- **Exposure**: the files of a run sharing the profile's `exposure_key` fields (`exposure_key`
  is the `field=value` list).
- **Concept values** live in two long tables, numbers in the concept's unit in `value_num`,
  text and ISO datetimes in `value_text`:
  - `condition`: values that can differ per file, one row per (content, concept, qualifier,
    HDU);
  - `run_condition`: run-level values, one row per (run, variant, concept, qualifier). A
    concept is run-level when its mapping reads only run sidecars (their data or presence),
    directory fields (`path:` pattern groups before a `/`: the run is the directory), literals
    and other run-level concepts, or when only `overrides:` set it. Run notes, run plans,
    `test_run` and `test_type` are; header cards never are.

  The `condition_all` view gives both per file. The per-profile tables are materialized from
  them for browsing; they are tables, not views, because a view would pivot millions of rows
  per page.

The schema is the stable interface: SQLite with Datasette now, Postgres and a custom UI possible
later.

## Code layout

Package `src/labcatalog/`. `LabCatalog` (app.py) is the entry point; the CLI only parses
arguments and prints.

| module | classes | role |
|---|---|---|
| `app.py` | `LabCatalog` | the entry point: profiles, plugins and both DBs; runs scan -> extract -> discover -> resolve |
| `cli.py` | | the `labcatalog` command |
| `config.py` | `SourceConfig`, `Profile`, `ProfileSet` | typed config loaded from YAML (`extends` and variants resolved, path parsing, grouping keys) |
| `store.py` | `Catalog`, `RawHeaderStore` | the catalog DB (`schema.sql`) and raw DB (`raw_schema.sql`); SQL for both lives here |
| `model.py` | `Card`, `Hdu`, `PathRow`, `FileRecord`, ... | plain value types passed between stages |
| `identity.py` | (functions) | content IDs, annex key parsing |
| `backends/` | `Backend`, `PosixBackend`, `AnnexBackend` | `enumerate`, `content_id`, `open`, `local_path` per storage type |
| `locate.py` | `ContentLocator` | content_id -> a readable local file over the configured sources (for anything serving content) |
| `scan.py` | `Scanner`, `ScanStats` | bind a source's files to profiles; paths, content IDs, locations, pruning |
| `extract/` | `HeaderReader`, `FitsHeaderReader`, `Hdf5HeaderReader`, `Extractor`, `ExtractWatcher` | every card of every HDU, and declared tables, into the raw DB; a watcher is told of every file read (progress displays). HDF5: the root group's attributes are HDU 0 (`PRIMARY`), then every dataset and every group with attributes, named by path, with `_shape`/`_ndim`/`_dtype` pseudo-cards for datasets |
| `sidecars.py` | `SidecarSpec`, `SidecarReader` | declared sidecars: core parsers, the extract pass, key-path lookup and `drop` |
| `discover/` | `Discoverer`, `KeywordStats`, `ScopeStats`, `Registry`, `ProfileDraft` | streaming inventory per profile, variant and HDU scope; registry and draft profile |
| `concepts/` | `Vocabulary`, `ConceptMapping`, `Override`, `Resolver`, `ResolveWatcher`, `ConceptTables`, `MappingCheck` | vocabulary (`concepts.yml`), mapping sources, per-run overrides, expressions, units, `resolve` (a watcher is told of its progress), the generated tables and indexes, `check` |
| `guide.py` | `CatalogGuide` | the `catalog_guide` table: the catalog's own documentation for SQL, GraphQL and MCP clients |
| `browse.py` | `DatasetteMetadata` | Datasette metadata and display-plugin settings from the catalog and profiles |
| `notes.py` | `Note`, `NoteIngest`, `CatalogChecker`, `DatasetteChecker` | notes: the file format, `labcatalog note` (key check over Datasette's JSON API or a catalog file, git push), ingest into `annotation` + FTS5, orphans |
| `charts.py` | `Dashboards` | datasette-dashboards configuration (Vega-Lite charts from SQL) per profile, written into the metadata |
| `package.py` | `Packager` | `labcatalog package`: compacted read-only copies, metadata, counts and manifest in a Datasette configuration directory |
| `site.py` | `SiteConfig`, `SiteBuilder` | `labcatalog site`: packages merged into one Datasette configuration directory, with this server's links, data notes and run notes |
| `datasette_plugin/` | (hooks, templates) | display: numbers with units, short content IDs, home page, run pages, content presence, plot links (with datasette-dashboards), notes, download links (with `--data-url`), Tiled links (with `--tiled-url`) |
| `tiled_tree.py` | `CatalogTree`, `HduArray` | `labcatalog tiled` (spike, extra `tiled`): lazy Tiled containers from catalog SQL, FITS HDUs as arrays |
| `tiled_auth.py` | `HtpasswdAuthenticator`, `HtpasswdAccessPolicy` | Tiled logins and read access from an htpasswd file, for a Tiled config |
| `plugins.py` | `PluginRegistry`, `Plugin` | backends, header readers, sidecar parsers and concept functions, from the core and from entry-point plugins |

Stateless helpers (value parsing in `discover/values.py`, `identity.py`) are plain functions;
everything with state or configuration is a class.

## Plugins

Two kinds, both found through entry points, never imported by name:

- **Instrument plugins** (group `labcatalog.plugins`): a package exposing a `Plugin` with `name`,
  `version` and `register(registry)`. Through the registry it adds backends
  (`add_backend`), header readers (`add_reader`), sidecar parsers (`add_parser`) and concept
  functions (`add_function`). The plugin's name and version are recorded with what it produced.
  A plugin that fails to load, or a function no plugin provides, gives a warning and the
  affected mappings fall back to zero-config behaviour; nothing crashes.
- **The Datasette plugin** (group `datasette`, in `datasette_plugin/`): display only, acting on
  databases whose metadata carries the `plugins: {labcatalog: ...}` block `labcatalog datasette`
  writes.

## Tests

```bash
uv run --extra fits --extra dev --extra serve pytest -q
```

The tests build small synthetic FITS trees shaped like the DTU data (`tests/test_extract_discover.py`
has the builders), so no real data is needed. Tests that serve pages skip without Datasette;
the POSIX symlink test skips on Windows without the privilege to create symlinks.

## Static checks

```bash
uv run --no-sync ruff check .
uv run --no-sync mypy
```

Both are configured in `pyproject.toml`, pinned by `uv.lock` (extra `dev`) and required in CI.
ruff only lints; the code is not auto-formatted. `contrib/magis` is excluded, because the exporter
there must stay byte-identical to the copy on the DAQ machine. mypy checks `src` at its default
strictness, so functions without annotations are not checked inside.
