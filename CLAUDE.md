# labcatalog: context for coding sessions

Metadata catalog for **lab detector test data** (CCD/CMOS/IR characterization: PTC, QE, dark,
linearity, ...), not on-sky astronomy. FITS first. Many instruments, mostly STA Archon controllers
but different acquisition software each, so instrument knowledge lives in profiles and instrument
plugins, never in labcatalog's core code.

## Core design rules
1. **No instrument knowledge in core code.** Instrument specifics live in `profiles/*.yml` and, where
   YAML is not enough, in **instrument plugins**: separate Python packages (or modules outside
   `src/labcatalog`) that a profile references by name. If you are about to write `if "ARCHON" in header`
   in the core, it belongs in a profile or a plugin. Instrument specifics include keyword names, filename
   fields (`slot`, `level`), what a quantity means (e.g. which cards make up exposure time), derived
   quantities (sums of split s/ms cards), header corrections for DAQ bugs, and **sidecars**: which
   files they are, where they sit, their format, what their keys mean (DTU metadata.yml
   `test_metadata`, OPMD metadata.json) and how they join to files. For sidecars the core offers
   only a parser registry (yaml, json, text; custom parsers from plugins), generic join strategies
   and a `sidecar:` concept source whose key paths the profile writes. Core code provides generic
   mechanisms (typed fields, derived-field expressions, grouping/completeness rules) and the plugin
   interface; profiles and plugins supply the specifics.
   - Prefer YAML: a plugin is for logic a profile cannot express (conditional meanings such as "MONOWL
     is a wavelength only when the lamp is on", custom sidecar or table parsers, wrapping an existing
     translator such as an astro_metadata_translator / obs_lsst class).
   - The core never imports a plugin by name: plugins are found through a registry (e.g. Python entry
     points, group `labcatalog.plugins`) and called through a small typed interface (not built). A
     missing plugin degrades to zero-config behaviour for that profile, with a warning, never a crash.
   - Plugin outputs are versioned like profiles (plugin name + version recorded with what it derived),
     so a re-run with a changed plugin is detectable.
2. **Zero-config must work.** With no profile, ingest raw headers + run discovery and still get a
   browsable catalog. Profiles improve it (units, canonical mappings, grouping); they are not required.
3. **Sources vs profiles are separate.** `sources.yml` = where files live and how they are identified
   (posix, annex, later s3). `profiles/*.yml` = how to interpret files. Profiles only see repo-relative
   paths, so one profile works on a lab machine and on the NAS. For annex sources "repo-relative"
   means from the repo top even when `root` is one run inside it, so a profile can match on the
   directories that name the test type (DTU test types share filenames; only the path differs).
4. **Profiles compose** via `extends` (e.g. `dtu_v0` extends `archon_base`; a profile with no `match`
   is a base and never matches). Overlapping profile matches are reported, never silently resolved.
   One profile can cover several test types of an instrument: `path:` patterns read directory parts
   (campaign, test type, sub-test) as fields, `derive:` maps values (`PTC` -> `ptc`), and `variants:`
   (`by: test_type`, `cases:`) overrides config per value, merged like `extends`. Discovery writes one
   registry per variant (`dtu_v0[ptc]`, files `dtu_v0.ptc.*.yml`), since test types carry different cards.
5. **Layered metadata:** raw (every header card, kept in a separate DB) -> discovered (auto attribute
   registry per profile: type, unit guess, presence rate, cardinality, min/max) -> curated (human-approved,
   versioned YAML mappings) -> small canonical core (device, image type, exposure time, timestamp,
   detector temp, test run). The core names concepts only; each profile says how its instrument fills
   them, and anything beyond the core (dark vs lit time, voltages, ...) is a profile field, never a core
   column. Discovery *proposes*, a human approves.

## Identity and storage
- File identity is `content_id = "sha256:<hex>"`, never a path or row id.
- git-annex SHA256/SHA256E keys give the ID for free (parsed from the symlink, no read; works when the
  content is not fetched). Other annex key types (MD5/SHA1/URL/WORM): hash on demand.
- Provisional IDs (built; identity.py): an unfetched annex file with another checksum key
  (MD5E, SHA1, ...; not WORM/URL/chunk keys; fetched or not) gets `annex:<BACKEND>-s<size>--<hex>` (E suffix and
  extension dropped), so it is catalogued and resolved headerless like a SHA256E file. `extract`
  reads only the headers and stores them under that ID (no hashing by default: decided by the
  user, 2026-12-30). When it is hashed (`extract --hash`, scan with compute, sidecar read) `Catalog.rekey` swaps in `sha256:`
  (file_content, file_path, location, superseded, sidecar_link, run_sidecar; merging with an
  existing hash row; never superseded) and keeps `content_alias` (alias -> content_id);
  resolution/condition/table rows of the old ID go stale and are cleaned by the next resolve;
  `RawHeaderStore.adopt` moves the raw rows (start of extract, resolve, discover). Only the key
  the file has now (`Backend.key_id`) becomes an alias: another old ID at the path is superseded.
  Scan canonicalises keys through the alias, so a dropped file keeps its sha256. Notes (key
  check, orphans, pages), ContentLocator and Tiled by_content resolve aliases. Source option
  `identity.provisional` (default true). Known gap: a catalog hashed before this feature has no
  aliases, so without `compute` its unfetched rows get provisional IDs (superseding the old
  sha) until the next extract reads them again.
- Posix: hash the bytes; `(size, mtime)` is a cache hint only. `pending_ok` lets files be indexed before
  hashing; a background hasher (not built) fills `content_id` and merges rows.
- Tables: `file_content` (one per hash), `file_path` (source_id, rel_path), `location`. Same bytes at two
  sources = one content row, two locations, so migration lab -> NAS needs no re-extraction.
- Hash change at a path (non-annex) = new content_id; the old one goes in the `superseded` table
  (withdrawn if a re-hash finds the same bytes). A full scan prunes paths the source no longer has
  and their stale `location` rows; a missing root or an empty enumeration never prunes.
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
  Spike built (`labcatalog tiled`, below): per-amplifier reads by content_id, scale checked at 2M
  synthetic files.
- **Annotations (notes, built: notes.py):** informational only (do not affect analysis). One
  markdown file per note with YAML front matter (target_type run|file, target_key = run key or
  content_id, profile, kind note|tag, tags, author, created) in a separate small git repo (the
  notes repo; no assumption about the git server: plain git, any hosting). Written with
  `labcatalog note KEY TEXT --notes CLONE (--catalog-url URL | --db FILE | --no-check)
  [--push]` on any machine: the key check uses Datasette's own JSON API (labcatalog block of
  /-/metadata.json for table names, row URL 404 = unknown; no SQL needed; LABCATALOG_TOKEN as
  Bearer for a server behind a login) or a catalog/package file. Unique file names
  (`<year>/<time>-<words>-<rand>.md`) avoid merge conflicts. Ingest (`labcatalog notes --db X
  --notes CLONE`, after a git pull, e.g. cron) replaces table `annotation` in the catalog DB
  (decided: not a separate DB, so one file serves and packages; notes are small) + FTS5
  `annotation_fts` (external content, Datasette search box), orphan flag (refreshed every
  resolve), invalid files reported; an empty directory never deletes notes. Run and file pages
  show notes and the copyable `labcatalog note` command; packages rebuild the FTS index (slim
  snapshot skips virtual tables). A web form writing notes was considered and set aside (needs a
  login and a writable DB on the server; Datasette stays read-only).
- **Downloads (built):** labcatalog serves no files; a separate data server serves them at their
  repository-relative paths. `labcatalog datasette|package --data-url [PROFILE=]URL`
  (repeatable; bare URL = default for all profiles; plugin block `data_urls`): files-table paths
  get a "download" link, file pages a Download section (every file_path rel_path of the
  content), run pages a link to the run directory. No links without the option.

## First fixture: DTU PTC
8 CCDs, one flat directory, 1,640 FITS + `metadata.yml` + `procedure_log.txt`.
Filenames: `DTU_DT-SCI_{slot}_{bias|flat}[_{level}]_{rep}_{timestamp}.fits`. Per CCD: 5 bias, 100 levels
(0.000-3.000) x 2 reps of flats. All 8 CCDs share timestamps -> one exposure = 8 files (slot excluded
from exposure key). Levels were taken in shuffled order, so grouping by time order fails; run = directory.
`level` is the **LED illumination time in seconds**: level 1.514 flats carry `integrate_illum_s=1`,
`integrate_illum_ms=514`; the run plan is in constant cards `min_etime='0.0'`, `max_etime='3.0'`,
`N_BIASES='5'`, `N_PAIRS='100'`, `LED='GREEN'`. Confirmed on levels 0.000, 0.485, 1.514, 2.939 (2 slots,
2 runs). The flat cadence is constant because readout (~80 s) dominates.
DTU timing (instrument-specific: belongs in profiles/dtu_v0.yml or archon_base, or a DTU plugin,
never in core code or the core schema). Archon timing-core parameters (confirmed by the user): `integrate_s` + `integrate_ms` = dark integration
(whole seconds + milliseconds); `integrate_illum_s` + `integrate_illum_ms` = integration with the light on.
Both are split s/ms pairs, so each time is `s + ms/1000`: needs a generic derived-field expression in the
profile format (not built), with the DTU formula written in the profile.
Confirmed on 4 levels: lit = level exactly and dark + lit = 3.000 s = `max_etime` (level 0.000: dark 3.000;
0.485: 2.515 + 0.485; 1.514: 1.485 + 1.514; 2.939: 0.060 + 2.939). Biases are all zeros. `ILLUM=1` on every
flat including level 0.000, which is therefore a 3 s dark taken with the flat sequence.
Other PTC header facts: no duplicated cards (unlike the dark runs); `IMAGE_TYPE='None'` and `TEST_TYPE`
undefined (not populated, so image type must come from the filename); `T_DET_1` stays within 0.002 K of
-108.15 over 9 h while `T_DET_2` moves 0.02 K (very stable, not necessarily a setpoint); `backbias_volts`
is per run (-30 in 20261007-200849, -50 in 20261008-031855).

