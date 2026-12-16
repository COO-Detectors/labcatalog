# labcatalog: context for coding sessions

Metadata catalog for **lab detector test data** (CCD/CMOS/IR characterization: PTC, QE, dark,
linearity, ...), not on-sky astronomy. FITS first. Many instruments, mostly STA Archon controllers
but different acquisition software each, so all instrument knowledge must live in config, not code.

## Core design rules
1. **No instrument knowledge in code.** Everything instrument-specific is in `profiles/*.yml`.
   If you are about to write `if "ARCHON" in header`, it belongs in a profile.
2. **Zero-config must work.** With no profile, ingest raw headers + run discovery and still get a
   browsable catalog. Profiles improve it (units, canonical mappings, grouping); they are not required.
3. **Sources vs profiles are separate.** `sources.yml` = where files live and how they are identified
   (posix, annex, later s3). `profiles/*.yml` = how to interpret files. Profiles only see repo-relative
   paths, so one profile works on a lab machine and on the NAS.
4. **Profiles compose** via `extends` (e.g. `dtu_ptc_v0` extends `archon_base`). Overlapping profile
   matches are reported, never silently resolved.
5. **Layered metadata:** raw (every header card, kept in a separate DB) -> discovered (auto attribute
   registry per profile: type, unit guess, presence rate, cardinality, min/max) -> curated (human-approved,
   versioned YAML mappings) -> small canonical core (device, image type, exposure time, timestamp,
   detector temp, test run). Discovery *proposes*, a human approves.

## Identity and storage
- File identity is `content_id = "sha256:<hex>"`, never a path or row id.
- git-annex SHA256/SHA256E keys give the ID for free (parsed from the symlink, no read; works when the
  content is not fetched). Other annex key types (MD5/SHA1/URL/WORM): hash on demand.
- Posix: hash the bytes; `(size, mtime)` is a cache hint only. `pending_ok` lets files be indexed before
  hashing; a background hasher (not built) fills `content_id` and merges rows.
- Tables: `file_content` (one per hash), `file_path` (source_id, rel_path), `location`. Same bytes at two
  sources = one content row, two locations, so migration lab -> NAS needs no re-extraction.
- Hash change at a path (non-annex) = new content_id; record the old one as superseded.
- Backend interface (`backends/base.py`): `enumerate()`, `content_id(entry)`, `open(rel_path)`.
- Data flow: acquired on lab machines (extract metadata there, at acquisition, via hook) -> migrated with
  git-annex to a central NAS. Some instruments do not use annex. Users run remote scripts or do their own
  `git annex get` checkouts.

## Data model
device -> campaign -> test_run -> exposure -> file -> hdu/channel (one HDU per amplifier is common).
Test conditions (temperature, voltages, gain, readout mode, wavelength, photodiode flux) are typed,
range-searchable columns. Sidecars (monochromator logs, photodiode calibrations, run metadata, Archon
.acf) are declared in profiles with a parser and a join strategy (by name, directory, or time window);
time series get per-exposure aggregates. Calibrations are versioned with validity dates.

## Serving
- **Datasette** (v1 browse UI), read-only, SQLite. SQLite has no JSONB/GIN, so ingest materializes a
  wide typed table/view per profile from the attribute registry; Datasette config (facets, units,
  descriptions) is generated from profiles. Scale: ~2M files per instrument -> one DB per instrument,
  raw headers in a separate DB, default browse tables are aggregated (test_run, exposure), incremental
  ingest in WAL mode, frozen campaigns served immutable. Keep the schema as the stable interface so
  Postgres + custom UI stays possible.
- **Tiled** (Bluesky) for pixel/table access by remote scripts: Datasette for browse, Tiled for data.
  Needs a FITS adapter resolving content_id -> readable path; per-amplifier slicing. Verify Tiled
  scale at millions of nodes before committing.
- **Annotations:** informational only (do not affect analysis). Markdown files with YAML front matter in
  git, ingested as sidecars into a separate annotations DB with FTS5. Keyed by stable keys
  (`target_type`, `target_key`), never row ids; orphan report after each ingest; `kind` column
  (note/tag, later flag).

## First fixture: DTU PTC
8 CCDs, one flat directory, 1,640 FITS + `metadata.yml` + `procedure_log.txt`.
Filenames: `DTU_DT-SCI_{slot}_{bias|flat}[_{level}]_{rep}_{timestamp}.fits`. Per CCD: 5 bias, 100 levels
(0.000-3.000) x 2 reps of flats. All 8 CCDs share timestamps -> one exposure = 8 files (slot excluded
from exposure key). Levels were taken in shuffled order, so grouping by time order fails; run = directory.
Flat cadence is constant (~126 s, 3 s longer than bias), so `level` is probably source intensity, not
exposure time: UNCONFIRMED. Level 0.000 flats are effectively darks.

## Status
Built: config formats, posix + annex backends, identity, schema, `labcatalog scan` (filename parsing,
completeness check per slot, overlap report), 8 tests (`pytest`).

Next, in order:
1. Header extraction (astropy, headers only, all HDUs) and the discovery CLI: keyword inventory, type
   inference, constant-vs-varying analysis, draft profile output. Needs real DTU headers (one bias + one
   flat from the same CCD, one flat from another CCD) and the two sidecars.
2. Sidecar parsing + joins; exposure/test_run rows; stable keys (run key TBD from `metadata.yml`).
3. Background hasher; raw-header DB.
4. Datasette config generator; annotations ingest; custom plots (PTC, QE curves).
5. Tiled FITS adapter spike.
Then test against a structurally different instrument to flush out DTU-specific assumptions.
