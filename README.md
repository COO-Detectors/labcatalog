# labcatalog (skeleton)

Metadata catalog for lab detector test data. FITS first, storage- and instrument-agnostic.

## Layout

- `sources.example.yml`: deployment-level. Where files live (posix, annex, later s3) and how they are identified.
- `profiles/*.yml`: how to interpret files (filename patterns, grouping, sidecars). Profiles compose with `extends`
  and only ever see repo-relative paths.

Package `src/labcatalog/`:

| module | classes | role |
|---|---|---|
| `app.py` | `LabCatalog` | the entry point: profiles, plugins and both DBs; runs scan -> extract -> discover |
| `config.py` | `SourceConfig`, `Profile`, `ProfileSet` | typed config loaded from YAML (`extends` resolved) |
| `store.py` | `Catalog`, `RawHeaderStore` | the catalog DB (`schema.sql`) and raw-header DB (`raw_schema.sql`); all SQL lives here |
| `model.py` | `Card`, `Hdu`, `PathRow`, `FileRecord` | plain value types passed between stages |
| `backends/` | `Backend`, `PosixBackend`, `AnnexBackend` | `enumerate`, `content_id`, `open` per storage type |
| `scan.py` | `Scanner`, `ScanStats` | bind a source's files to profiles; paths, content IDs, locations |
| `extract/` | `HeaderReader`, `FitsHeaderReader`, `Extractor` | every card of every header unit into the raw DB; hashes content with no ID yet |
| `sidecars.py` | `SidecarSpec`, `SidecarReader` | profile-declared sidecars: core parsers (yaml, json, text), the extract pass, key-path lookup |
| `concepts/` | `Vocabulary`, `Concept`, `ConceptMapping`, `Resolver`, `ConceptTables` | concept vocabulary, per-profile mappings, `resolve` into the `condition` table, and the generated per-profile tables |
| `discover/` | `Discoverer`, `KeywordStats`, `ScopeStats`, `Registry`, `ProfileDraft` | attribute registry per profile and HDU scope, and a commented draft profile |
| `browse.py` | `DatasetteMetadata` | Datasette metadata (descriptions, units, facets, sort, plugin settings) from the catalog and profiles |
| `datasette_plugin/` | (Datasette hooks, templates) | display: numbers with units, short content IDs, home page, run pages |
| `plugins.py` | `PluginRegistry`, `Plugin` | backends, header readers, sidecar parsers and named functions, from the core and from entry-point plugins |
| `identity.py` | (functions) | `content_id = "sha256:<hex>"`, annex key parsing |

From Python:

```python
from labcatalog import LabCatalog, ProfileSet, SourceConfig

src = SourceConfig.zero_config("/data/run")            # or SourceConfig.load_file("sources.yml")
with LabCatalog("catalog.db", "raw.db", ProfileSet.load("profiles")) as lc:
    lc.scan(src)
    lc.extract(src)
    for reg in lc.discover().values():
        print("\n".join(reg.summary()))
```

Instrument plugins are separate packages exposing a `Plugin` (`name`, `version`, `register(registry)`)
under the entry-point group `labcatalog.plugins`; they can add backends, header readers, sidecar
parsers and named functions. The core never imports them by name.

## Try it

```
pip install -e '.[dev]'
pytest
labcatalog scan --sources sources.example.yml --profiles profiles --db catalog.db
labcatalog extract --sources sources.yml --profiles profiles --db catalog.db --raw-db raw.db --scan
labcatalog discover --db catalog.db --raw-db raw.db --profiles profiles --out discovered/
labcatalog resolve --db catalog.db --raw-db raw.db --profiles profiles
labcatalog datasette --db catalog.db --profiles profiles --out metadata.yml
pip install -e '.[serve]' && datasette catalog.db -m metadata.yml   # browse
```

Zero-config: `--root DIR` instead of `--sources` treats one directory as a source (git-annex is detected).
`discover` prints an inventory and writes `<profile>.registry.yml` (full registry, also stored in the
`attribute` table) and `<profile>.draft.yml` (proposals: canonical candidates, typed fields, constants).
Files no profile matched are discovered as `_unprofiled`.
Above 5,000 files per profile (variant), filename relations and aliases come from a
deterministic sample (`sample_files` in the registry); everything else is exact.