## DTU superflat (variant `superflat` of profiles/dtu_v0.yml)
Same repo (a checkout with some content: ~/dettest_data/DTU_dettest), directory
`DTU_fullfp_bringup/sflat_<fp>_<LED>/<run>/`, filenames identical to the PTC, so the path is the only
test-type signal (headers: `TOPSTR='flat'`, `IMAGE_TYPE='None'`). Run 20261217-105726: 10 biases + 50
flats per slot at level 0.800, VBB 0 V; 20261217-130119: 10 + 100, VBB -70 V. 16 files inspected
(bias rep 1 + flat rep 15, all 8 slots):
- Timing: flats `integrate_illum_s=0`, `integrate_illum_ms=800` (lit = level, as in the PTC), and
  `integrate_s = integrate_ms = 0`: no dark padding, so dark + lit = 0.8 s. The PTC's 3.0 s total was
  its run plan, not an instrument constant.
- Run-plan cards differ by test type: superflat has `ETIME`, `etime_illum`, `N_IMAGES`, `TOPSTR`, `DARK`
  (PTC: `min_etime`, `max_etime`, `N_PAIRS`); both have `N_BIASES`, `LED` (FAR_RED here). Same values as
  `test_metadata` in metadata.yml.
- `T_DET_1` -113.15 (PTC run: -108.15). `ILLUM` duplicate conflict as in the PTC.
- ARCHON_BIASES / ARCHON_CLOCKS column **order differs between bias and flat frames** (same names):
  table extraction goes by column name, and discovery compares column sets by name (it reports
  `column_orders` when one set is stored in several orders: ARCHON_CLOCKS has 11 in bintest).

## All DTU test types (profiles/dtu_v0.yml)
Dry parse of every path in DTU_dettest (both campaigns, DTU_fullfp_bringup and
DTU_singledet_acceptance): all 55,948 `DTU_DT-*.fits` parse, none unparsed, no overlaps. By test type:
ptc 30,682 (incl. PTC/FCS), flat (VBBsweep) 8,166, superflat 4,720, dark 5,356 (plain, VBBsweep,
Tsweep, consistency), tdi (IPhisweep) 2,832, bintest 2,320, vcho 1,840, manual 32.
- Layouts by depth: `<campaign>/<testtype>/<fp>/<run>/`, `<campaign>/<testtype>/<subtest>/<fp>/<run>/`,
  `<campaign>/sflat_<fp>_<LED>/<run>/`, `<campaign>/manual/<name>/`. `campaign` must be the first
  path segment, so a posix source has to be rooted at the repo top (annex sources always are).
- One filename grammar: `DTU_DT-<fp>_<slot>_<tag>[_VBB<v>|_T<v>|_VIPhi<v>|_VRD<v>_VOG<v>][_<level>]_<rep>_<ts>`.
  Tags: bias/flat/dark (optionally `bin5x5`), `TDI<n>`/`TDIbias<n>`, `VCHOBias`, bintest modes
  `TDCser<n>[dump]`, `TDCllel`, `linbin` (with `_bias` for their biases). Frames without "bias" in
  TDI/TDC names get `imtype: image` (derive default).
- `level` on darks = the dark time (`integrate_s/_ms`), `T<n>` = the planned setpoint in K. Whole
  repo: `level` equals `test_metadata.etime` on all 7,924 dark/flat frames that have both.
  Headers (43 frames over all test types, 2025-08 to 2026-10, fetched 2026-12-26 with the local
  fixtures/fetch_dtu_headers.*):
  - Darks have no lit time: `integrate_illum_* = 0`, `ILLUM` False in 9 of 9; the 160 s dark at
    VBB 0 has the median level of its bias. `LED='GREEN'` on 2025 darks and `etime_illum: 3.0` in
    the 20260527 plans mean nothing for them.
  - TDI images have two exposure times (user, 2026-12-26): an ordinary flat exposure
    (`integrate_illum_*` = exposure_time, 0 in the 3 read), then during readout the light is on
    for a set time at each line transfer: `TDI_TIME` = `tdi_wait_us` (us) = the filename's TDI<n>
    -> `tdi_illumination_time` (variant tdi; 0 on biases). The result is a ramped illumination,
    usable as a quick PTC from one frame (analysis: eregion). Seen in the pixels: signal rises
    ~linearly with row, then flattens near the last rows. `tdi_illum=1` (0 on TDI biases) although
    `ILLUM=0`; `IPHI` = the filename's VIPhi; `TEST_TYPE` FullWellTransferTest.
  - VCHO: `VRD`/`VOG` cards equal the filename; set on HVLC5/6/21/22 (VRD) and LVLC3/4/14/15 (VOG).
  - `T_DET_1` 138.5 / 162 / 175.3 K at T140 / T160 / T175, so degC is right. FCS PTC run
    20261011-000707 really was warm and warming: the frame read (01:19:05) has -20.3 degC and
    `T_CP_1` -103, and the user's Grafana plot shows both at the matching time (2026-12-26); over
    the run it climbs from about -36 to +2 degC. The cryostat went through ~20 h warm/cool cycles
    2026-10-10..12, between about -83 and +8 degC.
  - **`TIMEUTC`, `MJD-0BS`, filename, run directory and procedure_log times are Pacific local time,
    not UTC** (found 2026-12-26): of 111 run/commit pairs from 2025-08 on, no git commit is less
    than 7.04 h after the run's last frame (many 7.0-7.2 h), and the FCS temperatures match Grafana
    only 7 h later (plot in UK time, inferred). Not seen directly: that winter times are PST (-8 h).
    dtu_v0 reads both timestamp sources with `tz: America/Los_Angeles` (decided by the user,
    2026-12-26), so the catalog's `timestamp` is true UTC; run keys, filenames and raw headers keep
    the local time. If the DAQ is ever corrected, earlier and later files need different handling.
  - FCS detectors have no serial numbers (user, 2026-12-26): `CCD_SERN` is None, so an empty
    device is expected for them (`CCD_MPN` is 'FCS1' on FCS_1).
  - VBB sweeps have a `VBB` card and no `backbias_volts`; single-detector runs (DTU_POS 2) are
    device 22452-03-01.
- Frames without headers: timestamp from the filename (TIMEUTC to 1 ms), exposure_time from
  `level` (flats, bintest images; biases and darks 0), dark_time from `level` (darks; biases 0),
  TDI images led, tdi_illumination_time from TDI<n>. Undecided: the flat exposure of TDI images
  (not in the name), dark_time of flats (nor is the padding). Device is in headers only (metadata.yml has no CCD serials).
- Local checkout (~/dettest_data/DTU_dettest): branch `adjusted/main(hidemissing)`, which hides
  unfetched files (256 raw frames visible); `main` lists all 55,948 (~1.5 TB). Keys are mixed:
  SHA256E up to the runs of 2026-06-07, almost all MD5E since `datalad create` (2026-06-08) put
  `* annex.backend=MD5E` in .gitattributes; some June VBBsweep files are unlocked pointers. PTC runs
  match their plans' file counts except 20260604-165419 (272 of 1,320, looks aborted).
- Discovered with headers so far: superflat (16 files) and bintest (240 files, run 20260722-171930),
  in discovered/dtu_v0.{superflat,bintest}.*. discovered/dtu_ptc_v0.* predate dtu_v0 (PTC run on the
  Windows checkout); regenerate as dtu_v0.ptc.* there.
- bintest headers agree with the filename `mode`: flags `DCH_SER`, `DCH_LLEL`, `LINBIN` (0/1) are
  determined by it, and `integrate_illum_ms` is one-to-one with `level` (lit = level holds here too).

