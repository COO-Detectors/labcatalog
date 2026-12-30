# Writing profiles

A profile is a YAML file in the profiles directory (`--profiles DIR`) that says how to read one
instrument's files. Everything instrument-specific goes here (or in an instrument plugin):
keyword names, filename layouts, what a card means, sidecar files. The code itself knows no
instrument.

[`profiles/dtu_v0.yml`](../profiles/dtu_v0.yml) is a complete, commented example: one profile for
eight DTU test types. This page describes each section; the [usage guide](usage.md) shows where
each comes into play.

- [Skeleton](#skeleton)
- [Which files: `match`](#which-files-match)
- [Fields from paths: `path`, `filename`, `field_types`, `derive`](#fields-from-paths)
- [Grouping: runs and exposures](#grouping-runs-and-exposures)
- [Variants: per-test-type settings](#variants-per-test-type-settings)
- [Composition: `extends`](#composition-extends)
- [Concepts](#concepts)
- [Small tables: `tables`](#small-tables-tables)
- [Sidecars: `sidecars`](#sidecars-sidecars)
- [Per-run corrections: `overrides`](#per-run-corrections-overrides)
- [Browsing: `browse`](#browsing-browse)
- [Instrument plugins](#instrument-plugins)
- [Checking a profile](#checking-a-profile)

## Skeleton

```yaml
profile: myccd_v0             # the profile's name (used in table names: myccd_v0__files, ...)
extends: archon_base          # optional: a base profile to start from

match:                        # which files are this instrument's
  rel_path_regex: '(^|/)MYCCD_[^/]*\.fits$'

filename:                     # fields in the file name
  - name: frame
    regex: '^MYCCD_(?P<imtype>bias|flat|dark)_(?P<level>\d+\.\d+)_(?P<seq>\d+)\.fits$'
field_types: {level: float, seq: int}

grouping:
  exposure_key: [imtype, level, seq]

concepts:                     # what the files mean
  image_type: {field: imtype}
  exposure_time: {keyword: EXPTIME, unit: s}
  detector_temp: {keyword: CCDTEMP, unit: K}
  timestamp: {keyword: DATE-OBS}
```

Each section is optional, and a profile is useful from the first one: `match` alone already
sorts files by instrument for `discover`.

## Which files: `match`

```yaml
match:
  rel_path_regex: '(^|/)DTU_DT-[A-Z]+_\d+_[^/]*\.fits$'
```

A file belongs to the profile when the regex is found anywhere in its path (relative to the
source root; for git-annex, to the repo top). A profile without `match` is a base: it matches
nothing and is only used through `extends`. When two profiles match one file, `scan` reports an
`OVERLAP` instead of picking one: make the rules exclusive.

A source can also restrict which profiles are tried on it (`profiles:` in `sources.yml`).

## Fields from paths

```yaml
path:                          # searched in the whole relative path
  - name: standard
    regex: '^(?P<campaign>[^/]+)/(?P<testdir>[^/]+)/(?P<fp>[A-Z]+)/(?P<run>\d{8}-\d{6})/[^/]+$'
filename:                      # matched against the file name only
  - name: frame
    regex: '^DTU_DT-(?P<fp>[A-Z]+)_(?P<slot>\d+)_(?P<imtype>bias|flat|dark)(?:_(?P<level>\d+\.\d+))?_(?P<rep>\d+)_(?P<ts>[\d.T-]+)\.fits$'
field_types: {slot: int, rep: int, level: float}
derive:
  test_type: {from: testdir, map: {PTC: ptc, sflat: superflat}}
  imtype: {from: imtype, map: {Bias: bias}, default: image}
```

- Named groups (`(?P<name>...)`) become **fields**. In each list the first pattern that matches
  wins, so put specific patterns before general ones. Optional groups that did not match are
  left out.
- `field_types` casts fields to `int`, `float` or `str` (the default). A pattern whose values
  do not cast is skipped, and the next one is tried.
- `derive` adds or rewrites fields after matching, in order: `from` names the source field,
  `map` translates values (others pass through), `default` applies when the source field is
  absent.
- A file the profile matches but none of its `path` (or none of its `filename`) patterns parse is
  reported by `scan` as `UNPARSED`.

Fields are used for grouping, variants, concepts (`field:` and `field.X` in expressions) and are
stored with each path.

## Grouping: runs and exposures

```yaml
grouping:
  test_run: {rule: one_directory}       # the default and only rule so far
  exposure_key: [imtype, level, rep, ts]
  complete_by: slot
```

- A **test run** is the file's directory (relative to the repo top, so it is the same at every
  source holding the run).
- An **exposure** is the files of a run that share the `exposure_key` fields. Leave out fields
  that differ between files of one exposure, such as the detector slot of a focal plane. Without
  `exposure_key` each file is its own exposure.
- `complete_by` names a field whose values should each have the same number of files per run
  (every slot the same count); `scan` reports runs where they do not as `INCOMPLETE`.

Grouping is recomputed on every `resolve`, so changing it regroups files without re-reading
them.

## Variants: per-test-type settings

```yaml
variants:
  by: test_type                 # a field
  cases:
    ptc:
      grouping: {exposure_key: [imtype, level, rep, ts]}
    superflat:
      grouping: {exposure_key: [imtype, rep, ts]}
      concepts:
        back_bias: null         # `null` removes a mapping in this variant
```

When test types of one instrument share a filename grammar but differ in headers or grouping,
one profile covers them all: `variants.by` names the field that selects the case, and each case
is merged over the profile like `extends` (mappings merged key by key, other values replaced).
Values with no case use the profile as written. Discovery reports each variant separately
(`dtu_v0[ptc]`, files `dtu_v0.ptc.registry.yml`), since test types carry different cards.

## Composition: `extends`

```yaml
profile: dtu_v0
extends: archon_base
```

The base profile's sections are merged under this one's, key by key. Use a base (a profile with
no `match`) for what several instruments share, e.g. one controller family's keyword
conventions.

## Concepts

Concepts are the quantities people search by: a small core every profile should fill, and
others as the instrument allows. The vocabulary
([`concepts.yml`](../src/labcatalog/concepts/concepts.yml)) names them with a type and unit:

| concept | type, unit | notes |
|---|---|---|
| `device` | text | detector serial |
| `image_type` | text | readout kind: bias, exposure (an integration, lit or dark), ppump |
| `test_type` | text | ptc, dark, superflat, ... |
| `test_run` | text | test run identifier |
| `timestamp` | datetime | start of exposure (UTC) |
| `exposure_time` | s | time exposed to light |
| `dark_time` | s | total time accumulating dark current |
| `detector_temp` | K | measured |
| `detector_temp_setpoint` | K | |
| `light_source` | text | what emits: none, monochromator, led, laser, fe55, ... |
| `illumination_pattern` | text | what the optics put on the detector: flat, spot, mtf_usaf, speckle, ...; empty when dark |
| `wavelength` | nm | centre of narrowband light when reasonably known (monochromator setting, laser line, LED nominal peak) |
| `bandwidth` | nm | FWHM of narrowband light, when known |
| `color` | text | loose colour label (red, green, blue, white, ...) when the wavelength is not known; may be set alongside it |
| `bias_voltage`, `bias_voltage_setpoint` | V, per bias line | qualified |
| `back_bias` | V | substrate voltage |
| `gain` | electron/adu, per amplifier | qualified |

Text concepts such as `image_type`, `light_source`, `illumination_pattern` and `color` list
**known values** with their meanings (in `concepts.yml`, and in the catalog table
`concept_value`). The lists are open: a profile maps its instrument's strings onto them with
`map:` and declares any others it needs with `values:` (rare or instrument-specific things;
opmd_teststand declares `spectrum`). `labcatalog check` reports values neither lists. Only
values a detector lab elsewhere would use with the same meaning belong in the vocabulary;
one test stand's hardware or plans go in its profile. Both profiles keep the instrument's own
word as a profile concept (`daq_image_type`).

Numeric concepts also carry a plausible `range` (e.g. 1-400 K for temperatures), wide enough for
any lab test; `labcatalog check` reports values outside it. A profile's own concepts can give one
too (`range: [low, high]`).

A **qualified** concept has one value per qualifier (bias line, amplifier). A profile maps each
concept to exactly one **source**:

```yaml
concepts:
  device: {keyword: CCD_SERN}                         # a primary-header card
  image_type: {field: imtype}                         # a path/filename field
  exposure_time: {expr: "integrate_illum_s + integrate_illum_ms / 1000", unit: s}
  detector_temp: {keyword: T_DET_1, unit: degC}       # converted to K
  gain: {keyword: TAPGAIN, scope: "AMP.", unit: electron/adu}      # one value per amp HDU
  bias_voltage: {table: ARCHON_BIASES, column: Vmeas, unit: V}     # one value per table row
  od_setpoint: {pattern: "V_OD(?P<q>\\d+)ST", scope: SS_OXTESTCOND, type: float, unit: V,
                qualified: true}
  back_bias:
    keyword: backbias_volts
    unit: V
    fallback: {sidecar: run_metadata, path: test_metadata.backbias_volts, unit: V}
  wavelength: {plugin: my_lamp_wavelength}
```

Sources:

| source | value |
|---|---|
| `keyword: NAME` | a header card of the primary HDU; with `scope: REGEX`, of the HDUs whose EXTNAME matches (for a qualified concept, one value per HDU, qualified by EXTNAME). In HDF5 files the primary HDU is the root group's attributes and EXTNAME is the group or dataset path (`arrays/Image_0000`). A list of names (`keyword: [GAIN, CCDGAIN]`) takes the first one there is |
| `field: NAME` | a path/filename field |
| `expr: "..."` | arithmetic: numbers, `+ - * /`, parentheses, `min max abs round`; names are primary-header keywords, `field.NAME`, `concept.NAME`, and `kw("MJD-0BS")` for keywords that are not valid names. Also conditions (see [Conditions](#conditions)), which give a bool |
| `cases: [...]` | an ordered list of `{when: CONDITION, value: V}`: the first entry whose condition holds gives the value. `V` is a literal in the concept's unit, `null`, or another mapping (with its own `unit:`, `fallback:`...). An entry without `when` (last only) is the default. See [Conditions](#conditions) |
| `pattern: REGEX` | every card whose keyword matches (in `scope`); the qualifier is the group named `q` (else group 1, else the keyword) |
| `table: EXTNAME` | rows of a table declared under `tables:`; `column:` picks the value, the row key is the qualifier, `rows: REGEX` filters rows |
| `sidecar: NAME` | the value at `path:` (dotted keys; integers index lists) in a sidecar declared under `sidecars:`; for a qualified concept a mapping or list there gives one value per key |
| `present: NAME` | whether the file of a sidecar declared under `sidecars:` exists for this file (true/false; the concept must be `bool`). Taken from the scan's file list, so a git-annex sidecar whose content is not fetched counts as present, and a declaration with `drop: all` is enough |
| `plugin: NAME` | a function an instrument plugin registered |

`field`, `sidecar` and `present` need no headers (nor does a `cases:` or `expr:` that only
reads them), so they fill files whose content is not here yet (see
[Usage: resolve](usage.md#6-resolve)); the others wait for the file to be extracted (plugins
are not called without headers). A `datetime` value may be ISO 8601 or a compact
`YYYYMMDDhhmmss` (common in filenames), so a filename time can stand in for a header time:
`timestamp: {keyword: DATE-OBS, fallback: {field: ts}}`.

Options:

- `unit`: the unit the source is in; converted to the concept's unit (with pint: `degC` to `K`,
  `ms` to `s`, ...). A unit that does not convert is a profile error.
- `regex`: use only a part of a text value: the pattern must match the whole text, and its first
  group (or everything, without groups) is the value. No match gives no value. With
  `{keyword: _File/Name, regex: 'AndorSpeckle_(\d+)', unit: us}`, `AndorSpeckle_10000` is 10000 us.
  Applied before `map`.
- `map`: translate raw values (`{B: bias, D: exposure}`), e.g. an instrument's image-type
  strings onto the vocabulary's known values.
- `values`: values of a text concept this profile uses beyond the vocabulary's known ones, with
  their meanings (`values: {spectrum: "a spectrum of the light source"}`). Documentation and
  `check` only: editing it re-resolves nothing.
- `occurrence: first|last`: which copy of a duplicated card to use.
- `epoch: s|ms|us|ns` (datetime concepts): the source is Unix time in that unit; it becomes a
  UTC time (`{keyword: system_timestamp, scope: '^arrays/Image_\d+$', epoch: ns}` in magis).
- `format` (datetime concepts): a `strptime` format for text times that are not ISO 8601
  (`'%Y-%m-%d_%H-%M-%S'`). ISO 8601 and compact `YYYYMMDDhhmmss` need no format.
- `tz` (datetime concepts): the time zone a text time without an offset is in
  (`Europe/London`); it is stored as UTC, like every other time. Without `tz` such times are
  stored as written (FITS `DATE-OBS` is UTC by convention). On Windows `tz` needs the `tzdata`
  package.
- `fallback`: another mapping, tried when this one gives no value (e.g. a card missing from some
  frames, filled from the run plan).
- `type`, `unit`, `description`, `qualified`: give these to define a concept of the profile's own
  (`led`, `slot`, `dark_only_time` in dtu_v0). A profile cannot redefine a vocabulary concept.
  A deployment can add concepts for all its profiles with `resolve --concepts FILE`
  (same format as `concepts.yml`).
- `null` instead of a mapping removes one inherited through `extends` or in a variant.

Values that cannot be used (text in a number card, a unit that does not apply) are counted per
concept in the `resolve` report, never fatal.

### Conditions

`when:` in `cases:`, and `expr:` for a bool concept, take conditions: comparisons
(`== != < <= > >=`, chains like `0 < x <= 5`), `in` / `not in` with a literal list
(`field.test_type in ('fe55', 'dark')`), `and` / `or` / `not`, quoted text and `True`/`False`.
Text compares as text (stripped); a number against text that reads as a number (a padded DAQ
string such as `' 1'`) compares as numbers. A bare name is true when it is a non-zero number,
`true`/`T`/`yes`, or other non-empty text.

A condition that needs a name the file does not have is **unknown**, not false:
`x or unknown` is true when `x` is, `x and unknown` is false when `x` is, and otherwise the
result stays unknown. In `cases:` an unknown condition **stops the list**: the concept gets no
value, rather than a later entry's (often a default like `none`, which would claim more than
the file records). Where a missing name should count as a value, say so with
`coalesce(a, b, ...)`, the first argument that has a value:

```yaml
light_source:
  cases:
    - {when: "field.imtype == 'bias'", value: none}
    - when: "coalesce(concept.led_flag, 0) == 1 or coalesce(concept.plan_led, False)"
      value: led                        # an LED card that did not exist yet counts as off
    - {when: "concept.lamp_flag == 1 and concept.lamp_current > 0", value: monochromator}
    - {value: none}                     # reached only when the lamp record says off
wavelength:
  cases:
    - when: "concept.light_source == 'monochromator'"
      value: {keyword: MONOWL, unit: nm, fallback: {field: wl_tag, unit: nm}}
```

If no entry matches, the concept is stored as empty by rule (counted as decided, not missing).
When a rule can only decide some files, end it with `{undecided: true}` (with or without
`when`): those files get no value and stay counted as missing, as when nothing records it:

```yaml
light_source:                           # magis: only bias and dark runs are known to be unlit
  cases:
    - {when: "field.test_type in ('bias', 'dark')", value: none}
    - {undecided: true}
```

Concepts used through `concept.X` (in conditions and in case mappings) are computed first;
a cycle is a profile error.

## Small tables: `tables`

Some instruments keep metadata in binary table extensions, e.g. Archon bias voltages as rows of
`ARCHON_BIASES`:

```yaml
tables:
  - {extname: ARCHON_BIASES, key: name, label: label,
     columns: [enable, Vset, Vmeas, Iset, Imeas, order], max_rows: 500}
```

`extract` reads declared tables by column name (the column order may differ between files) into
the raw DB, storing identical tables once. `key` names the column that identifies a row (the
qualifier of `table:` concepts), `label` a description kept with it, `max_rows` a size guard
(checked from the header before reading). `discover` shows each table as a scope
`<EXTNAME>.rows` with keywords `<row key>.<column>`, so a table value gets the same analysis as a
header card. Changing the declaration re-reads only the tables.

## Sidecars: `sidecars`

Sidecars are files that belong to a run or a file: run plans, logs, configuration dumps. Which
files, their format and what their keys mean are instrument knowledge, so the profile declares
them:

```yaml
sidecars:
  - {name: run_metadata, rel_path: metadata.yml, parser: yaml, scope: run, drop: [file_manifest]}
  - {name: procedure_log, rel_path: procedure_log.txt, parser: text, scope: run}
  - {name: frame_log, rel_path: "{stem}.json", parser: json, scope: file}
  - {name: scope_trace, rel_path: "{stem}.csv", parser: csv, scope: file, drop: all}
```

- `scope: run`: `rel_path` is in the run's directory. `scope: file`: `rel_path` is a template over
  the file's fields plus `{stem}` (file name without extension) and `{name}`.
- `parser`: `yaml`, `json` or `text` (a list of lines) come with labcatalog; a plugin can add
  others. Unknown YAML tags (`!!python/tuple`) are read as plain data.
- Everything parsed is kept, so any key can be mapped later. `drop:` lists dotted key paths to
  leave out (`*` matches any key or list item at one level, e.g. `archon_moduleprops.*.*.label`);
  `drop: all` keeps no data but still records and links the file. A concept that reads a dropped
  path is a profile error.
- `extract` parses each sidecar once per distinct content; a changed sidecar is re-parsed and the
  files whose concepts read it are re-resolved.
- Concepts read sidecars with the `sidecar:` source, and whether one exists with `present:`
  (e.g. opmd_teststand's `run_complete`: the DAQ writes metadata.json when a run ends). Run pages
  in Datasette can show them (`browse.run_page`).

Not built yet: time-window joins (matching a monochromator or photodiode log to exposures by
time).

## Per-run corrections: `overrides`

Some facts were never recorded, or were recorded wrongly, and are only known from a person
looking at the frames or the lab book. A profile sets them per run, with the reason:

```yaml
overrides:
  - runs: [Oxford/CCD/E2V-CCD250-034/sflat_550/1/20201118-163730]
    set: {illumination_pattern: mtf_usaf}
    why: >-
      Run as a superflat, but the detector saw an MTF test pattern (USAF target) projected
      through the projection system. Seen in the frames (2026-12-24); metadata.json notes
      "gate width USAF".
```

- `runs`: run keys (the `run_key` column: repo-relative run directories); `*` and `?` are glob
  wildcards (`*` also matches `/`). A run key that matches no run is reported by `resolve`.
- `set`: values in the concept's own unit, for vocabulary concepts or concepts the profile
  defines (a concept the profile does not map gets a column). `null` clears a value. Only
  unqualified concepts can be overridden. A concept computed from an overridden one
  (`concept.X` in an `expr`) sees the override.
- `why` is required. The applied values and reasons go to the catalog table `run_override` and
  onto the run's page in Datasette, so a reader can tell a recorded value from a corrected one.
- Later entries win over earlier ones. Editing an entry re-resolves only the runs it matches.

## Browsing: `browse`

How the catalog looks in Datasette. Every key is optional.

```yaml
browse:
  facets:                       # per table kind: files, exposures, runs
    files: [test_type, image_type, slot, led]
    exposures: [test_type, image_type]
    runs: [test_type, led]
  sort_desc: {runs: timestamp_min}
  indexes: [exposure_time, dark_time, detector_temp, back_bias, device]
  run_page:
    sidecars:                   # run-scope sidecars to show on a run's page
      - {sidecar: run_metadata, path: test_metadata}
      - {sidecar: procedure_log}
    exposure_columns: [image_type, exposure_time, back_bias]
    test_types:                 # other columns for some test types
      dark: {exposure_columns: [dark_time, detector_temp]}
  run_prefix: Oxford/CCD/E2V-CCD250-034/
  plots:                        # chart dashboards (extra `charts`)
    concepts: [exposure_time, detector_temp, back_bias]
    color: image_type
    group: test_type
```

- `facets`: columns offered as facets. The default is `variant` plus the core text concepts.
- `sort_desc`: the column each table kind is sorted by, newest first. The default is
  `timestamp` (files) and `timestamp_min` (exposures, runs).
- `indexes`: concepts people search by range or value. A list applies to all three kinds; a
  mapping (`{files: [...], runs: [...]}`) per kind. On exposures and runs a number concept means
  its `<c>_min` and `<c>_max` columns. The sort column is always indexed. `resolve` creates and
  drops indexes to match.
- `run_page.sidecars`: what a run's page shows from its sidecars, whole or one key path.
  Mappings show as a key/value list, text as lines. `resolve` copies these into the catalog.
- `run_page.exposure_columns`: the columns of the exposures list on a run's page. A concept's name
  shows its value, or `lowest to highest` when an exposure's files differ; `<c>_min`, `<c>_max`
  and `<c>_n` name single columns.
- `run_page.test_types`: the same list for the runs of one test type (the `test_type` concept),
  instead of the profile's: `speckle: {exposure_columns: [motion_stage_position, exposure_time]}`.
  Other test types keep `exposure_columns`. Display only: run `labcatalog datasette` (or
  `package`) again after a change, not `resolve`.
- `home.run_columns`: the columns of the latest-runs list on the home page (default
  `variant`, `n_files`, `n_exposures`, `timestamp_min`), e.g. a run's notes.
- `run_prefix`: leading directories left out where run keys are shown (tables, home page), so
  `Oxford/CCD/E2V-CCD250-034/flat/1/20200316-175238` reads `flat/1/20200316-175238`. Display
  only: the stored key, links, filters, JSON/CSV and SQL keep the whole key, and hovering shows
  it. Default: the directories all the profile's runs share (worked out by `labcatalog
  datasette`; a run keeps at least its own directory name); `''` shows whole keys. A key that
  does not start with the prefix is shown whole.
- `plots`: the dashboards `labcatalog datasette` writes for the datasette-dashboards plugin.
  `concepts`: numeric files-table concepts to plot (default: the numeric core concepts the
  profile maps); `color`: the column the one-run charts colour by (default `image_type`);
  `group`: the column the all-runs charts split and filter by (default `test_type`, else
  `variant`); `plots: false` writes none for this profile.

Names that do not exist produce a warning and are skipped. Run `resolve` (indexes, run pages)
and `labcatalog datasette` (facets, sort, home page, run prefix, plots) after editing.

## Instrument plugins

When YAML is not enough (a value whose meaning depends on another card, a custom file format,
an existing header translator to wrap) the logic goes in an instrument plugin: a Python package
outside labcatalog that exposes a `Plugin` object (`name`, `version`, `register(registry)`)
under the entry-point group `labcatalog.plugins`. Through the registry it can add:

- concept functions, used with `{plugin: NAME}`: `registry.add_function(name, fn)`, where
  `fn(view)` returns a value, a `{qualifier: value}` mapping, or `None`;
- sidecar parsers, used with `parser: NAME`: `registry.add_parser(name, fn)`, `fn(data, rel_path)`;
- storage backends (`add_backend`, a new source `type:`) and header readers (`add_reader`).

The plugin's name and version are recorded with what it produced, so a run with a changed plugin
re-resolves. A profile that names a plugin that is not installed still loads; the mappings that
need it give no values, with a warning.

## Checking a profile

1. `labcatalog scan`: no `OVERLAP` or `UNPARSED` lines, and `matched=` counts what you expect.
   `INCOMPLETE` lines point at runs with missing files.
2. `labcatalog discover --out discovered/`: per variant, which cards vary and how; the draft lists
   the current mappings and, as commented-out mappings, what nothing reads yet.
3. `labcatalog resolve`: profile errors stop it before any file is read; `no value in N files`
   and `unusable value` lines show mappings that do not fit every file.
4. `labcatalog check`: per concept, coverage, range, implausible values (outside the
   vocabulary's `range`) and relations to filename fields. Expected relations confirm a
   mapping (DTU: lit time equals the filename `level`).
5. Browse the result, and compare a few values with the files' headers.

Sections not used by the code yet: `grouping.independent_variable` (the swept quantity of a
test, recorded for later analysis), `stable_keys` (placeholder).
