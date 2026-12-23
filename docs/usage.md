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
      on_other_backend: compute   # annex: hash MD5/SHA1/WORM-keyed files (SHA256 keys are used as is)
      pending_ok: true            # list files now, hash them during extract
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
  reading the file, even when the content is not fetched. Other files are hashed: posix files
  during `extract` (with `pending_ok: true`) or during `scan` (`pending_ok: false`); annex files
  with other key types when their content is present.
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
their content is here. `no_content` files are not fetched.)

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

It hashes files that have no content ID yet (`hashed=`). `unsupported` counts files no reader
handles (here `metadata.yml`, `procedure_log.txt` and `image.png`; the first two are read as
sidecars instead). `absent` counts files whose
content is not here (annex: not fetched).

Options: `--scan` scans first (recommended); `--only-profiled` skips files no profile matched;
`--limit N` stops after N files (for a first try on a large source); `--force` re-reads
everything.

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
- `<profile>.draft.yml`: proposals for a profile: candidate keywords for the core concepts,
  typed fields for varying keywords, and constants. A draft is never loaded as a profile:
  discovery proposes, a person decides.

Note: the draft still proposes `canonical:` and `fields:` sections, which predate the concept
layer. Profiles now say the same thing under `concepts:` (see [profiles.md](profiles.md)), so
copy what you accept by hand.

Discovery reads the whole raw DB in one pass with bounded memory. Above 5,000 files per profile
variant, filename relations come from a fixed sample of files (`sample_files` in the registry);
everything else is exact.

## 5. Write or adapt a profile

A profile lives in `profiles/<name>.yml` and grows in steps; each step is useful on its own:

1. `match:` which files are this instrument's, and `filename:`/`path:` patterns for the fields
   in their names (test type, slot, level, timestamp...). Check with `scan`: no `UNPARSED` or
   `OVERLAP` lines.
2. `grouping:` the exposure key (and `complete_by` for a completeness check).
3. `concepts:` how the instrument fills each concept, from the draft's candidates.
4. `tables:` and `sidecars:` for voltages kept in binary tables, run plans and logs.
5. `browse:` facets, indexes and what a run's page shows.

[profiles.md](profiles.md) describes every section; [`profiles/dtu_v0.yml`](../profiles/dtu_v0.yml)
is a complete example covering eight DTU test types.

## 6. Resolve

```bash
labcatalog resolve --db dtu.db --raw-db dtu_raw.db --profiles profiles
```
```
files=16 resolved=16 skipped_done=0 regrouped=0 removed=0 values=2336
  tables rebuilt: dtu_v0__files, dtu_v0__bias_voltage, dtu_v0__bias_voltage_setpoint, dtu_v0__exposures, dtu_v0__runs
  indexes created: dtu_v0__files__ix_back_bias, dtu_v0__files__ix_dark_time, ...
```

`resolve` computes every concept the profile maps, for every extracted file of the profile, and
stores the values in the catalog (numbers converted to the concept's unit). It then updates the
tables built for browsing, one set per profile:

| table | one row per | columns |
|---|---|---|
| `<profile>__runs` | test run | `n_files`, `n_exposures`, then per concept `<c>_min`/`<c>_max` (numbers, times) or `<c>` and `<c>_n` (text: the value when all files agree, else empty, and the number of distinct values) |
| `<profile>__exposures` | exposure | as runs, with `n_files` |
| `<profile>__files` | file | `rel_path`, `run_key`, `exposure_key`, a column per concept |
| `<profile>__<concept>` | file | for per-line or per-amplifier concepts: a column per line or amplifier (e.g. `dtu_v0__bias_voltage`: XVN1, HVLC10, ...) |

The report lists concepts with no value or an unusable value in some files
(`back_bias: no value in 8 files`), and warnings about the profile. Mistakes in a profile (an
unknown concept, a unit that does not convert, a sidecar that is not declared) stop `resolve`
with a message before any file is read.

`--profile P` resolves one profile; `--force` recomputes everything; `--concepts FILE` adds
concepts of your own to the vocabulary for this deployment.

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
  DTU run plan and procedure log);
- tables show numbers with their units ("0.8 s", "160 K"), rounded to 6 significant digits
  (`--digits`); hover for the exact value. JSON and CSV exports keep the exact values;
- file and exposure rows link to their run, per-line tables to their file; facets (test type,
  image type, slot, LED for DTU) filter any table.

Datasette is read-only. Serve the catalog DB (`dtu.db`); the raw DB can be served too
(`datasette dtu.db dtu_raw.db -m metadata.yml`) to look at the cards themselves.

Rerun `labcatalog datasette` after changing a profile's `browse:` section or adding a profile;
restart Datasette to pick up a new metadata file.

## Keeping a catalog up to date

Run the same commands again: each step only does what changed.

| when | run | what happens |
|---|---|---|
| new files arrive | `extract --scan`, `resolve` | only the new files are read and resolved; their runs' rows are recomputed |
| files were deleted or moved | `extract --scan`, `resolve` | gone paths are removed; files no path points to leave the browse tables |
| a file's bytes changed (posix) | `extract --scan`, `resolve` | new content ID; the old one is recorded in `superseded` |
| a sidecar changed | `extract --scan`, `resolve` | re-parsed; the files that read it are re-resolved |
| `concepts:` changed | `resolve` | files whose mapping changed are re-resolved; tables rebuilt if their columns changed |
| `grouping:` changed | `resolve` | files are regrouped without being re-resolved |
| `tables:` changed | `extract` | only the tables are re-read |
| `sidecars:` `drop:` changed | `extract`, `resolve` | sidecars re-parsed, files that read them re-resolved |
| `browse:` changed | `resolve` (indexes, run pages), `datasette` (facets, sort) | |
| the same data at a second source (lab -> NAS) | `scan` the new source | the same content IDs: new locations, nothing re-read |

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

All commands take the source options `--root DIR` or `--sources FILE` (with `--source ID`), and
`--profiles DIR` (optional: without it, everything is zero-config).

| command | required | options |
|---|---|---|
| `labcatalog scan` | `--db` | |
| `labcatalog extract` | `--db`, `--raw-db` | `--scan`, `--limit N`, `--force`, `--only-profiled` |
| `labcatalog discover` | `--db`, `--raw-db` | `--profile P` (`_unprofiled` for unmatched files), `--out DIR` |
| `labcatalog resolve` | `--db`, `--raw-db` | `--profile P`, `--concepts FILE`, `--force` |
| `labcatalog datasette` | `--db` | `--out FILE`, `--name NAME` (database name in Datasette; default the DB file's stem), `--title TEXT`, `--digits N` |

`labcatalog <command> --help` prints the same.