## Browsing (Datasette)

`labcatalog datasette` writes Datasette 0.65 metadata from what the catalog records: concept
descriptions and units (rendered with pint), descriptions of the core tables, the generated
per-profile tables in the order runs, exposures, files, pivots, with facets and newest-first sort.
Defaults are generic (facets on `variant` and the core text concepts); a profile can override
them per table kind:

```yaml
browse:
  facets: {files: [test_type, image_type, slot, led], exposures: [test_type, image_type]}
  sort_desc: {runs: timestamp_min}
  indexes: [exposure_time, detector_temp, back_bias]   # or a mapping per kind
  run_page:                       # shown on each run's page
    sidecars:                     # run-scope sidecars, whole or one key path
      - {sidecar: run_metadata, path: test_metadata}
      - {sidecar: procedure_log}
    exposure_columns: [image_type, exposure_time_min, exposure_time_max, back_bias_min]
```

The `serve` extra also installs labcatalog's Datasette plugin (display only; the data and the
JSON/CSV exports keep the stored values). It acts on databases whose metadata has the
`plugins: {labcatalog: ...}` block that `labcatalog datasette` writes:

- floats shown to 6 significant digits (`--digits`) with their unit, full value on hover;
  `content_id` columns cut short;
- the home page lists, per profile, run/exposure/file counts and the latest runs;
- a run's page lists its exposures and the sidecar excerpts of `browse.run_page`. `resolve`
  copies those excerpts into the catalog (`run_sidecar`), refreshing them when a sidecar changes;
  an entry naming an undeclared, file-scope or dropped sidecar path is warned about and skipped.

Plots and analysis (PTC, QE, ...) are done with the external analysis tool eregion, not in the
browse UI.

`indexes:` names the conditions people search by range or value; on exposures and runs a number
concept means its `_min` and `_max` columns. `resolve` creates and drops indexes to match (the
sort column of each table is always indexed) without rebuilding any table.

Files and exposures link to their run row, and pivots to their file row. Rows of files that left
a source (after a full scan) or a profile are removed at the next `resolve`.

## Not built yet

Time-window sidecar joins (time series), background hasher, annotations, Tiled adapter. The `stable_keys` entry in
`dtu_v0.yml` is a placeholder.

## Profiles: path fields, derive, variants

Annex sources give paths from the repo top even when `--root` is one run inside the repo, so a
profile can read the directories as well as the filename. `profiles/dtu_v0.yml` covers every DTU
test type this way:

- `path:` patterns (searched in the whole rel path) and `filename:` patterns (matched against the
  basename) give typed fields; the first pattern in each list that matches wins. A file that
  matches a profile but none of its patterns is reported by `scan` as `UNPARSED`.
- `derive:` maps a field's values to another field (`testdir: PTC` -> `test_type: ptc`), with a
  `default` when the source field is absent.
- `variants: {by: test_type, cases: {ptc: {...}}}` overrides config per value, merged like
  `extends`; values with no case use the defaults. `discover` writes one registry and draft per
  variant (`dtu_v0.ptc.registry.yml`, `dtu_v0.ptc.draft.yml`).

## Small tables

A profile can declare binary tables whose rows are metadata (DTU bias/clock voltages):

```yaml
tables:
  - {extname: ARCHON_BIASES, key: name, label: label,
     columns: [enable, Vset, Vmeas, Iset, Imeas, order], max_rows: 500}
```

`extract` reads them by column name (column order may differ between files), in the same pass as
the headers, into the raw DB. Identical tables are stored once. Changing the declaration re-reads
only the tables. Declared columns a file lacks are left out; a table over `max_rows` (checked from
the header, before reading data) or without its key column is recorded as a table error.
`discover` treats each table as a scope `<EXTNAME>.rows` whose keywords are `<row key>.<column>`,
so a bias voltage gets the same variation analysis and draft entry as a header card.

## Concepts

`src/labcatalog/concepts/concepts.yml` names the concepts and their units (no instrument
knowledge); `core: true` ones are the columns of the `file_concepts` view. A profile says how its
instrument fills them:

