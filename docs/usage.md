# Usage guide

This guide walks through cataloguing a set of test data, from a first look at unknown files to a
browsable catalog, and how to keep it up to date. For the profile format see
[profiles.md](profiles.md); for the code see [architecture.md](architecture.md).

- [Words used here](#words-used-here)
- [1. Point labcatalog at your data](#1-point-labcatalog-at-your-data)
- [2. Scan](#2-scan)
- [3. Extract](#3-extract)
- [4. Discover](#4-discover)
- [5. Write or adapt a profile](#5-write-or-adapt-a-profile)
- [6. Resolve](#6-resolve)
- [7. Browse](#7-browse)
- [Keeping a catalog up to date](#keeping-a-catalog-up-to-date)
- [The databases](#the-databases)
- [Troubleshooting](#troubleshooting)
- [Python API](#python-api)
- [Command reference](#command-reference)

## Words used here

| word | meaning |
|---|---|
| **source** | one place files live: a plain directory (`posix`) or a git-annex repo (`annex`) |
| **profile** | a YAML file saying how to interpret one instrument's files (which files, filename fields, header keywords, sidecars, grouping) |
| **content ID** | a file's identity: `sha256:<hex>` of its bytes. The same file at two sources is one entry with two locations |
| **test run** | the files of one acquisition. By default, one directory |
| **exposure** | the files of a run taken together, e.g. the 8 CCDs of a focal plane read out at once. The profile says which filename fields make up the exposure key |
| **concept** | a named, typed quantity with a unit (`exposure_time` in s, `detector_temp` in K, ...). The profile says how its instrument fills each one |
| **variant** | a profile can have per-test-type settings (`dtu_v0[ptc]`, `dtu_v0[superflat]`) |
| **sidecar** | a non-FITS file that belongs to a run or a file: a run plan (`metadata.yml`), a log |

## 1. Point labcatalog at your data

Every command takes its files either from one directory or from a sources file.

**One directory** (`--root DIR`): the quickest way. labcatalog checks whether the directory is
inside a git-annex repo and uses the annex backend if so, else plain files. The source is named
after the directory (`--source NAME` to choose).

**A sources file** (`--sources sources.yml`): for a deployment with several locations, e.g. the
lab machine where data is acquired and the NAS it migrates to. See
[`sources.example.yml`](../sources.example.yml):

```yaml
sources:
  - id: dtu-nas-annex          # a short, stable name; stored with every path
    type: annex                # posix | annex
    root: /nas/annex/dtu       # directory to enumerate
    identity:
      provisional: true           # annex: MD5/SHA1/... keys give a provisional ID (default)
      pending_ok: true            # list files without an ID now, hash them during extract
    profiles: [dtu_v0]         # optional: only try these profiles on this source
```

`--source ID` limits a command to one source of the file.

Things to know about sources:

- **Paths are relative.** Profiles only see paths relative to the source root, so one profile
  works on the lab machine and on the NAS. For an annex source the path is always relative to
  the **repo top**, even when `root` is a run directory inside it, so a profile can read the
  campaign and test-type directories. A posix source holding DTU data must be rooted at the
  repo top for the same reason.
- **Identity.** For annex files with SHA256 keys the content ID comes from the key, without
  reading the file, even when the content is not fetched. Plain files, and annex files with WORM or
  URL keys, are hashed: during `extract` (with `pending_ok: true`), or during `scan` for a posix
  source with `pending_ok: false`.
- **Provisional IDs.** An annex file whose key is another checksum (MD5E, SHA1, ...) gets an ID
  from its key, `annex:MD5-s<size>--<md5>`, whether its content is here or not. It is catalogued,
  extracted and resolved under that ID, and only its headers are read. To learn the SHA256 as
  well (it is needed to recognise the same file in a source with SHA256 keys or in a plain
  folder), run `extract --hash`, which reads these files in full. The `sha256:` ID then replaces
  the provisional one everywhere, without reading headers again, and the old one is kept in table
  `content_alias`, so notes, links and Tiled `by_content` URLs that used it still work. The source
  setting `on_other_backend: compute` hashes them during every `scan` instead. WORM and URL keys do
  not name the content and get no provisional ID. `provisional: false` turns this off (those files
  then wait, as `pending_hash`, until `extract` hashes them).
- **Content that is not here.** Annex files whose content is not fetched are catalogued by path
  and, where the key allows, by content ID, but their headers cannot be read until you
  `git annex get` them. `extract` reports how many.
- Settings in the example marked as not read yet (`namespace`, `mode`, `locations`, `verify`,
  `strategy`, `cache_hint`) are placeholders for planned features.

## 2. Scan

```bash
labcatalog scan --root ~/dettest_data/DTU_dettest --profiles profiles --db dtu.db
```
```
[DTU_dettest] files=58251 matched=55948 unmatched=2303 pending_hash=37901 no_content=57666 removed=0
```

(A DTU checkout where only a few runs are fetched: 58,251 files listed in 36 s, 55,948 of them
DTU frames matched to `dtu_v0`. The 2,303 unmatched files are other instruments' FITS (old
LFC and DEIMOS frames, analysis products), NetCDF, logs and run plans.
`pending_hash` files have no content ID yet: their annex keys are MD5, so they are hashed once
their content is here. `no_content` files are not fetched. That run predates provisional IDs:
today the unfetched ones are counted as `provisional`, as in this MAGIS scan, where 4,506
unfetched MD5E files get provisional IDs and 22 present ones wait for `extract` to hash them:
`[magis] files=4901 matched=4176 unmatched=725 pending_hash=22 provisional=4506 no_content=4506`.)

`scan` lists every file, records its path and (when available) content ID in the catalog DB, and
matches it to a profile by its path. It never reads file contents. Most of the time you will run
it through `extract --scan` instead.

The report also lists, when there are any:

- `OVERLAP path: a, b`: a file two profiles match. Profiles never decide this silently; make the
  `match:` rules exclusive.
- `UNPARSED path: matches P but none of its path/filename patterns`: a new filename or directory
  form the profile does not know yet.
- `INCOMPLETE ...`: a run whose files are not evenly spread over the profile's `complete_by`
  field (e.g. one CCD slot has fewer files than the others).

A scan of the whole source also removes paths the source no longer has. An empty listing (an
unmounted disk, a wrong root) never removes anything.

## 3. Extract

```bash
R=~/dettest_data/DTU_dettest/DTU_fullfp_bringup/sflat_SCI_FAR_RED/20261217-105726
labcatalog extract --root $R --profiles profiles --db dtu.db --raw-db dtu_raw.db --scan
```
```
[20261217-105726] candidates=483 extracted=16 skipped_done=0 absent=464 unsupported=3 unreadable=0 errors=0 hashed=0 tables_read=16 table_errors=0
  464 files have no local content (annex: `git annex get` them)
  sidecars: declared=2 parsed=2 skipped_done=0 absent=0 errors=0 linked=2 unlinked=0 stored_bytes=141825 pruned=0
```

(One superflat run, of which 16 frames are fetched. `--root` can be a single run inside an annex
repo: paths are still relative to the repo top.)

`extract` reads, for every file not extracted yet:

- **every header card of every HDU** into the raw DB, as written (duplicated and conflicting
  cards kept). Only headers are read, never pixel data.
- **small tables** the profile declares (e.g. DTU's `ARCHON_BIASES` voltage table), by column
  name.
- **sidecars** the profile declares (run plans, logs), parsed once per distinct file and linked
  to their run or file.

It hashes files that have no content ID yet (`hashed=`); files with an annex MD5 or SHA1 key have one
(above) and are only hashed with `--hash`. `unsupported` counts files no reader
handles (here `metadata.yml`, `procedure_log.txt` and `image.png`; the first two are read as
sidecars instead). `absent` counts files whose
content is not here (annex: not fetched).

Options: `--scan` scans first (recommended); `--hash` also hashes files known by an MD5 or
SHA1 key (reads them in full); `--only-profiled` skips files no profile matched;
`--limit N` stops after N files (for a first try on a large source); `--force` re-reads
everything; `--verbose` (`-v`) shows each file as it is read, with the time left:

```
[magis] 2481/4632 cameras/bias/230300156/2024-10-25_11-45-44/MAGISBias-000-0_2024-10-25_12-48-05.H5 (381.2 MB)  1.1 s, 357 MB/s; 7 files left, under 1 min
```

The speed is shown for files read in full, to hash them; otherwise only the headers are read. The
time left assumes the speed so far.

A long extract can be stopped with Ctrl-C and gone on with later by running the same command
again: files already read are skipped. It also saves every minute (or 200 files), so a crash or a
reboot costs little.

## 4. Discover

```bash
labcatalog discover --db dtu.db --raw-db dtu_raw.db --profiles profiles --out discovered/
```
```
== dtu_v0[superflat]: 16 files, 1 run(s); filename fields: campaign, fp, imtype, led, level, rep, run, slot, test_type, testdir, ts
-- scope primary [primary] hdus=16 files=16 presence=1.0 keywords=60 constant=47 per_run=0 per_file=13 per_hdu=0
   CCD_SERN                     str  per_file  card=8  one_to_one:slot
   DTU_POS                      int  per_file  card=8  1..8  equals:slot  =POSITION
   ILLUM                        mixed  per_file  card=2  one_to_one:imtype,one_to_one:rep,one_to_one:ts  CONFLICT x8
   integrate_illum_ms           int  per_file  card=2  [ms]  0..800  one_to_one:imtype,one_to_one:rep,one_to_one:ts
   ...
```

`discover` summarises what the headers of each profile (and each variant) hold:

- per **scope** (the primary HDU, the amplifier HDUs, a table's rows as `<EXTNAME>.rows`): each
  keyword's type, unit guess, how often it is present, and whether it is constant, varies per
  run, per file or per HDU;
- relations to filename fields (`equals:slot`, `one_to_one:level`), which point at keywords that
  repeat what the filename says;
- duplicated and conflicting cards (`CONFLICT`: `ILLUM` is written twice with different values),
  keywords that always equal another (`=POSITION`), and tables whose columns come in different
  orders.

Files no profile matched are summarised as `_unprofiled`, which is how you look at a new
instrument before writing its profile.

With `--out DIR` it writes, per profile (and variant):

- `<profile>.registry.yml`: the full inventory (also stored in the catalog's `attribute` table);
- `<profile>.draft.yml`: a draft in profile syntax, to copy from. A draft is never loaded as
  a profile: discovery proposes, a person decides. Its `concepts:` section lists:
  - the concepts the profile already maps, as mapped;
  - the vocabulary's other concepts as `null`, with keywords whose unit fits as a hint;
  - commented-out mappings for what no mapping reads yet: varying keywords, numbered keyword
    families (`V_OD1ST..V_OD16ST` become one `pattern:` with the number as qualifier) and
    declared table columns. Uncomment, rename and describe the ones you want.

  Then come the constants: cards identical in every file, for reference.

From a real superflat run (abridged):

```yaml
concepts:
  device: {keyword: CCD_SERN}
  detector_temp: {keyword: T_DET_1, unit: degC}
  detector_temp_setpoint: null  # float K
  wavelength: null  # float nm
  # Varying keywords no mapping reads, as concepts of the profile's own:
  # t_det_2: {keyword: T_DET_2, type: float}  # per_file; card=2; range -114.04299926757812..-114.04199981689453
  # tapchan: {keyword: TAPCHAN, scope: AMPE|AMPF, type: int, qualified: true}  # per_hdu; card=16; range 37..54
  # Declared table columns, one value per row (row key = qualifier):
  # archon_biases_imeas: {table: ARCHON_BIASES, column: Imeas, type: float, qualified: true}  # 67 rows; constant/per_file
```

The draft does not guess what a keyword means: that stays a decision for whoever writes the
profile, and [`labcatalog check`](#checking-the-mappings) then measures the decision against the
data.

Discovery reads the whole raw DB in one pass with bounded memory. Above 5,000 files per profile
variant, filename relations come from a fixed sample of files (`sample_files` in the registry);
everything else is exact.

## 5. Write or adapt a profile

A profile lives in `profiles/<name>.yml` and grows in steps; each step is useful on its own:

1. `match:` which files are this instrument's, and `filename:`/`path:` patterns for the fields
   in their names (test type, slot, level, timestamp...). Check with `scan`: no `UNPARSED` or
   `OVERLAP` lines.
2. `grouping:` the exposure key (and `complete_by` for a completeness check).
3. `concepts:` how the instrument fills each concept, copied from the draft and checked with
   `labcatalog check`.
4. `tables:` and `sidecars:` for voltages kept in binary tables, run plans and logs.
5. `overrides:` for what the instrument never recorded (or recorded wrongly), per run, with the
   reason.
6. `browse:` facets, indexes and what a run's page shows.

[profiles.md](profiles.md) describes every section; [`profiles/dtu_v0.yml`](../profiles/dtu_v0.yml)
is a complete example covering eight DTU test types.

## 6. Resolve

```bash
labcatalog resolve --db dtu.db --raw-db dtu_raw.db --profiles profiles
```
```
files=16 resolved=16 skipped_done=0 headerless=0 regrouped=0 removed=0 values=2336
  tables rebuilt: dtu_v0__files, dtu_v0__bias_voltage, dtu_v0__bias_voltage_setpoint, dtu_v0__exposures, dtu_v0__runs
  indexes created: dtu_v0__files__ix_back_bias, dtu_v0__files__ix_dark_time, ...
```

`resolve` computes every concept the profile maps, for every file of the profile, and stores the
values in the catalog (numbers converted to the concept's unit). It then updates the tables built
for browsing, one set per profile:

| table | one row per | columns |
|---|---|---|
| `<profile>__runs` | test run | `n_files`, `n_with_headers`, `n_present`, `n_exposures`, then per concept `<c>_min`/`<c>_max` (numbers, times) or `<c>` and `<c>_n` (text: the value when all files agree, else empty, and the number of distinct values) |
| `<profile>__exposures` | exposure | as runs, with `n_files` |
| `<profile>__files` | file | `rel_path`, `run_key`, `exposure_key`, `has_headers`, `content_present`, a column per concept |
| `<profile>__<concept>` | file | for per-line or per-amplifier concepts: a column per line or amplifier (e.g. `dtu_v0__bias_voltage`: XVN1, HVLC10, ...) |

**Files whose content is not here.** A file whose headers were not extracted (in a git-annex
checkout, content not fetched) still gets a row, from what needs no headers: its path and
filename fields and its sidecars (e.g. the run's notes). Its header concepts stay empty and
`has_headers` is 0 (`headerless=` in the report); once it is fetched and extracted, the next
`resolve` fills the rest. So a partial checkout still lists every run. This needs the file's
content ID without its content: git-annex SHA256/SHA256E keys give it, other checksum keys
(e.g. DTU's and MAGIS's MD5E) give a provisional one (above); WORM/URL keys and unhashed posix
files do not, and those files stay out of the tables until read.

**Which files are here.** `content_present` is 1 when the last `scan` found the file's content
(git-annex: fetched in that checkout), 0 when the file is only listed; runs and exposures count
them in `n_present`. In Datasette the column reads "✓ present" or "not fetched" and the path of
an unfetched file is greyed. It describes the machine that built the catalog, so after `git annex
get` or `drop` run `scan` and `resolve` again: only the tables change, nothing is re-resolved
(`presence_changed=` in the report). A package served elsewhere shows the presence at its build.

The report lists concepts with no value or an unusable value in some files
(`back_bias: no value in 8 files`), and warnings about the profile. Mistakes in a profile (an
unknown concept, a unit that does not convert, a sidecar that is not declared) stop `resolve`
with a message before any file is read.

`--profile P` resolves one profile; `--force` recomputes everything; `--concepts FILE` adds
concepts of your own to the vocabulary for this deployment. `--verbose` (`-v`) shows each part of
the work with the time it took, and counts the files (from a MAGIS catalog):

```
finding files whose rules or inputs changed  0.1 s
resolving files: 4629/4629                                    1.4 s
comparing which files are here  0.0 s
building magis__files  0.1 s
```

A resolve stopped with Ctrl-C goes on when the same command is run again. Until one has finished,
the tables for browsing are not up to date; the next one rebuilds them.

### Checking the mappings

```bash
labcatalog check --db dtu.db --profiles profiles
```
```
== dtu_v0[bintest]: 240 files
   device                 240/240 files; 8 values: 14202-02-03, 22452-03-03, 22461-17-01, 22461-18-01, 22461-18-03 ...; one-to-one field slot
   image_type             240/240 files; 2 values: bias, exposure
   daq_image_type         240/240 files; 3 values: bias, flat, image; equals field imtype
   exposure_time          240/240 files; 0 .. 0.06 s; 3 values; equals field level (in the 128 of 240 files with it)
   detector_temp          240/240 files; 159.999 .. 160.001 K; 3 values
   back_bias              240/240 files; -60 V; constant
   bias_voltage           240/240 files; 67 qualifiers; -60.004 .. 29 V; 71 values
   light_source           240/240 files; 2 values: led, none
   illumination_pattern   240/240 files (112 empty by rule); 1 value: flat
   color                  240/240 files (112 empty by rule); 1 value: green
   ...
no problems found
```

`check` measures each mapping against the values the last `resolve` stored, per profile
variant:

- how many files have a value, with example paths of files that have none. "Empty by rule"
  counts files a `cases:` rule decided have no value (a bias has no illumination pattern);
  those are not problems, unlike files a rule could not decide;
- the range in the concept's unit, or the distinct values for text;
- for text concepts with known values (`image_type`, `light_source`, ...), values neither the
  vocabulary nor the profile's `values:` lists, e.g. a DAQ string no `map:` translates. Checked
  on every resolved file, with headers or not;
- values outside the concept's plausible range from the vocabulary (`detector_temp` 1-400 K,
  `exposure_time` 0-100,000 s, ...). Such values usually mean a wrong unit or keyword, e.g.
  a Celsius card mapped as kelvin;
- filename fields the concept equals or maps one-to-one onto, compared on the files that have
  the field. Above, the lit time equals the filename `level` on the 128 bintest frames that carry
  a level.

Problems are printed as `!` lines under their concept. `--out FILE` also writes the report as
YAML. `check` reads only the catalog DB.

## 7. Browse

```bash
labcatalog datasette --db dtu.db --profiles profiles --out metadata.yml
datasette dtu.db -m metadata.yml
```

`labcatalog datasette` writes a Datasette metadata file from the catalog: concept descriptions
and units, table descriptions, facets and sort order (profile `browse:` can change them), and the
settings for labcatalog's display plugin, which comes with the `serve` extra. In the browser:

- the **home page** lists, per profile, the numbers of runs, exposures and files and the latest
  runs;
- a **run's page** lists its exposures and the parts of its sidecars the profile picks (e.g. the
  DTU run plan and procedure log), and any values the profile's `overrides:` set for the run,
  with the reason;
- tables show numbers with their units ("0.8 s", "160 K"), rounded to 6 significant digits
  (`--digits`); hover for the exact value. JSON and CSV exports keep the exact values;
- file and exposure rows link to their run, per-line tables to their file; facets (test type,
  image type, slot, LED for DTU) filter any table.

Scripts and AI tools can query the same server as JSON, SQL, GraphQL or MCP: see
[api.md](api.md).

**Charts.** With the `charts` extra (`pip install 'labcatalog[serve,charts]'`, for
the datasette-vega and datasette-dashboards plugins) two more things appear:

- every table and query page gets "Show charting options" (bar, line and scatter charts of the
  rows on the page);
- two dashboards per profile, written into the metadata by `labcatalog datasette`:
  `/-/dashboards/<profile>-run` plots each file's values across one run (a run's page links to
  it as "plots of this run"), and `/-/dashboards/<profile>-runs` shows, over all runs, a
  histogram of each value over all files, each run's range over time and the files per run,
  split and filterable by test type (the home page links it). The plotted values default to the
  numeric core concepts; profile `browse.plots` picks others.

```bash
datasette dtu.db -m metadata.yml     # with labcatalog[serve,charts] installed
```

Without the plugins installed the dashboards are ignored and no links to them are shown. They
summarise metadata for browsing; analysis plots (PTC, QE, ...) belong in an analysis tool.

**Downloads.** labcatalog does not serve files; a separate data server does, with the files at
their repository-relative paths (e.g. a web server over the NAS checkout). Give its base URL and
every file path gets a "download" link, a file's page a Download section (each of its paths) and
a run's page a link to its directory:

```bash
labcatalog datasette --db opmd.db --profiles profiles --out metadata.yml --data-url https://data.example.org/opmd_teststand
```

`--data-url` is repeatable: `PROFILE=URL` sets the URL for one profile (catalogs whose profiles
live in different repositories), a bare URL is the default for the rest. `labcatalog package`
takes it too. Without it, no download links. The links are plain URLs: logins and bandwidth
limits are the data server's business. For a git-annex checkout the data server must hold the
content (fetched) and follow the annex symlinks; `content_present` describes the machine that
built the catalog, not the data server.

Datasette is read-only. Serve the catalog DB (`dtu.db`); the raw DB can be served too
(`datasette dtu.db dtu_raw.db -m metadata.yml`) to look at the cards themselves.

Rerun `labcatalog datasette` after changing a profile's `browse:` section or adding a profile;
restart Datasette to pick up a new metadata file.

### Serving the catalog somewhere else

The catalog is built where the data is (a full checkout with content, the NAS), but it can be
served from any machine without the checkout, the profiles or the raw files. `labcatalog package`
writes a self-contained, read-only directory:

```bash
labcatalog package --db dtu.db --profiles profiles --out dtu_pkg --name dtu --archive
```

```
  dtu.db  13.5 MB
  metadata.yml  0.0 MB
  inspect-data.json  0.0 MB
  manifest.json  0.0 MB
  README.md  0.0 MB
  dtu_v0: 6 runs, 416 exposures, 3328 files
  slim: left out file_concepts, condition_all, condition, run_condition (--full keeps them)
wrote dtu_pkg; serve with: datasette dtu_pkg
wrote dtu_pkg.tar.gz (2.3 MB)
```

- `dtu.db` is a copy of the catalog, taken as one consistent snapshot even while the catalog is
  being written, in rollback-journal mode so it works on read-only media. `--raw-db FILE` adds
  `dtu_raw.db`, the raw header cards.
- Packages are slim by default: they leave out the long `condition` and `run_condition` tables
  (one row per file, or per run, and concept; plus two indexes) and the `condition_all` and
  `file_concepts` views on them. The per-profile tables hold the same values and are what
  Datasette shows; the long tables are only read by `resolve`, `check` and SQL across profiles,
  which stay with the live catalog. On OPMD (110k files) that is
  303 MB (66 MB as tar.gz) instead of 786 MB. `--full` keeps them (a `VACUUM INTO` copy of
  everything).
- `--no-presence` leaves out which files had their content on the building machine
  (`content_present`, `n_present`, and the facet and chart split on them). Use it for a package
  served on its own, where no file content is reachable and "not fetched" on every row would
  only mislead. `has_headers` stays: it says which files have header values.
- `metadata.yml` is generated for the package's database name (`--name`; default the DB file's
  stem), so renaming the file does not lose descriptions, facets and run pages.
- `inspect-data.json` holds row counts and file hashes: Datasette serves the files immutable and
  shows counts without scanning.
- `manifest.json` records what is inside: labcatalog version, each profile's config fingerprint
  and file counts per variant, the generated tables and their row counts, sources, plugins, and
  the size and sha256 of every database file. `README.md` says how to serve it.
- `--archive` also writes `<out>.tar.gz`. An existing non-empty directory is refused unless
  `--force`.
- SQLite needs temporary space of about the package's size. If packaging stops with "database or
  disk is full" although `--out` has room, set `SQLITE_TMPDIR` to a directory on a larger disk.

On the serving machine, install labcatalog with the `serve` extra (Datasette and the display
plugin) and serve the directory as a whole:

```bash
datasette dtu_pkg --host 0.0.0.0 --port 8001
```

Datasette's configuration-directory mode picks up the databases, `metadata.yml` and
`inspect-data.json` from the directory. Without the labcatalog plugin the tables still serve,
without the home and run pages.

To update a package when new data arrives, update the live catalog where the data is
(`extract --scan`, `resolve`: incremental) and package it again with `--force`; restart Datasette
on the serving machine. A package cannot be updated on its own: it has no raw headers or
`condition` table, so keep the live catalog and raw DB as the master copy.

### Several instruments on one server

`labcatalog site` merges packages into one directory for one Datasette server, with one database
per catalog. The catalogs stay independent: nothing searches across them. A site config says
which packages, and what this server adds to each:

```yaml
# site.yml
title: Lab detector test data
catalogs:
  dtu:                                 # the package's database name; its pages are under /dtu
    package: /srv/packages/dtu         # paths may be relative to this file
    tiled_url: https://tiled.example.org/api/v1/metadata/dtu   # see "Several catalogs" below
    data_url: https://data.example.org/dtu       # or one per profile: {dtu_v0: https://...}
  opmd:
    package: /srv/packages/opmd
    notes: /srv/notes/opmd
    data_note: "Catalog only: the data is not on this server"
```

```bash
labcatalog site --config site.yml --out site
```

```
  dtu  dtu_v0: 110 runs, 55948 files; links: Tiled, downloads
  opmd  opmd_teststand: 458 runs, 110479 files; links: none; 1 notes
wrote site; serve with: datasette site (restart it if it is running)
```

- **Links** (`tiled_url`, `data_url`: as `--tiled-url` and `--data-url`) come only from the site
  config. Links a package was built with are dropped, because they may point at another server.
- **`data_note`** is shown on the home page and on every run and file page of that catalog, for
  instruments whose data is somewhere else. Build their packages with `--no-presence`; `site` warns
  about it otherwise.
- **`notes`** is a directory of [notes](#notes-on-runs-and-files), read into the site's copy of the
  catalog, so new notes need a new site but no new package. Use one directory per catalog: every
  note in it that the catalog has no run or file for is reported as an orphan.
- Packages are only read, and their files are checked against the manifest's sha256.
- It stops, and leaves an earlier site as it was, when a package is damaged, a database name does
  not match its package, two catalogs use the same profile (their dashboards would have the same
  name) or the same `tiled_url`, or they define a unit differently. It warns when a package was made by another labcatalog
  version.

To update, package the changed catalog again, run `labcatalog site` with the same `--out`, and
restart Datasette. Files you added to the site directory (`settings.json`, `static/`, ...) are
kept. `site.json` in it lists what the site was built from.

### Pixels for scripts: Tiled (spike)

Datasette serves metadata. For pixel data, `labcatalog tiled` serves the catalog through
[Tiled](https://blueskyproject.io/tiled/), so a remote script can find files by their concepts
and read one amplifier, or a slice of it, without a checkout. It needs the `tiled` extra
and runs where the files are readable: give it the sources whose content it may
read, in the order to try them.

```bash
labcatalog tiled --db opmd.db --raw-db opmd_raw.db --sources sources.yml --host 0.0.0.0 --port 8000
```

Clients need the API key it prints (`--api-key` to set one; alphanumeric), or none with
`--public` (anonymous read access). From Python:

```python
from tiled.client import from_uri
from tiled.queries import Eq, Comparison
c = from_uri("http://lab-server:8000", api_key="...")
run = c["opmd_teststand/flat/1/20200316-175238"]   # runs nested by directory
run.metadata["run_notes"]                            # the <profile>__runs row
f = run["E2V-CCD250-034_flat_bias_000_20200316175256.fits"]
f.metadata["exposure_time"], list(f)                 # the <profile>__files row; HDU names
amp = f["Segment03"][0:100, :]                       # numpy, read on the server with astropy
c["by_content"]["sha256:11d1..."]                    # any file by content_id
hits = c["opmd_teststand"].search(Eq("test_type", "speckle")).search(
    Comparison("ge", "timestamp_min", "2024-03-01"))  # runs; keys are run keys with ~ for /
bias = run.search(Eq("image_type", "bias"))           # files of a run
```

- The tree: `/<profile>/<directories>/<run>/<file name>/<HDU>`, below the directories all the
  profile's runs share, and `/by_content/<content_id>/<HDU>`. HDUs are named by EXTNAME
  (`PRIMARY` for the primary; repeated names get `-<index>`, e.g. `ARCHON_BIASES-2`).
- `by_content` lists its entries as `<file name>~<content_id>`, so they can be recognised in
  Tiled's web pages (`/ui`); the content_id alone works as the key too.
- `--present-only` lists only the files that the given sources had at their last scan (for an annex:
  fetched), and the runs and directories holding them. Run `scan` on the serving machine after
  fetching or dropping files; the server need not be restarted. A direct link to another file by
  content_id still shows its metadata. It cannot be used with a package made with `--no-presence`.
- Files without a profile (none matches them, there is none at all, or it was never resolved)
  are under `/_unprofiled/<source>/<directories>/<file name>/<HDU>`, and in `by_content`, once
  `extract` has read their headers. They have pixels and raw headers but no concepts, so there is
  nothing to search on.
- Image HDUs (plain or tile-compressed) are arrays; their shape and dtype come from the stored
  header cards, so they are known even when the file's content is not present. Reading pixels
  needs the content: otherwise the client gets a 404 naming where the file is listed (e.g. for
  `git annex get`). FITS tables and header-only HDUs carry their header as metadata (table data is
  not served yet).
- HDF5 files show their own groups and datasets below the file name, e.g.
  `f["arrays"]["Image_0000"][0:100, 0:100]`, each with its attributes as `metadata["header"]`; the
  root's attributes are at `f["PRIMARY"]`. Numeric datasets are arrays; text, mixed-type and
  single-value datasets show only their attributes. Catalogs extracted before this need no new
  `extract`.
- Search: `Eq`, `Comparison`, `In` on a profile filter its runs by `<profile>__runs` columns, on
  a run its files by `<profile>__files` columns.
- Every node is computed from the catalog with SQL on request, so a resolve on the live catalog
  shows up without restarting. Measured on a synthetic catalog of 2M files in 20,000 runs:
  navigating, listing a run, file metadata and searches take 10-40 ms each (in-process client);
  counting all of `by_content`, once after each change, takes 0.3 s and paging a million entries deep 0.5 s.

**A plain directory, no profile.** Read the headers, then serve; `resolve` is not needed:

```bash
labcatalog extract --scan --root /data/bench --db bench.db --raw-db bench_raw.db
labcatalog tiled --db bench.db --raw-db bench_raw.db --root /data/bench
```
```python
c = from_uri("http://127.0.0.1:8000", api_key="...")
f = c["_unprofiled/bench/night1/E2V-CCD250-034_flat_flat_005.00_flat1_20200316205147.fits"]
f["PRIMARY"].metadata["header"]["EXPTIME"]           # 5.0
f["Segment00"][0:100, :]
```

The source is named after the directory (`bench`). For new files run `extract --scan` again; the
server need not be restarted.

**Links from Datasette.** Give `labcatalog datasette` (or `package`) the Tiled server's address
and the pages link to it: each path in a files table gets a small "Tiled" link, and file and run
pages get a "Pixels (Tiled)" section with links and a Python snippet. Without `--tiled-url` no
links are shown.

```bash
labcatalog datasette --db opmd.db --profiles profiles --out metadata.yml --tiled-url https://tiled.example.org
```

The links carry no API key: the Tiled server checks access itself. A browser that opens any
Tiled API URL once with `?api_key=...` gets a cookie, and later links work.

**Several catalogs** on one Tiled server: run Tiled from a config file, with one tree per catalog,
each at its own path:

```yaml
# tiled.yml; serve with: tiled serve config tiled.yml --host 0.0.0.0 --port 8000
trees:
  - path: /dtu
    tree: labcatalog.tiled_tree:from_config
    args: {db: /data/dtu.db, raw_db: /data/dtu_raw.db, sources: /data/dtu_sources.yml}
  - path: /opmd
    tree: labcatalog.tiled_tree:from_config
    args: {db: /data/opmd.db, raw_db: /data/opmd_raw.db, sources: /data/opmd_sources.yml}
```

The address of one catalog, for `--tiled-url`, for `tiled_url` in a site config and for
`from_uri` in Python, is then Tiled's own: `https://tiled.example.org/api/v1/metadata/dtu`. Not
`https://tiled.example.org/dtu`: that would mean a Tiled server behind the path `/dtu`.

**A public install.** `labcatalog tiled` knows two modes: one shared API key, or `--public`
(anonymous). For an install on the internet, where anonymous reads would cost too much
bandwidth, run Tiled from its own config file with real logins instead. labcatalog provides
the tree (`labcatalog.tiled_tree:from_config`); Tiled provides authentication (OIDC such as a
campus single sign-on, SAML, LDAP or PAM), per-user API keys, sessions and access policies:

```yaml
# tiled.yml; serve with: tiled serve config tiled.yml --host 0.0.0.0 --port 8000
authentication:
  allow_anonymous_access: false
  secret_keys: ["${TILED_SECRET_KEY}"]       # openssl rand -hex 32
  providers:
    - provider: campus                       # name shown at login
      authenticator: tiled.authenticators:OIDCAuthenticator
      args:
        audience: tiled
        client_id: ${OIDC_CLIENT_ID}
        client_secret: ${OIDC_CLIENT_SECRET}
        well_known_uri: https://login.example.edu/.well-known/openid-configuration
database:                                    # users, sessions and API keys
  uri: sqlite:////var/lib/tiled/auth.db
  init_if_not_exists: true
trees:
  - path: /
    tree: labcatalog.tiled_tree:from_config
    args: {db: /data/opmd.db, raw_db: /data/opmd_raw.db, sources: /data/sources.yml}
```

Users log in once (`from_uri(url)` asks; a browser goes through the provider's login page)
and can make their own API keys for scripts (`POST /api/v1/auth/apikey`, or the client's
`context.create_api_key()`), which can be revoked. Checked here with Tiled's password provider
(`DictionaryAuthenticator`): anonymous requests get 401, a logged-in user reads pixels, a
user-made key works, a wrong password is refused. Things to settle before going public:

- **Who may log in.** Any account the provider accepts gets in, unless an access policy
  (Tiled's `access_control`) limits it, e.g. to a list of users or groups.
- **Data volume.** A login stops anonymous scraping but not a heavy user. Tiled has no per-user
  rate limit: put it behind a reverse proxy (nginx, Caddy) that limits request rates and
  bandwidth, terminates HTTPS, and serves Datasette on the same host.
- **What Datasette shows.** Datasette has no login: anyone reaching it sees the metadata (run
  notes included), but pixels stay behind Tiled. Put Datasette behind the same proxy login if
  the metadata should not be public either.

This is a spike: it answers whether Tiled fits (it does: per-amplifier reads by content_id,
catalog structure as the tree, millions of files, Tiled's logins), not yet a finished service.

### Logins from an htpasswd file

When a file server beside the catalog already has logins in an Apache htpasswd file, Datasette and
Tiled can use the same user names and passwords. Only bcrypt entries count (`htpasswd -B`). Both
services read the file as it is now, so a new password or a removed user takes effect at once.
Mount the file's directory, not the file (a replaced file would not be seen), and run both
containers as a user who may read it. Neither service does HTTPS: put them behind a proxy that
does, and do not publish their ports.

**Tiled** checks passwords itself:

```yaml
# in tiled.yml
authentication:
  allow_anonymous_access: false
  secret_keys: ["${TILED_SECRET_KEY}"]       # openssl rand -hex 32
  providers:
    - provider: lab
      authenticator: labcatalog.tiled_auth:HtpasswdAuthenticator
      args: {file: /auth/htpasswd}
access_control:
  access_policy: labcatalog.tiled_auth:HtpasswdAccessPolicy
  args: {file: /auth/htpasswd, provider: lab}
database:                                    # sessions and API keys
  uri: sqlite:////var/lib/tiled/auth.db
  init_if_not_exists: true
```

Do not leave out `access_control`: it is what stops the sessions and API keys of a user who was
taken out of the file (they get "404, no such entry"), and it limits everybody to reading.
Somebody who later gets the same user name gets the old keys back, so do not reuse names.

**API keys for Tiled.** People working interactively just log in: `from_uri(url)` asks for the user
name and password. For scripts and scheduled jobs, users make their own keys, in Python:

```python
from tiled.client import from_uri

c = from_uri("https://tiled.example.org/api/v1/metadata/dtu")   # asks for user name and password
key = c.context.create_api_key(expires_in="365d", note="analysis scripts")
print(key["secret"])                                            # save it now
```

or on the command line:

```bash
tiled profile create https://tiled.example.org/api/v1 --name lab     # once
tiled login --profile lab
tiled api_key create --profile lab --expires-in 365d --note "analysis scripts"
```

Put the key in the environment variable `TILED_API_KEY`, where `from_uri` finds it, not in the
script. It reads every catalog on that Tiled server. Without `--expires-in` a key does not expire,
unless the server sets a limit. `tiled api_key list` shows your keys, and
`tiled api_key revoke` with a key's first eight characters cancels it. A new password does not
cancel the old keys: revoke them too if a password leaked. Keys are for Tiled only; downloads,
the catalog pages and `labcatalog note` take the user name and password.

**Datasette** has no login of its own: put nginx in front of it with
[contrib/login/nginx.conf](../contrib/login/nginx.conf) (`contrib/login/test_nginx.sh` tries it
with a made-up user, in podman). Behind HTTPS, put `{"force_https_urls": true}` into
`settings.json` in the site directory, so that the pages show https addresses. Scripts log in with
`curl -u USER` or `~/.netrc`.

## Notes on runs and files

What people find out about the data ("strong light leaks in this dark PTC", "amp 3 is broken",
"this superflat was really a projected USAF target") goes into **notes**: informational only,
they never change a value. Each note is a small markdown file in a git repository of its own,
the *notes repository*: any git hosting works (a bare repository on the NAS over SSH is enough),
and the history, authors and review are git's.

```markdown
---
target_type: run              # run | file
target_key: Oxford/CCD/E2V-CCD250-034/flat/1/20211127-164640   # run key, or a content_id
profile: opmd_teststand
kind: note                    # note | tag (tags only)
tags: [light-leak]
author: A. Person
created: '2026-12-24T15:04:15Z'
---
Dark PTC by intent (all sources off), but light leaks are strong enough that the frames look lit.
```

**Writing one**, on any machine with a clone of the notes repository and labcatalog installed:

```bash
labcatalog note Oxford/CCD/E2V-CCD250-034/flat/1/20211127-164640 "Strong light leaks; frames look lit." --tag light-leak --notes ~/labnotes --catalog-url https://catalog.example.org --push
```

It checks the key first, so a typo does not make a note about nothing. Give one of:

- `--catalog-url URL`: a served catalog, through Datasette's own JSON API (the metadata names
  each profile's tables; a row URL answers 404 for an unknown key). Read-only, works with SQL
  turned off. Behind a login, give your user name and password for the server in `~/.netrc`
  (`machine HOST login USER password PASSWORD`, readable by you only; sent over https only), as
  `curl -n` and `wget` use it, or a token in `LABCATALOG_TOKEN` (sent as `Authorization: Bearer`);
- `--db FILE`: a catalog or package file on this machine;
- `--no-check`: write anyway (the orphan report will catch a wrong key).

The note goes to `<year>/<time>-<first words>-<random>.md`, so two people writing at once never
touch the same file. `--push` commits, pulls (rebase) and pushes it; without it, commit and push
yourself. `--notes` defaults to `$LABCATALOG_NOTES`; the author to the repository's
`git config user.name`. A content ID (`sha256:...`) as the key makes a note about a file.

Every run and file page in Datasette shows its notes (a run's page also those on its files) and,
under "Add a note", this command with the key and the server's URL filled in.

**Ingesting**, on the machine that builds the catalog (by hand or from cron):

```bash
git -C ~/labnotes pull -q && labcatalog notes --db opmd.db --notes ~/labnotes
```

```
notes=3 orphans=0 invalid=0
```

It replaces the catalog's notes with the repository's (table `annotation`, searchable: the
`annotation` table page has a search box, and `annotation_fts` takes SQL `MATCH`). It reports
`ORPHAN` notes whose run or file the catalog does not have (flagged `orphan` = 1, refreshed at
every `resolve`) and `INVALID` files it cannot read. A directory with no notes at all leaves the
catalog's notes alone (a wrong path never wipes them). Notes appear at the next ingest, not at
once. Packages carry them, search included.

## Keeping a catalog up to date

Run the same commands again: each step only does what changed.

| when | run | what happens |
|---|---|---|
| new files arrive | `extract --scan`, `resolve` | only the new files are read and resolved; their runs' rows are recomputed |
| files were deleted or moved | `extract --scan`, `resolve` | gone paths are removed; files no path points to leave the browse tables |
| a file's bytes changed (posix) | `extract --scan`, `resolve` | new content ID; the old one is recorded in `superseded` |
| a sidecar changed | `extract --scan`, `resolve` | re-parsed; the files that read it are re-resolved |
| `concepts:` changed | `resolve`, then `check` | files whose mapping changed are re-resolved; tables rebuilt if their columns changed |
| `grouping:` changed | `resolve` | files are regrouped without being re-resolved |
| `overrides:` changed | `resolve` | only the runs an edited entry matches are re-resolved |
| `tables:` changed | `extract` | only the tables are re-read |
| `sidecars:` `drop:` changed | `extract`, `resolve` | sidecars re-parsed, files that read them re-resolved |
| `browse:` changed | `resolve` (indexes, run pages), `datasette` (facets, sort) | |
| the same data at a second source (lab -> NAS) | `scan` the new source | the same content IDs: new locations, nothing re-read |
| notes were pushed | `git pull` the notes clone, `notes` | the catalog's notes replaced, orphans reported |
| files were fetched or dropped (annex) | `scan`, `resolve` | presence columns updated, nothing re-resolved |

## The databases

| file | holds | size |
|---|---|---|
| catalog DB (`--db`) | files, paths, locations, resolved concepts, browse tables, discovery registry | small: what Datasette serves |
| raw DB (`--raw-db`) | every header card (per HDU, as JSON), declared tables, parsed sidecars | large: the source of truth for re-resolving |

Both are SQLite files. Keep one pair per instrument (the design target is ~2M files per
instrument). Commands that only need the catalog DB (`scan`, `datasette`) do not open the raw DB.
The raw DB can be rebuilt from the files with `extract --force`; the catalog's browse tables can
be rebuilt from the raw DB with `resolve --force`.

## Troubleshooting

- **`no_content=` / `absent=` counts**: annex files whose content is not fetched here. Run
  `git annex get` on the runs you need, then `extract` again.
- **A concept has no value in some files**: check the keyword in those files' headers (serve the
  raw DB, or look at `discover`'s output for that variant). A `fallback:` in the profile can take
  the value from elsewhere, e.g. the run plan.
- **`unusable value in N files, e.g. ...`**: the card holds something that does not convert to
  the concept's type or unit (`'None'`, a filename fragment). Fix the mapping or the DAQ.
- **`UNPARSED` files**: add a `path:` or `filename:` pattern, or narrow `match:`.
- **`OVERLAP`**: two profiles match the same file; make their `match:` rules exclusive.
- **`WARNING profile P: browse...`**: a facet, index or run-page entry names a column or
  sidecar that does not exist; it is skipped.
- **Windows**: annex repos checked out from WSL hold symlinks Windows cannot follow; labcatalog
  reads their targets from git. Use forward-slash paths in profiles; paths are POSIX everywhere.

## Python API

```python
from labcatalog import LabCatalog, ProfileSet, SourceConfig

src = SourceConfig.zero_config("/data/run")        # or SourceConfig.load_file("sources.yml")
with LabCatalog("catalog.db", "raw.db", ProfileSet.load("profiles")) as lc:
    lc.scan(src)
    lc.extract(src)
    for reg in lc.discover().values():
        print("\n".join(reg.summary()))
    st = lc.resolve()
    lc.datasette_metadata("metadata.yml")
```

Each step returns its stats object (the fields the command prints). The catalog DB is plain
SQLite, so analysis code can also query `<profile>__files` and friends directly.

## Command reference

`scan`, `extract`, `discover` and `resolve` take the source options `--root DIR` or
`--sources FILE` (with `--source ID`). All commands take `--profiles DIR` (optional: without it,
everything is zero-config).

| command | required | options |
|---|---|---|
| `labcatalog scan` | `--db` | |
| `labcatalog extract` | `--db`, `--raw-db` | `--scan`, `--limit N`, `--force`, `--hash`, `--only-profiled`, `--verbose` |
| `labcatalog discover` | `--db`, `--raw-db` | `--profile P` (`_unprofiled` for unmatched files), `--out DIR` |
| `labcatalog resolve` | `--db`, `--raw-db` | `--profile P`, `--concepts FILE`, `--force`, `--verbose` |
| `labcatalog check` | `--db` | `--profile P`, `--concepts FILE`, `--out FILE` |
| `labcatalog datasette` | `--db` | `--out FILE`, `--name NAME` (database name in Datasette; default the DB file's stem), `--title TEXT`, `--digits N`, `--tiled-url URL` (link pages to a Tiled server), `--data-url [PROFILE=]URL` (download links; repeatable) |
| `labcatalog package` | `--db`, `--out DIR` | `--raw-db FILE` (include it), `--name NAME`, `--title TEXT`, `--digits N`, `--archive`, `--force`, `--full` (keep the long tables and their views), `--no-presence` (leave out content presence), `--tiled-url URL`, `--data-url [PROFILE=]URL` |
| `labcatalog site` | `--config FILE`, `--out DIR` | |
| `labcatalog note` | key, text (`-` = stdin), one of `--catalog-url URL` / `--db FILE` / `--no-check` | `--notes DIR` (default `$LABCATALOG_NOTES`), `--tag T` (repeatable), `--kind note\|tag`, `--profile P`, `--author A`, `--push` |
| `labcatalog notes` | `--db`, `--notes DIR` | |
| `labcatalog tiled` | `--db` | `--raw-db FILE` (HDU names and shapes), `--sources FILE` / `--root DIR` (content readable here), `--host`, `--port`, `--public`, `--api-key KEY` |

`labcatalog <command> --help` prints the same.