## Status
Built: config formats, posix + annex backends, identity, schema, `labcatalog scan` (filename parsing,
completeness check per run (directory) by a profile-declared field (`grouping.complete_by`), overlap report), header extraction into a raw-header DB (`extract`; readers: FITS, and HDF5 = root attributes as HDU 0 `PRIMARY`, then
every dataset and attribute-carrying group named by path, `_shape`/`_ndim`/`_dtype` pseudo-cards, extra `hdf5`), and
discovery (`discover`: registry in the `attribute` table + `<profile>.registry.yml`/`.draft.yml`).
Drafts are profile syntax and never guess meanings (decided: guessing which keyword is which
concept does not scale over instruments and would put instrument knowledge in core): `concepts:`
shows the profile's current mappings for the variant, vocabulary concepts it does not map as
`null` (hint: keywords whose guessed unit converts to the concept's), and as commented-out
mappings what no mapping reads: varying keywords (`scope:` + `qualified: true` outside the
primary), numbered families (>= 3 numeric keywords of a scope differing in one digit run ->
`pattern:` with `(?P<q>\d+)`), declared table columns. `labcatalog check` (concepts/check.py,
catalog DB only) measures mappings instead: per profile variant and concept, files with a value
(+ missing examples), range/distinct values, values outside the vocabulary `range:` (plausible
[low, high] per numeric concept, kept out of Concept.as_dict so editing it re-resolves nothing),
and relations to filename fields over the files that have the field (equals needs 2 distinct
field values, one_to_one 3; sample of 5,000 files by content_id). It lists a variant's files with
headers in a temp table and looks up one concept's values for them at a time, so its cost follows
the files with headers, not the catalog (full DTU, 299 of 55,948 with headers: 4 s, was minutes;
all counted as having headers: 37 s); values not in a known list are searched over all files, one
query per profile. Real DTU: exposure_time
equals `level` on the 128 bintest frames with a level.
Discovery is one streaming pass with bounded memory per keyword: files are read run by run,
file by file; "varies within a file / run" is detected from the first value of the current file
and run (and, for merged scopes such as AMPE|AMPF, from scope pairs seen to disagree); min/max are
running; distinct values (1,000) and comments (20) are capped. Per-file values are kept only for a
deterministic sample of <= 5,000 files (crc32 of content_id), which feeds filename relations and
aliases; the registry then records `sample_files`. Memory measured flat at ~37 MB from 8k to 32k
synthetic files x 100 keywords (was ~36 KB/file). Still O(files): the file list itself (one
FileRecord per file) and ~2.7 ms/file of Python time.
Known values (vocabulary `values: {value: meaning}` on text concepts; mapping option `values:`
for a profile's extras; catalog table `concept_value`; left out of hashes): open lists, `check`
reports values neither the vocabulary nor the profile lists (all resolved files). image_type =
readout kind: bias, exposure (integration, lit or dark), ppump; light_source, illumination_pattern
and color have lists too. Both profiles `map:` their strings onto these and keep the raw word as
`daq_image_type`; opmd declares `spectrum`. A `cases:` entry with value null, or no entry
matching, stores an explicit empty value (both value columns NULL; `Empty`, a Missing subclass; an entry
`{undecided: true}` gives no value instead, counted missing):
not counted missing, no fallback tried, `check` shows "N empty by rule"; an override's null does
the same. dtu_v0 illumination: bias none, lit time > 0 led (pattern flat, color from LED card or
test_metadata.LED), lit time 0 none. Real DTU: check finds no problems.
Conditions and `cases:` (concepts/expr.py, sources.py): expressions also take comparisons,
`in (...)`, `and`/`or`/`not`, text and True/False, with three-valued logic (a missing name makes
a condition unknown; `or` true / `and` false still decide); `coalesce(a, b, ...)` = first that
has a value, the explicit way to say what "not recorded" counts as. `cases: [{when, value}]`:
first true condition gives the value (literal, null, or a nested mapping with its own unit and
fallback); an unknown condition stops the list (no value, never a later default); `when`-less
entry last only; `unit` not allowed on the cases mapping itself. `concept.X` in conditions and
case mappings orders resolution. opmd_teststand: light_source (bias none, fe55, speckle laser,
lambda and spectrum frames monochromator, LED from LED_ENABLE / metadata.json led / led_channel, lamp = LIGHT and
LAMPCUR > 0, else none), illumination_pattern (spot/speckle by test type, empty for spectrum frames, else flat when lit;
override mtf_usaf for the USAF run), wavelength (MONOWL, filename, run plan for the lamp; CV-LS
nominal 625/530/460 by led_channel), color (green when no led_channel: the fixed LED until 2024, CV-LS by channel; 1-based R,G,B,W
inferred). On master: the 42 extracted frames all decided; ~50k header-less frames decided from
paths and run plans, ~60k wait for headers.
Concept layer (`resolve`, package `concepts/`): vocabulary `concepts/concepts.yml` (core concepts
device, image_type, test_type, test_run, timestamp, exposure_time, dark_time, detector_temp, plus
shared qualified ones such as bias_voltage; names follow ObservationInfo where they overlap) and
profile `concepts:` mappings, merged through extends/variants (`null` unmaps). Sources: keyword
(optionally `scope:` EXTNAME regex, per HDU for a qualified concept), field, expr (safe arithmetic:
names = primary keywords, `field.X`, `concept.X`, `kw('MJD-0BS')`), pattern (qualifier from group
`q`), table (declared table rows, qualifier = row key), plugin (registered function; plugin name +
version recorded), sidecar (a declared sidecar's key path, below). `unit:` converts to the concept's unit. A profile
can define its own concepts by giving `type:` (it cannot redefine a vocabulary one). Output:
`condition` long table (value_num/value_text, qualifier, hdu_index) for values that can differ
per file, `run_condition` once per (profile, run_key, variant) for run-level concepts (mapping
reads only run-scope sidecars or their presence, `Profile.directory_fields` (named groups of
`path:` patterns followed by a literal `/` at the regex top level, in no filename pattern, plus
derive targets of them; run = directory), literals, other run-level concepts; or set only by
overrides; the set is in the mapping hash), `condition_all` view = both per file (check,
file_concepts, pivots read it). A file whose run key changes but hash does not (moved run,
grouping edit) gets its run's rows copied (`copy_run_conditions`), not re-resolved; rows of runs
no file resolves into are pruned each resolve. OPMD master: condition 1.43M -> 793k rows + 2.5k
run rows (condition + indexes 553 -> 325 MB; catalog 888 -> 663 MB live); real DTU 77k -> 55k.
`resolution` (mapping hash ->
incremental), `concept` table, generated `file_concepts` wide view of the core concepts. Profile
errors (unknown concept, two sources, unit mismatch, cycles) fail before any file is read; bad
values are counted per concept, never crash. dtu_v0 maps the core plus back_bias, bias_voltage(_setpoint)
from ARCHON_BIASES, and DTU-only dark_only_time, led, slot: on 256 real files lit = level,
dark = 0.8 s (superflat), T_DET_1 = 160.00 K.
Files without extracted headers (annex content not fetched) are resolved too, from path fields
and sidecars only (plugins not called): `resolution.headers` = 0, `has_headers` 0 in `<p>__files`,
`n_with_headers` in the aggregates; their hash ends `~paths`, so extraction re-resolves them;
missing-value counts and `check` skip them. Needs a content_id without content (SHA256E annex
keys: yes; MD5E etc.: provisional `annex:` IDs; WORM/URL/posix unhashed: no, left out). Datetimes also parse compact `YYYYMMDDhhmmss`
(filename times; opmd timestamp falls back to the filename `ts`). OPMD master: 110,487 files,
458 runs, 409 with notes; a full resolve ~60 s, a no-op resolve 4 s; catalog 663 MB live
(~6 KB per file).
Resolve then updates generated per-profile tables (concepts/tables.py, listed in `generated_table`):
`<p>__files` (typed column per unqualified concept the profile maps in any variant, from
`profile_concept`), `<p>__<concept>` pivots of qualified concepts (column per qualifier, from
`concept_qualifier`, which only grows), `<p>__exposures` and `<p>__runs` (min/max for numbers and
datetimes; value-if-uniform + distinct count for text). Tables, not views, for scale; updated
incrementally for touched contents and runs, rebuilt when their column spec changes. Grouping keys
(`resolution.rel_path/run_key/exposure_key`) come from `Profile.group_keys` (run = directory,
exposure = `exposure_key` fields) and are recomputed every resolve, so a grouping edit regroups
without re-resolving. On the 256 real DTU files: 32 exposures, each 8 files from 8 devices.
`generated_table.built_at` is '' while a resolve is under way: values are saved every batch, the
tables only at the end, so after a stopped resolve the next one rebuilds that profile's tables.
Cleanup (each resolve): a resolution is stale when no file_path row binds its content to its
profile (the scan pruned the path, or the file now matches another profile), its profile is gone,
or its variant maps no concepts; stale rows leave resolution/condition and, through the same
incremental update, the generated tables (their runs recomputed). A profile that is gone or maps
nothing gets its tables dropped. The scan's rule still holds: an empty enumeration never prunes.
sidecar_link rows carry source_id; each sidecar pass replaces its source's links (a gone run or
file is unlinked) and then prunes unlinked forms. Generated tables have (unenforced) foreign keys:
files/exposures run_key -> runs, pivots content_id -> files; `LAYOUT` in tables.py versions the
DDL (bump it to rebuild every table once). Indexes (`<table>__ix_<col>`) are synced every
resolve, apart from the table spec (an index edit never rebuilds a table): the sort column per
kind (timestamp / timestamp_min) plus profile `browse.indexes` (list = all kinds, or a mapping per
kind; on aggregates a concept means `<c>_min`/`<c>_max`, text `<c>`); unknown names warn; then
`PRAGMA optimize`. dtu_v0 indexes exposure_time, dark_time, detector_temp, back_bias, device.
At 2M synthetic rows an indexed range query or newest-first page takes <1 ms (230 ms without);
three indexes take ~4 s to build. Datasette's row counts and facet counts still scan.
Datasette (browse.py, `labcatalog datasette --db X [--profiles P] [--out metadata.yml]`): Datasette
0.65 metadata (`datasette X -m metadata.yml`; extra `serve`) from the catalog itself: concept
descriptions and units (pint: unknown unit names become `custom_units`, offset units like degC
are left unrendered), core table descriptions, bookkeeping tables hidden, generated tables in
order runs, exposures, files, pivots. Facets default to `variant` + core text concepts (not
test_run; not device on aggregates); sort newest first by timestamp(_min). Profile `browse:`
overrides `facets:`/`sort_desc:` per kind (files, exposures, runs); dtu_v0 facets on test_type,
image_type, slot, led. Datasette prints every column description above the table, so aggregate
tables state the _min/_max/_n convention in their description and describe only n_files/
n_exposures/exposure_key. Checked by serving the real DTU catalog.
catalog_guide (guide.py, `CatalogGuide`): the catalog documents itself in SQL for any client
(Datasette JSON/SQL, GraphQL, MCP): an overview row (table_name '') plus a row per table and per
generated-table column (kind, unit, description; aggregates explain _min/_max/_n). Rewritten by
LabCatalog.resolve and datasette_metadata (not by the Resolver: guide imports concepts.tables).
browse.py takes FIXED/CORE_TABLES from guide.py. Generated tables' CREATE statements open with a
comment naming the guide query (`_doc` in tables.py, LAYOUT 3), and catalog_guide's own CREATE
says START HERE: SQLite keeps comments inside CREATE in sqlite_master, which is what schema
tools (datasette-mcp's get_database_schema) return. API access checked on real DTU (docs/api.md):
JSON, SQL, datasette-graphql 2.2 (REAL filters typed Int: use `where:`), datasette-mcp 0.3 (0.4
needs Datasette 1.0a).
Datasette plugin (datasette_plugin/, entry point group `datasette`, `serve` extra; display only):
render_cell formats floats to `float_digits` (default 6, `--digits`) with the column's unit;
templates (base/index/row, extending `default:`) shorten content_id columns with CSS, add a home
page (per profile: counts + latest runs) and run pages (the run's exposures, up to 500, + sidecar
excerpts). Driven by the `plugins: {labcatalog: ...}` block browse.py writes per database (table
names, run/exposure columns, ordering); databases without it are untouched. Excerpts come from
profile `browse.run_page.sidecars` ([{sidecar, path?}], run scope only): resolve copies them into
`run_sidecar` (refreshed when the link's content or form changes), so pages never read the raw DB.
Run pages' exposure columns: `browse.run_page.exposure_columns`, and per test type
`browse.run_page.test_types: {speckle: {exposure_columns: [...]}}` (by the run's `test_type`; a
concept's name shows its _min.._max as one column). MAGIS speckle runs show the motion stage
position (user, 2026-12-30: it is what matters in them). Display only, no re-resolve.
Datasette 0.65 quirks: extra_template_vars must return an (async) function, not a dict of
awaitables; render_cell is not called on PK link cells, and a plugin value replaces Datasette's own
unit rendering. Plots and analysis (PTC, QE, ...) are not part of labcatalog: they are done in the
external analysis tool eregion, which reads the catalog. Downloads link to a separate data
server (`--data-url`, below); image previews are not built.
Presence and charts: scan stores `file_path.present` (annex: content fetched); resolve
compares it with `resolution.present` and, when a file was fetched or dropped, only updates the
generated tables (`presence_changed`, no re-resolve): `content_present` in `<p>__files`,
`n_present` in runs/exposures (LAYOUT 5). Datasette shows "✓ present" / "not fetched" and greys
unfetched paths. charts.py (`Dashboards`) writes datasette-dashboards config into the metadata
(extra `charts`: datasette-vega 0.7 + datasette-dashboards 0.8, both Datasette 0.65; Python
3.11+; datasette-plot needs 1.0a): per profile `<p>-run` (numeric core concepts per file vs
timestamp for one run_key, colour image_type; files by image type and presence) and `<p>-runs`
(SQL-binned histogram per concept over all files, each run's [min, max] over time, files per
run; split/filter by test_type, optional clause `[[ AND "test_type" = :test_type ]]`). Profile
`browse.plots` {concepts, color, group} or false. Run pages link "plots of this run" and the
home page "plots over all runs" only when datasette_dashboards is importable. Checked on OPMD. `labcatalog package
--no-presence` drops the presence columns from the copy (file_path/resolution `present`,
content_present, n_present; before guide and metadata, so neither mentions them; the profile's
content_present facet is skipped silently, the run dashboard's files chart loses its presence
split): for standalone packages with no file content. Checked on an OPMD package.
Packages (package.py, `labcatalog package --db X --out DIR [--name N] [--raw-db R] [--archive]
[--full]`): a self-contained read-only copy to serve without the checkout, profiles or raw DB.
DIR is a Datasette configuration directory (`datasette DIR`): `<name>.db`, optional
`<name>_raw.db` (VACUUM INTO), metadata.yml and catalog_guide regenerated from the copy for
`<name>` (metadata is keyed by DB name, so a renamed file would lose it), inspect-data.json
(counts + sha256: Datasette serves immutable, no count scans), manifest.json (version,
per-profile config sha256 and files per variant, generated tables + rows, sources, plugins,
slim, file sizes/sha256), README.md; all files journal_mode=DELETE. Slim by default: leaves out
`condition` (+ its 2 indexes) and the `file_concepts` view, copying the kept tables through an
ATTACHed file in one read transaction (consistent snapshot, never needs room for condition;
indexes built after the rows); `--full` = VACUUM INTO of everything. condition + indexes are
~62% of the OPMD catalog (1.39M rows, each repeating content_id/profile/concept; text values
only ~12 MB). OPMD master: slim 303 MB (66 MB tar.gz) in 2 s vs 786 MB full; real DTU slim 13.5 MB
(2.3 MB tar.gz), full 38 MB. Served from the unpacked package with home and run pages intact. A package
is a snapshot: update the live catalog and package again (it cannot be updated by itself).
Tiled spike (extra `tiled`, Python 3.11+, Tiled 0.2.25; `labcatalog tiled --db X [--raw-db R]
[--sources S | --root D] [--public | --api-key K]`): `locate.py` `ContentLocator` maps content_id
-> a local file over the given sources in order (file_path rows + `Backend.local_path`: posix
file, annex object if present); takes a `(sql, args) -> rows` function so a server uses its own
thread-safe connection (`LabCatalog.locator` passes the catalog's). `tiled_tree.py`: lazy
Mapping containers computed with SQL on request (Tiled's MapAdapter lists every key at init):
`/<profile>/<dirs>/<run>/<file name>/<HDU>` (runs nested below the profile's common directory
prefix) and `/by_content/<content_id>`; run / file metadata = generated-table rows; HDUs from
the raw DB named by EXTNAME (`PRIMARY`; repeats `-<index>`). Image HDUs are arrays: shape/dtype
from stored cards (extract stores compressed HDUs with the image header, NAXIS/BITPIX, not ZNAXIS;
BZERO 2^15/2^31 -> uint16/32), pixels read with astropy `section` (only the slice), chunks of
<= 16 MB of rows; HDF5 files (kind `group` at HDU 0) nest by path (`H5Group`), numeric datasets are
arrays (`H5Array`, h5py, shape/dtype from the reader's pseudo-cards; 2026-12-31); tables and header-only HDUs = containers with header metadata (table data not
served). Files whose headers were read but that no resolve covers (no profile, or one with no tables) are
under `/_unprofiled/<source>/<dirs>/<file>` and in by_content (user, 2026-12-30: Tiled must work
without a profile; a single scan+extract+serve command is not wanted yet). Finding them passes
over every file, so it is done lazily, once per catalog change (`CatalogTree.bare`).
`--present-only` (`from_config` arg `present_only`; user, 2026-12-31) lists only contents with
`file_path.present` at the server's sources (temp table `here`, refilled per catalog change); paths
do not change and by_content links still answer. by_content lists `<file name>~<content_id>` (plain
ID accepted too): Tiled 0.2's web pages show only an entry's key, their spec/`columns` settings do
not work (they compare spec objects with text and miss `metadata.selected`).
Reads with a step along the last axis fetch the pixels between and skip after (`_read_section`):
astropy's `section` reads an uncompressed image pixel by pixel for them (1.2-5 s against 2-40 ms).
Missing content -> HTTP 404 naming where the file is listed. Search Eq/Comparison/In
on runs (profile node) or files (run node) by generated-table columns; the Tiled client
addresses search results by path from the profile, so profile nodes also take flat run keys
(`/` as `~`). Only the default sort ("_"). Profiles' run keys cached, reloaded when
`PRAGMA data_version` changes (a resolve elsewhere). Checked on real OPMD (16 Segment amps,
uint16) and DTU (compressed amps uint32 via BZERO) against astropy, over HTTP with an API key
(401 without). 2M synthetic files / 20k runs (in-process client): navigation, run listing, file
metadata, searches 10-40 ms; by_content exact count 0.3 s (kept until the catalog changes; a lower bound via
`lbound_len` cut listings at 101-200 entries), offset 1M 0.5 s. Profile nodes also take whole run keys with `~` (links from
Datasette). `labcatalog datasette|package --tiled-url URL` (plugin block `tiled_url`; nothing
without it): files-table paths get a "Tiled" link (render_cell gets `row`), file and run pages a
"Pixels (Tiled)" section (by_content / whole-run-key URLs + Python snippet); links never carry a
key (a browser visiting any Tiled API URL with ?api_key= once gets a tiled_api_key cookie; the
API root does not set it). Public install (user: anonymous browse is not wanted, data volume):
Tiled config file with `tree: labcatalog.tiled_tree:from_config` (args db, raw_db, sources |
root, source) and Tiled's own authentication (OIDC/SAML/LDAP/PAM, per-user API keys, access
policies); checked with DictionaryAuthenticator (anonymous 401, login reads pixels, user API
key, bad password 401). Open for deployment: who may log in (access policy), rate/bandwidth
limits (Tiled has none: reverse proxy), Datasette has no login (metadata incl. notes is public
unless proxied). Not done: table data, keyset paging, downloads.
Sidecars (sidecars.py): a profile declares `sidecars: [{name, rel_path, parser, scope}]`; scope
`run` = rel_path in the run directory (run_key), `file` = rel_path a template over the file's
fields + `{stem}`/`{name}`; time-window joins not built. `extract` (after headers) reads each one
once per content: hashed, catalogued as an unprofiled file, parsed into the raw DB `sidecar` table
(content_id, parser, tag = plugin:version; failures recorded and retried), linked in the catalog
`sidecar_link` (profile, name, target = run_key or file content_id). Parsers come from
`PluginRegistry.add_parser`; core: yaml (unknown tags as plain data: older DTU metadata.yml has
`!!python/tuple` pairs), json, text (lines). Everything parsed is kept by default; a declaration's `drop: [dotted.path, ...]` (`*` = any key
or item at one level) removes parts, `drop: all` keeps only the link (no parser needed). Stored
key = form = parser + `~<hash of drop list>` (or `~all`), in the `parser` columns of raw `sidecar`
and `sidecar_link`; forms no link uses are pruned after each sidecar pass (failed parses stay);
the per-file resolve hash covers (content, form, tag). A mapping reading a dropped path fails at
plan time. dtu_v0 drops file_manifest (real: 2,080 -> 1,481 KB for 12 runs; archon_config ~110 KB
per run, kept). Concept source `{sidecar: NAME, path: a.b.0}` (a
mapping/list gives one value per key for a qualified concept); the generic `fallback:` option tries
another mapping when the first gives none. Undeclared sidecar names fail at plan time. A file's
stored hash covers the content + parser tag of the sidecars its plan reads, so a changed sidecar
re-resolves its run. Concept source `{present: NAME}` (bool concept): whether the declared
sidecar's path is in the scan's file list (any source), so an unfetched annex sidecar counts as
present and `drop: all` suffices; the file hash covers the presence. Per-run `overrides:`
(concepts/overrides.py; `runs` = run keys or globs, `set` = values in the concept's unit, null
clears, unqualified concepts only, `why` required; later entries win): applied before dependent
`concept.X` exprs, recorded with the reason in catalog table `run_override` (run pages show it);
the file hash covers only the entries matching its run, so editing one re-resolves only its runs;
run keys matching nothing warn (not with a source-filtered resolve). dtu_v0: back_bias falls back to the filename `vbb` (VBB sweeps), then metadata.yml
test_metadata.backbias_volts (fills the 8 superflat flats). Run plan: `plan_*` concepts read
test_metadata as recorded (n_biases, n_images, n_pairs, min/max_etime, etime, etime_illum,
tdi_time_us, llel/ser_bin); each variant unmaps (`concepts: {X: null}`) the keys its test type
does not record (surveyed over the whole checkout). Sweep lists (VBB_arr, IPhi_arr, VRDarr/OGarr,
Temp_arr, etime_arr) are not concepts: each frame's point is in its filename (on the 4 resolved
VBBsweep runs the 16 filename vbb values equal VBB_arr) and the plan is on the run page. Real DTU checkout: 12 runs' metadata.yml (~170 KB parsed each:
the Archon config dominates) + procedure logs. Old DTU metadata.yml (VBBsweep 2026-06/07):
archon_config is a list of [key, value] pairs (newer: one KEY=value string), test_metadata has the
sweep (`VBB_arr`, `etime`, `n_images`, `llel_bin`, `ser_bin`).
Small tables a profile declares (`tables:`: extname, key column, label column, columns, max_rows)
are read by `extract` in the same pass as headers, by column name, into the raw DB (`table_data`
-> content-addressed `table_blob`: the same Archon table repeats per amp and across an exposure's
8 files, so 256 DTU files hold 34 distinct tables). `table_extraction` records the spec hash, so a
new or changed spec re-reads only tables; failed reads are retried and keep the headers. Discovery
sees each table as a pseudo-scope `<EXTNAME>.rows` with keywords `<row key>.<column>` (e.g.
`XVN1.Vmeas`, label as comment): DTU setpoints (Vset, Iset, enable) come out constant per run,
measured Vmeas/Imeas per file and shared by the 8 slots of an exposure.
Profiles: `archon_base` <- `dtu_v0` (all DTU test types: path/filename fields, derive, variants per
test type, sidecars, timing notes) and `archon_base` <- `opmd_teststand` (first version: paths,
core concepts, OD/RD/OG voltages as `pattern:` sources (48 qualifiers), back bias setpoint +
measured, raw light flags (MONOWL, LIGHT, LED_ENABLE, LAMPCUR) as profile concepts, metadata.json
`name`/`notes` as run_name/run_notes, `run_complete` = metadata.json present (master: 23 of 458
runs without one), override illumination_pattern `mtf_usaf` for sflat_550/1/20201118-163730 (test_type stays
superflat, decided by the user; the USAF
projection); illumination concepts via `cases:`, below). On the 42 local frames,
`check` finds only era gaps (no LIGHT/LAMPCUR in 2018 lambda, no MONOWL or LED_ENABLE before 2020).
Profile `browse.home.run_columns` picks the home page's latest-runs columns (opmd: notes). Run keys stay whole
(full repo-relative directory: the same at every source), but Datasette shows them without
`run_prefix` (profile `browse.run_prefix`, else the directories all the profile's runs share,
written into the plugin block by browse.py; OPMD: `Oxford/CCD/E2V-CCD250-034/`), full key on hover;
links/filters/exports keep the whole key. The runs table's key is Datasette's row link, so the
plugin ships `_table.html` (0.65 copy) calling `labcatalog_pk` for pk cells. Scan reports `UNPARSED` files that match a profile but none of its
path/filename patterns.
Code is class-based (see the layout table in docs/architecture.md): `LabCatalog` (app.py) is the entry point and the CLI
only parses and prints; config/storage/stages are classes (`SourceConfig`, `ProfileSet`, `Catalog`,
`RawHeaderStore`, `Scanner`, `Extractor` with pluggable `HeaderReader`s, `Discoverer` -> `Registry`);
backends, readers and named functions come from `PluginRegistry` (entry points `labcatalog.plugins`).
Stateless value helpers (discover/values.py, identity.py) stay plain functions.
Tests: `pytest` (synthetic DTU-shaped FITS; the POSIX symlink test skips on Windows without privilege).
CI: GitHub Actions (.github/workflows/tests.yml; repo github.com/COO-Detectors/labcatalog,
remote `github`): `uv sync --locked`, Ubuntu Python 3.12/3.13/3.14 + Windows 3.13
(continue-on-error; passing since 281527c, kept optional by the user: Windows support is
nice to have, the server never runs there). Python >= 3.12 required (decided by the user,
2026-12-24). Version from git tags via setuptools-scm (`_version.py` generated, gitignored;
fallback 0.0.0); first tag v0.1.0a1 (alpha). Re-run `uv lock` after
changing dependencies, or `--locked` fails in CI.
Static checks (decided by the user, 2026-12-25): ruff lint (E, F, W, I, B, UP; 110 columns) and
mypy (default strictness, `src` only), configured in pyproject.toml, tools in the `dev` extra, a
required CI job (`static`). Run `uv run --no-sync ruff check .` and `uv run --no-sync mypy`
before committing. No auto-formatter and no pre-commit hooks. contrib/magis is excluded from ruff
(the exporter must stay byte-identical to the DAQ copy).

Learned from real DTU data (D:/testdata/DTU_dettest2, a datalad/git-annex repo):
- Annex keys are **MD5E**, so content_id needs hashing (`on_other_backend: compute`). On Windows
  (core.symlinks=false) annexed files are 152-byte files holding the link text; the annex backend
  recognises those and unlocked `/annex/objects/` pointers. Rel paths are POSIX everywhere.
- The PTC fixture (`DTU_fullfp_bringup/PTC/SCI/20261007-200849`, ~52 GB) lives on the `deimosdev`
  remote (needs campus network/VPN). Present locally: 15 files from fixtures/fetch_dtu.txt (all but
  slot 1 flat_3.000_0 and slot 5 flat_0.485_0, which did not arrive).
  4 more real DTU darks in Documents/work/DEIMOS/leakage_results (run zero-config).
- Header quirks: a ~25-card block duplicated in the primary HDU, `ILLUM` both 'False' and 0
  (conflicting duplicate), numbers as padded strings (SEQNUM, VBB, etime_illum), HIERARCH mixed case,
  `MJD-0BS` (zero, sic). Per amp: CompImageHDU (AMPE, AMPF; TAPCHAN/TAPLR/DETSEC/BIASSEC per amp)
  followed by ARCHON_BIASES and ARCHON_CLOCKS bintables. 2025 files differ (ARCHON_RAW, one table set).
- Bias/clock **voltages are table rows** in ARCHON_BIASES, not cards: 67 rows keyed by `name`
  (XVN1, HVLC10, ...; `label` often empty), columns Vset, Vmeas, Iset (mostly NaN), Imeas, enable,
  order. ARCHON_CLOCKS: 36 rows keyed by `label`. Both declared in dtu_v0 `tables:`.

## Second fixture: opmd_teststand (Oxford OPMD, different DAQ)
D:/testdata/opmd_teststand: git-annex, **SHA256E** keys (content_id from the key, no hashing), 112k tracked
files, one device `Oxford/CCD/E2V-CCD250-034/{testtype}/{n}/{YYYYMMDD-hhmmss}/`. Filenames
`E2V-CCD250-034_{testtype}_{imtype}_{NNN|level}[_flat1|_{wl}nm]_{YYYYMMDDhhmmss}.fits`. 28 raw frames from
fixtures/fetch_opmd.txt present (2018-2024: dark, fe55 x2, flat PTC 2019/2020/2021, lambda, sflat, trap),
plus 94 speckle `reductions/` products already present (they pollute zero-config discovery: a profile
needs to exclude or separately match `reductions/`).
How it differs from DTU (each difference is profile material):
- Layout: primary + 16 amp HDUs `Segment00..07,10..17` (CHANNEL, DATASEC/DETSEC/BIASSEC, AVERAGE,
  STDEV), tile-compressed in 22 files and plain in 5; then **header-only image extensions** holding
  conditions: `CCD_COND` (measured V_/I_ per amp: V_OD1..16, V_OG*, V_RD*, I_*), `SS_OXTESTCOND`
  (setpoints `V_OD{n}ST`, `V_GD{n}SET`, `V_BSSST`, clock rails VIPH/VPRH/..., photodiode DIODE_R + cal,
  LAMPCUR, PUMPPRES, `J_EN`), `SS_OXTIMING` (LIGHT, LED_ENABLE, PDELAY, ...), `TEST_COND` (pressures, heaters).
  `spectrum` frames: no amps, an `SS_OXSPEC` table (wls, amplitude).
- Voltages are **per-amp header cards** (setpoint and measured in different HDUs), where DTU has table
  rows: the `bias_voltage` concept needs keyword-pattern mappings with the amp/name as qualifier.
- Exposure time is `EXPTIME` directly (DTU: sums of s/ms cards). The filename level is EXPTIME rounded
  to 2 dp (`001.49` <-> 1.488), whereas DTU's level is lit time exactly: same field name, different meaning.
- Image type in `IMGTYPE` (BIAS/FLAT/DARK/FE55/PPUMP/SPECTRUM); test type in `TESTTYPE`; temperature
  `CCDTEMP` measured + `TEMP_SET` setpoint; back bias `VBB`.
- Wavelength `MONOWL` (nm) only from ~2020; it is recorded on darks too (monochromator position, light
  off), so it means "wavelength" only when LIGHT/LAMPCUR say the light is on. The 2018 lambda run has no
  MONOWL: wavelength is only in the filename (`_300nm`).
- DAQ quirks over time: 2018 lambda `SEQNUM='000_300nm'` (filename fragment, so SEQNUM is `mixed`);
  sflat `TESTTYPE='SFLAT_%03D'` (unformatted template); 2018 fe55 has no EXPTIME and no SS_OXTIMING.
- Sidecars: `metadata.json` and `git_repo_patch.patch` per run (some in plain git, some annexed).
Local Linux checkout (~/dettest_data/opmd_teststand, branch `adjusted/master(hidemissing)`: only
what the local annex server holds, so most Windows fetch-list runs are absent; no `.git/annex` until
git-annex runs, hence `_is_annex_repo` checks the git-annex branch too). Now on `master`: 112,262
files, 110,487 frames in 458 runs (flat 95, trap 213, speckle 65, superflat 41, fe55 18, lambda
12, dark 10, spot 4; 2017-2024), scanned in 36 s. The hidemissing branch also hid metadata.json
files, so its "runs without metadata.json" were mostly not real: on master 435 of 458 runs have
one (240 fetched), 23 do not (2017-2024, all test types). The 2017 lambda run has compressed
copies (`*.fits_compress`, one `*_compress.fits` that scan reports UNPARSED). 42 frames over 10
runs (2018-2024, one per test type) extracted zero-config; what they show:
- Every frame: primary + 16 Segments + CCD_COND + SS_OXTESTCOND + SS_OXTIMING + TEST_COND. No `VBB`
  card: back bias is `V_BSSST` (setpoint, SS_OXTESTCOND) and `V_BSS` (measured, CCD_COND); the run's
  `metadata.json` has `VBB` too. Setpoints `V_{OD,RD,OG}{n}ST`, measured `V_{OD,RD,OG}{n}` and
  `I_*{n}` (n = 1..16, the CHANNEL of Segment HDUs). Card sets vary by era (2018: SS_OXTIMING empty).
- **IMGTYPE is the readout kind, not the illumination** (user): BIAS = no integration, FLAT = an
  integration, with or without light, so dark-test frames are FLAT by design (`dark/1/2018...`,
  and `flat/1/20211127-164640`, a dark PTC: metadata.json light/led False). Whether a frame was lit
  is a separate question (illumination, below). TESTTYPE stays `SFLAT_%03D` through 2024; the sflat
  wavelength is only in the path (`sflat_460`), and `sflat_550` was the LED in 2019 but the lamp in 2020.
- **Two light sources** (user): a QTH lamp through the monochromator (`LIGHT`, `LAMPCUR`; `MONOWL`
  means something only for it) and an LED source with fixed red/green/blue wavelengths
  (`LED_ENABLE`, 2020+). metadata.json `light`/`led` agree with LIGHT/LED_ENABLE where both exist;
  before 2020 LED use is only in metadata.json (`led: True`, e.g. trap/temps 2019, header LIGHT=0);
  2024 runs have `led_channel`/`led_power` instead, and the 2024 sflat_460 frames say LIGHT=1,
  LED_ENABLE=0, LAMPCUR=0, MONOWL=0.0. 2018 dark frames: LIGHT=1 with LAMPCUR=0 = lamp selected
  but no current, i.e. dark (user). MONOWL is also set on biases and fe55 frames (950), so it is a
  wavelength only with the lamp on and current flowing.
- Segment `AVERAGE`/`STDEV` cards mean little (user): this DAQ likely averaged overscan in with
  the data in some HDUs. Do not use them to decide illumination.
- **Illumination checked by the user opening frames** (2026-12-24):
  - 2024 sflat_460 flat: lit, blue (CV-LS LED; LIGHT=1, LED_ENABLE=0 in the header).
  - 2020 sflat_550/1/20201118-163730: lit, but **not a superflat**: an MTF test pattern projected
    through a third optical system (the projection system). Only clue: metadata.json notes
    "gate width USAF" (USAF resolution target); headers say LIGHT=1, LAMPCUR=4.4, MONOWL 550.
    The other 2020-11-18 sflat_550 runs' metadata.json are not fetched yet. The 2020 spot run
    (notes "gate width BFE tests", LIGHT=1, LAMPCUR 10.6) may be the same projector: unchecked.
  - 2019 trap/temps flat: lit by the **fixed green LED used before the CV-LS was installed**
    (looks blue in the viewer); header LIGHT=0, no LED_ENABLE, metadata.json `led: True`. The
    ppump frames are lit then pocket-pumped (dipoles visible).
  - 2018 dark/1 frame: dark, light leaks only (LIGHT=1, LAMPCUR=0).
  - 2020 flat PTC (flat/1/20200316-175238, LED_ENABLE=1, LIGHT=0): lit, green (LED).
  - 2020 spot run (spot/1/20201119-054837, LIGHT=1, LAMPCUR 10.6): lit through the **spot
    projection system** (metadata.json name `SpotPTC`, notes "gate width BFE tests").
  - 2018 sflat_%03d (LIGHT=1, LAMPCUR 10.5, no MONOWL; metadata.json wavelength 500): lit, green.
  - 2018 lambda/1/20180903-191818: a **QE scan** (flats differ by wavelength). Lit; the 990 nm frame
    does not look like 990 nm to the eye (probably throughput), but the metadata is right.
  - 2021 dark PTC (flat/1/20211127-164640, all flags off, 276 s): dark by intent, but light leaks
    are strong enough that it looks lit. "Dark" = no source on, not zero signal.
  - Speckle runs (not fetched yet) are lit by a **laser**.
  - Many CCD250-034 outputs are broken (rough campaign): some amp HDUs hold data that makes no
    sense, so per-amp values from this device need care.
- LED runs before 2024 (no `led_channel` in metadata.json; it first appears 2024-02) used the
  fixed green LED, not the CV-LS (user, 2026-12-24): 28 runs 2020-03..2021-11 among them.
- LED source: SCHOTT ColdVision CV-LS RGBW, four channels: red 625 nm, green 530 nm, blue 460 nm,
  white (6300 K). Vendor sheets order them R, G, B, W; `led_channel: 3` + notes "color blue" fits
  1-based R,G,B,W order (inferred, unconfirmed). Directory names say 460/525/550, not 530.
- **Illumination model (decided with the user; built: vocabulary light_source,
  illumination_pattern, wavelength, bandwidth, color; the OPMD rules in opmd_teststand.yml agree
  with all 9 frames checked by eye):** two axes. `light_source` = what emits
  (text: `none`, `monochromator` (QTH lamp through the monochromator), `led`, `laser` (OPMD
  speckle), `fe55` (name the radioactive source so its X-ray lines are known); profiles may add
  values; which LED (pre-2020 fixed green vs CV-LS channel) is a profile field) and
  `illumination_pattern` = the structure on the detector (text: `flat`, `spot`, `mtf_usaf` (USAF target; other MTF patterns get their own values),
  `speckle`, ...; empty when dark), set by the optical path (flat field, spot projector, pattern
  projector). E.g. the 2020 spot run = monochromator + spot; the 2020 "sflat_550" = projector
  pattern mtf_usaf. Spectrum (revised by the user 2026-12-24): `wavelength` (nm) = the centre of
  any narrowband source **when it is reasonably known**: the monochromator setting, a laser line,
  an LED's nominal peak (e.g. CV-LS 625/530/460 nm); `bandwidth` (nm, FWHM) likewise when known
  (OPMD records none). `color` (text: `red`, `green`, `blue`, `white`, `far_red`, ...) = a loose
  label for when the wavelength is not reasonably known (the pre-2020 fixed green LED; DTU
  LED='GREEN'/'FAR_RED'); it may be set alongside a wavelength too. All three empty for dark
  frames and fe55. LED channel/power and lamp current stay profile fields. A dark is
  `image_type` FLAT + `light_source` none. OPMD light_source rule: led if LED_ENABLE=1 or
  metadata.json `led`/`led_channel` (pre-2020 only there); monochromator if LIGHT=1 and LAMPCUR>0;
  fe55 for fe55 test frames; else none. Draft: the image check shows header flags alone cannot
  tell the projector from the lamp, nor the 2024 LED from the lamp (LIGHT=1 for both), so the rule
  also needs metadata.json (notes, led_channel) and era.
- **Photodiode** (SS_OXTESTCOND, runs with `DIODE_*` cards only: seen 2018 dark/superflat/lambda,
  2020 flat PTC, 2024 superflat; not 2019 trap, 2020 spot/USAF, 2021): `DIODE_SN` (1745, 1613 in
  2024), `DIODE_A` 0.835 (area, cm2), `DIODE_T`, `DIODE_CALD`/`CALT` (2024), `DIODE_R` = responsivity
  (A/W) at the set wavelength (Si curve: 0.228 at 450, 0.495 at 720, 0.446 at 990 nm; constant within
  a run, biases included). `J_EN` = light energy on the photodiode during the exposure (J; user;
  scales with EXPTIME, probably charge / DIODE_R): mapped as opmd `photodiode_energy`. 3.402823e+38
  (float32 max) = no reading (dropped via `map`); biases/darks near 0 or negative (2024 bias
  -3.7e-6 J, larger than that run's lit frames). No photodiode current card in frames or
  metadata.json; spectrum frames' SS_OXSPEC header has `PD_AMPS` (+ PD_TEMP/AREA/SERN/CALDATE).
  Spectrum frames: no amps, SS_OXSPEC table of 2048 rows (wls 173-1118 nm, amplitude); the one
  opened (flat/2/20211105-142754, MONOWL 449.98) peaks at 447.5 nm, ~8.5 nm FWHM, with
  single-sample drops to 6151 beside the peak (artefacts). All 620 are in `flat/2/` runs named
  `FF_with_spectrum` (2021-11, notes "resistivity long flatfield, wl=..., VBB=..."): lamp 10.5 A,
  `led: False`, `light: null`, 20 spectra per run; light_source monochromator by rule. Those runs'
  ~5.7k flats stay undecided until their headers are extracted (no plan light flag).
- Pocket-pumped frames (OPMD IMGTYPE=PPUMP: lit, then pumped) are their own image type; the user
  suggests image type deserves shared vocabulary values (e.g. bias, flat = integration, ppump),
  not only each instrument's strings.
- Filename number: EXPTIME for flat/spot/speckle (`002.51` <-> 2.506 in 2020, exact 3 dp `275.862`
  in 2021), else SEQNUM (sflat, fe55, trap). Lambda 2018: SEQNUM `'000_450nm'`, MONOWL set.
- metadata.json (0.8-53 KB): run plan (name, test_type, notes, npairs/min/maxexptime, nbiases,
  nframes, inttime, wavelength, lampcurrent, light, led, led_channel/power, VBB, metaparam_keys) +
  `files` (the run's file list: drop it, as DTU's file_manifest).
- **Requirement (user): the opmd profile must catalog metadata.json `notes`** (with `name`), as run
  concepts in `<p>__runs` and on the Datasette run page (`browse.run_page`). The notes are often the
  only record of what a run was for (e.g. "gate width USAF" = a projected MTF pattern, "resisitivity
  dark PTC data", "speckle superflat run, VBB 0.0, color blue"): a human browsing runs needs them.
  Keep the text verbatim (typos included). Not every run has metadata.json (some only
  git_repo_patch.patch): a missing note is empty, never an error.
- **A run without metadata.json usually did not finish or errored out** (user): the DAQ writes it
  at the end. So its absence is information: the opmd profile should show it on the run (e.g. a run
  concept such as `run_complete` = whether the run's metadata.json exists): built (`present:`
  source). On master 23 of 458 runs have none, 2017-2024, e.g. sflat_550/1/20201118-163016 (12
  frames, just before the USAF run) and speckle/1/20240301-150610.
Annex forms seen here (all handled by backends/annex.py, tested in test_extract_discover.py):
- Raw files are **WSL symlinks** (reparse tag 0xA000001D): Windows cannot readlink/open them, so the
  backend reads link targets from the git index (`ls-files -s` + `cat-file --batch`).
- Older entries hold pointer text `/annex/objects/<key>\n` in symlink mode; the object is then found
  by key in a one-time listing of `.git/annex/objects`.
- Names with `:` are stored by WSL on NTFS as U+F03A; some git paths already contain U+F022 (an older
  Windows mapping of `:`). Rel paths keep git's spelling; the disk spelling is only used to open.
- Windows git-annex `find` cannot see the WSL symlinks; use `whereis` on explicit paths, or fetch in WSL.
Zero-config scan of the whole repo takes ~1.5 min on Windows.

## Third fixture: MAGIS-100 science cameras (profiles/magis.yml, HDF5)
~/dettest_data/magis_testdata: datalad/git-annex, **MD5E** keys (unfetched files get
provisional `annex:` IDs: all 4,173 camera contents resolve headerless in ~2 s), acquired with OPMD_dh (aravis) on
pplxdaq30 (Oxford). Two forms exist (user): with YAML sidecars written from the OPMD_dh database,
and without (paths, filenames, HDF5 attributes only). Since 2026-12-24 the
checkout has 388 per-run `magis_run.yml` (plain git files), not mapped by the profile yet
(dh_meta/*.yml are procedure/component definitions, not per-run).
- 4,903 files: 4,176 camera `.H5` under `cameras/<testdir>/<serial>/[<subdirs>/]<run>/`
  (bias, dark, superflat, PTC_Continuous, PTC_Flash, QE, MTF, microplastics, etalon, misc; 7
  cameras), 311 lens OTF `.H5` under `lenses/OTF/<lens>/<run>/` (other filename grammars, not
  matched yet), 361+ `procedure_log.txt` (one per run; annexed), `dh_meta/` YAML.
- Filenames `<procedure>-<step>-<sub>_<YYYY-MM-DD_HH-MM-SS>.H5`: one file = one procedure step
  (e.g. 10 frames at one exposure time); sub always 0. Procedure != testdir for microplastics
  (MAGISMTF), etalon and misc (MAGISDark). Run directories may sit in named subdirectories
  (POE_test/direct_power, old/testing, _first_attempts, noTarget).
- **Times:** the run directory is the procedure start in **UTC**; the filename and
  procedure_log.txt are **local (Europe/London)**, the filename being when the file was written
  (after its last frame); frames' `system_timestamp` = Unix ns UTC. Checked on one run
  (microplastics/231800583/2025-04-14_08-59-37). Hence the generic mapping options `epoch:`,
  `format:` and `tz:` (all times stored as naive UTC).
- HDF5 layout (2 files present, 147 MB each, 4504x4504 uint16 gzip): root attributes
  `Camera/*` (exposure_time_us, gain, black_level, sensor_temperature degC, serial_number, model
  TRI204S-M, pixel_format Mono12, framerate, acq/trigger mode), `Chiller/*`, `Temp_controller/*`
  (TEC setpoint + PT100: not the sensor), `Power_meter/*` (power W, wavelength = the meter's
  responsivity setting, 200 nm here, responsivity), `Motion_stage/*`, `_File/*`; units as sibling
  `<name>_unit` attributes (a DAQ convention: profiles state units, the reader keeps them as
  cards). `arrays/Image_NNNN` = one dataset per frame with per-frame attributes (Camera/power,
  pressure, sensor temperature, TEC current/voltage, system_timestamp); `experiment metadata`
  group (procedure_uuid, power meter detector model/cal date); `tables/Radiometry/Power (W)`
  (power-meter time series). Root `system_timestamp` = the last frame's.
- procedure_log.txt lists each step's parameters (`{'gain': 0, 'exposure_time': 10000,
  'nframes': 10}`, exposure in us), the procedure UUID, and "turning off LED". A log-parser
  plugin was set aside (user, 2026-12-24): the plan is to tidy the OPMD_dh database on the DAQ
  machine and generate the real per-run YAML sidecars (the first form), then map those.
- DAQ machine survey (pplxdaq30, read-only, 2026-12-24): the DB is
  /localdata/magis/magis_db/db.sqlite (OPMD_dh SQLAlchemy schema; 835 procedures, 8,645 steps,
  6,132 artifacts). Code: OPMD_dh (DB/HDF5/YAML), OPMD_acq (fills the DB, names the HDF5
  metadata), magis_foxtrot (C++ hardware setup: LED controller, monochromator + lamp supply,
  power meter, spectrometer, stages, chiller, Peltier, camera; no laser). Procedure status is
  TODO everywhere (real outcome only per step), artifacts metadata empty, 152 procedures name
  a type_name with no procedure_types.class_name; OPMD_dh's own `dhtool ingestdb` export
  rebuilds paths from stale patterns and would write operator names/emails, so it is not used.
  Standalone exporter (decided by the user): contrib/magis/export_run_sidecars.py (read-only
  DB, writes `<artifact_path>/magis_run.yml` under --out; run, summary, steps, files keyed by
  stem; derived run status; no operators; times written ISO with Z). Trial on a copy of the
  real DB (2026-12-24, /tmp/labcatalog_export_trial on pplxdaq30): 299 sidecars for the runs
  in magis_testdata, 3.5 MB; DB times are UTC (`YYYY-MM-DD HH:MM:SS.ffffff`, create_time =
  run directory name; filename times, London, fall inside their step); step seq is 0-based
  and equals the filename's first number (second = file index in the step) for all 3,768
  files; 39 listed files missing on disk (2 runs). Not yet in magis_testdata (user decides),
  and the magis profile does not map it yet (a file's own step plan needs a key path with the
  file's stem, e.g. `files.{stem}.plan.exposure_time`: not supported yet). Decided by the
  user (2026-12-24): MagisDark/MagisBias are the renamed MagisDarkTest/MagisBiasTest (OPMD_acq
  986724d; watch for inconsistencies; parameter names differ in older runs), mapped in the
  exporter with `matched_via_old_class_name`; sidecars live in a separate folder for now,
  pplxdaq30:/home/weatherill/Documents/magis_sidecars/runs (299 runs; made before the UTC Z
  change), to be integrated into the data repo later. Since then: 47 runs moved by hand
  inside magis_testdata (e.g. `cameras/MTF/<serial>/old/testing/<run>`) exported at their
  current path with a `moved:` block (346 in all; exporter `--locate`); 17 runs exist only as
  annex objects with no tree path (found via HDF5 procedure_uuid; **never `git annex
  dropunused` magis_testdata**): their links had been dropped by git-annex sync commits
  (58f5db671 2025-02-25, 830e204aa 2025-11-23) and are restored in f2027c931 (2026-12-24,
  synced to this checkout; being copied to the Oxford cluster). 203 MagisMTF runs (431 files;
  MTF/230300156 2024-11-25..2025-02-27, MTF/231800583 incl. noTarget 2025-04-10..15,
  microplastics 2025-04-11/14) are recorded in the DB but found nowhere: not on pplxdaq30, its
  home backups or this checkout's history; search set aside (user, 2026-12-24); the live
  /home/woodd on pplxdaq30 is unchecked (not readable from that account).
  Exporter now `magis-dh-run/2` (one merged version, from the DAQ session's script + UTC Z
  times + files_missing_in_repo): adds operator name/institution (user asked; emails only on
  request), a fixed run.location "Oxford University OPMD Lab" (user, on the DAQ side), device
  record, artifact types. All 363 sidecars on pplxdaq30 regenerated with it (sha256
  586268de..., 2026-12-24, user-approved): times ISO with Z; files_missing_in_repo=42.
  Then (script ceec202a...: operator names lose trailing commas, `--skip-no-files`) the 363
  are committed in magis_testdata (257519db1) and 14 speckle runs from a second database
  (copied from pplxdaq13) in a793d3fd1. run.id is only unique per
  database (source_db differs): key MAGIS sidecars by run.uuid. Script now 80e86f4d...
  (one sidecar per folder: shared_folder_skipped; --locate follows runs whose stored folder
  holds none of their files): 377 sidecars in all.
- **Illumination (user):** sometimes an LED, sometimes a laser, and the monochromator on QE.
  Evidence (2026-12-24, all 361 procedure logs + the fetched sample, one file per test type):
  QE files record the source in headers: root `illuminator/*` (QTH_AmpPreset/AmpLimit/
  LampHours, monoch_wavelen nm, monoch_grating, monoch_filter) and per frame `QTH_Amps`,
  `QTH_Watts`, `monoch_shutter`; no other test type has light attributes. Every completed run of
  MAGISSuperflat / MAGIS_PTC_Continuous / MAGIS_PTC_Flash / MAGISMTF (microplastics included)
  ends "turning off LED" (223 logs) and no bias/dark/etalon/misc log does, so it is not a
  generic cleanup; all 13 completed QE logs set a wavelength per step and end "turning off
  lamp". The laser appears nowhere: etalon and misc use MAGISDark, which controls no source.
  Speckle runs are always lit by some laser, sometimes blue, sometimes green: just "laser" for
  now; the August 2023 superflats were LED (user, 2026-12-30). Pattern of speckle runs: speckle.
  The 2023 PTC run (MAGIS_PTC, 4 files) is undecided. The speckle sidecars' run plans record a
  `wavelength` (450, 532 or 550 nm; unmapped, what it sets is unconfirmed).
  The Andor iXon speckle files (`speckle/Andor_iXon/`) have no serial: device `Andor_iXon`.
- Full header read at Oxford (pplxdaq30, 2026-12-30): 4,698 camera files, 4,695 contents, no errors;
  255 lacked camera values. 203 Andor files record only the motion stage and `_File/Name`, whose
  last number is the planned exposure in us (inferred; frames 1024x1024 int32). 52 files of
  2023-08-22/23 (camera 231800583) use an older layout: a `metadata` group (EXPOSURE_TIME_us,
  TEMPERATURE, SYSTIMESTAMP, ...; in 8 bias files prefixed `Image_0_`, `image2_`, ...), also with
  `input_wavelength` 450 on PTC, superflat and speckle (unmapped; what it sets is unconfirmed).
  Hence the mapping options `keyword: [A, B]` (first there is) and `regex:` (part of a text value).
  Six QE files say monoch_wavelen -0.057 and six 2687.048, all or some in QE/231800584/
  2025-07-17_08-52-38: bad readings, left empty by
  the profile (decided by the user, 2026-12-30).
  Rules (profile): bias/dark none; QE shutter closed none; shutter open + lamp current >0
  monochromator (wavelength = monoch_wavelen); LED procedures led (aborted runs whose log stops
  early taken as their procedure); MAGISQE without headers monochromator; etalon/misc
  `{undecided: true}` (a `cases:` entry: no value, counted missing, unlike no entry matching =
  empty by rule). illumination_pattern flat for superflat/PTC only (MTF target pattern, QE,
  etalon, misc undecided); LED wavelength/colour not recorded (undecided). Lamp and
  monochromator concepts are QE-only (empty by rule elsewhere; a profile concept with `type`
  may now give `unit` on a `cases:` mapping). Power-meter wavelength is the meter's setting (700
  nm on a bias): not light evidence.
- Real resolve (12 files, all test types): `check` reports only the undecided values (etalon/
  misc light source, pattern of MTF/QE/etalon/misc, LED wavelength).
- Fetch list (local only, in .git/info/exclude): fixtures/fetch_magis.txt, smallest step file of
  each test type (1.9 GB) + every procedure_log.txt.

User docs: README.md (overview, quick start), docs/usage.md (workflow, keeping up to date,
troubleshooting, command reference), docs/profiles.md (every profile section),
docs/architecture.md (code layout, data model, plugins). Keep them in step with the code; their
example outputs are real runs.

Next, in order:
1. Concept layer, rest: OPMD run metadata.json: of the 196 that were on the main annex only,
   169 fetched (2026-12-24) and 27 are lost for good (flat 2018/2019 18, fe55 2018 3, lambda 2018 2,
   trap 2019 2, speckle 2024 2): those runs keep run_complete = 1 (the file is listed) but get no
   notes or run plan. After the fetch: 409 of 458 runs have notes (was 240); frames with no light
   source decided 60,743 -> 15,381 (led 31k -> 77k, from run plans `led: True`); the rest need headers.
2. Sidecars, rest: time-window joins (monochromator/photodiode logs) with per-exposure aggregates;
   stable keys.
3. Background hasher (posix `pending_ok` files; also rekeys provisional IDs without a full
   extract).
4. Datasette 1.0 config (`-c`) when it is stable; maybe image previews (can use
   `ContentLocator`, as Tiled does). Plots and analysis stay in the
   external tool eregion.
5. Tiled, after the spike: table HDUs (ARCHON_BIASES, SS_OXSPEC) as Tiled tables, keyset paging
   for by_content; deployment for public access (provider, access policy, proxy limits).
6. Serving several instruments from one Datasette (`labcatalog site --config site.yml --out DIR`,
   site.py): the site builder, its pages and several catalogs on one Tiled server (a `from_config`
   tree per catalog; `tiled_url` = https://HOST/api/v1/metadata/<catalog>) are built (steps 1 to 3
   of docs/plans/several-instruments.md, which keeps the traps and open questions). Login from an
   htpasswd file: tiled_auth.py (authenticator + access policy checked at every request, so a
   removed user's API keys stop), netrc in `labcatalog note`, contrib/login/nginx.conf in front of
   Datasette; not yet tried beside coo_dataserver. The real deployment is not done. Tried on real DTU + MAGIS +
   OPMD packages: 3 s to build, home page 0.6 s. User,
   2026-12-27: no cross search, probably the same access rules, and the first deployment has full
   data for some instruments (DTU, HISPEC-ATC, LRIS-2) and only catalog packages for others
   (MAGIS-100 and OPMD_LSST_134 = `opmd_teststand`: frozen, only notes and metadata fixes). The
   catalog pages need a login: it runs beside coo_dataserver (~/Software/coo_dataserver), whose
   htpasswd logins we plan to reuse. DTU and HISPEC-ATC serve data by Tiled and HTTP files.
   LRIS-2 is git-annex; HISPEC-ATC may be plain files at first.
opmd_teststand is the second instrument: keep both fixtures passing as the concept layer is built.