```yaml
concepts:
  device: {keyword: CCD_SERN}
  image_type: {field: imtype}
  exposure_time: {expr: "integrate_illum_s + integrate_illum_ms / 1000", unit: s}
  detector_temp: {keyword: T_DET_1, unit: degC}        # converted to the concept's K
  bias_voltage: {table: ARCHON_BIASES, column: Vmeas}  # one value per row key
  gain: {keyword: TAPGAIN, scope: "AMP.", unit: electron/adu}  # one value per amp HDU
  od_setpoint: {pattern: "V_OD(?P<q>\\d+)ST", scope: SS_OXTESTCOND, type: float, unit: V,
                qualified: true}                       # a profile-defined concept
  wavelength: {plugin: my_lamp_wavelength}             # a function an instrument plugin registers
```

`labcatalog resolve` writes every value to the `condition` long table (numbers in the concept's
unit in `value_num`, text and ISO datetimes in `value_text`; qualifier and HDU per row) and
regenerates `file_concepts`. Files are re-resolved only when their mapping (variant merged,
vocabulary entry, plugin version) changes. `--concepts FILE` adds a deployment's own vocabulary.

Sidecars are files next to the data (run plans, logs); which ones, their format and what their
keys mean are instrument knowledge, so a profile declares them:

```yaml
sidecars:
  - {name: run_metadata, rel_path: metadata.yml, parser: yaml, scope: run,  # in the run directory
     drop: [file_manifest]}                     # everything kept but these key paths
  - {name: frame_log, rel_path: "{stem}.json", parser: json, scope: file}   # template per file
  - {name: scope_trace, rel_path: "{stem}.csv", parser: csv, scope: file, drop: all}  # link only
concepts:
  back_bias:
    keyword: backbias_volts                     # the header card where frames have it,
    unit: V                                     # else the run plan:
    fallback: {sidecar: run_metadata, path: test_metadata.backbias_volts, unit: V}
```

`extract` reads each declared sidecar once per content (stored parsed in the raw DB's `sidecar`
table, keyed by content and form) and links it to its run or file (`sidecar_link`). Everything a
parser returns is kept unless the declaration's `drop:` lists dotted key paths to leave out (`*`
matches any key or list item at one level, e.g. `archon_moduleprops.*.*.label`); `drop: all`
keeps no data but still hashes, catalogues and links the file. The form is the parser plus the
drop list, so changing `drop:` re-parses, and stored forms no link uses any more are pruned
(the raw DB file shrinks on `VACUUM`). A mapping that reads a dropped path is a profile error. Parsers
come from the plugin registry: the core has `yaml` (unknown tags such as `!!python/tuple` read
as plain data), `json` and `text` (lines); a plugin adds formats with
`registry.add_parser(name, fn)`, and its name and version are recorded with what it parsed.
`sidecar:` takes the value at a dotted key path (integers index lists; a mapping or list there
gives one value per key for a qualified concept). `fallback:` works with any source. A file is
re-resolved when a sidecar it reads changes.

It then updates tables generated per profile, for browsing (listed in `generated_table`):

| table | one row per | columns |
|---|---|---|
| `<profile>__files` | file | `rel_path`, `run_key`, `exposure_key`, a typed column per unqualified concept the profile maps (any variant) |
| `<profile>__<concept>` | file | one per qualified concept: a column per qualifier (e.g. `bias_voltage`: XVN1, HVLC10, ...) |
| `<profile>__exposures` | exposure | `n_files`, and per concept `<c>_min`/`<c>_max` (numbers, datetimes) or `<c>` + `<c>_n` (text: the value when the group agrees, and the count of distinct values) |
| `<profile>__runs` | test run | as exposures, plus `n_exposures` |

Grouping comes from the profile: the test run is the file's directory (`grouping.test_run:
{rule: one_directory}`, repo-relative, so the same run at every source), and an exposure is the
run's files sharing the `grouping.exposure_key` fields (variant merged; without it, each file is
its own exposure). Grouping keys are recomputed on every resolve from path fields, so editing
`exposure_key` regroups files without re-reading them. Tables are updated for the files and runs
that changed; a changed column set (a newly mapped concept, a new qualifier) rebuilds a table, and
`--force` rebuilds them all.

