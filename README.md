# labcatalog

A metadata catalog for **lab detector test data**: CCD/CMOS/IR characterization runs (PTC, QE,
dark, linearity, ...) stored as FITS or HDF5 files. It answers questions like "which flats of device X
were taken at -70 V back bias and 160 K?" without opening the files, and gives a browsable web
view of runs, exposures and files.

It is built for labs with several test stands that write different headers, filenames and
sidecar files. Nothing instrument-specific lives in the code: each instrument is described by a
**profile** (a YAML file) and, where YAML is not enough, by an **instrument plugin**.

Status: early (version from git tags; `labcatalog --version`). Works end to end on DTU (Archon) data; a second instrument (Oxford
OPMD) is next. See [Status](#status).

## How it works

```
 sources.yml          profiles/*.yml
 (where files live)   (how to read them)
        │                   │
        ▼                   ▼
      scan  ──►  extract  ──►  discover  ──►  resolve  ──►  datasette
   files, IDs,   every header   what the      concepts      browse in
   profile       card, tables,  headers hold  (exposure     a browser
   match         sidecars       (draft        time, temp,
                                profile)      voltages...)
```

1. **scan** lists the files of a source (a plain directory or a git-annex repo), gives each a
   content ID (`sha256:...`, so the same bytes are one file wherever they are) and matches it to
   a profile.
2. **extract** reads every header card of every HDU into a separate raw DB, plus the small
   tables and sidecar files (run plans, logs) the profile declares.
3. **discover** reports what the headers hold (types, units, what varies per run, file or HDU)
   and writes a draft profile for a human to review.
4. **resolve** turns headers, filename fields and sidecars into **concepts** with units
   (`exposure_time` in s, `detector_temp` in K, `bias_voltage` per bias line, ...) and builds
   per-profile tables of files, exposures and runs. **check** then measures each mapping
   against the data: coverage, ranges, implausible values, relations to filename fields.
5. **datasette** writes the configuration to browse the catalog with
   [Datasette](https://datasette.io/); **package** writes a self-contained, read-only copy to
   serve from a machine without the data.

Without a profile ("zero-config"), scan, extract and discover still work, so you can see what a
new instrument's files contain before writing anything.

## Install

Python 3.12 or newer.

```bash
pip install -e '.[fits,serve]'
```

The extras: `fits` (astropy, needed to read FITS), `hdf5` (h5py, needed to read HDF5), `serve` (Datasette and labcatalog's display
plugin), `charts` (chart plugins for Datasette), `tiled` (the Tiled server), `dev`
(pytest). With [uv](https://docs.astral.sh/uv/): `uv sync --extra fits --extra serve`.

## Quick start

Look at a directory of FITS files with no configuration:

```bash
labcatalog extract --root /data/my_run --db catalog.db --raw-db raw.db --scan
labcatalog discover --db catalog.db --raw-db raw.db --out discovered/
```

Catalog DTU data with the shipped profile and browse it:

```bash
labcatalog extract --root ~/dettest_data/DTU_dettest --profiles profiles --db dtu.db --raw-db dtu_raw.db --scan
labcatalog resolve --db dtu.db --raw-db dtu_raw.db --profiles profiles
labcatalog datasette --db dtu.db --profiles profiles --out metadata.yml
datasette dtu.db -m metadata.yml
```

Then open http://127.0.0.1:8001/. Each command can be re-run at any time: only what changed is
read again.

## Documentation

- [Usage guide](docs/usage.md): the workflow step by step, sources, keeping a catalog up to
  date, the databases, troubleshooting, Python API, command reference.
- [Writing profiles](docs/profiles.md): every profile section, with examples.
- [Querying from code and AI tools](docs/api.md): JSON, SQL, GraphQL and MCP access to a served
  catalog.
- [Architecture](docs/architecture.md): code layout, data model, plugins.
- [`profiles/dtu_v0.yml`](profiles/dtu_v0.yml): a complete, commented real profile.
- [`profiles/opmd_teststand.yml`](profiles/opmd_teststand.yml): a second instrument (Oxford
  OPMD), with per-output voltage patterns and JSON run notes.
- [`profiles/magis.yml`](profiles/magis.yml): MAGIS-100 science cameras, HDF5 files with no
  sidecars (paths, filenames and HDF5 attributes only).

Plots and analysis (PTC curves, QE, ...) are not part of labcatalog: they are done in the
external analysis tool eregion.

## Status

Built: posix and git-annex sources, content identity, header/table/sidecar extraction (FITS and
HDF5 headers), discovery,
the concept layer with generated tables and indexes, Datasette metadata and display plugin
(with chart dashboards and which files are present in an annex checkout),
packages for serving elsewhere, notes on runs and files (in a git repository of their own), and (as a spike) Tiled access to pixel data by content ID.
Profiles for three instruments (DTU, Oxford OPMD, MAGIS-100 cameras).

Not built yet: time-window sidecar joins (monochromator and
photodiode logs), a background hasher, image previews, Tiled table
data. Some settings in [`sources.example.yml`](sources.example.yml) are placeholders for
these and marked as such.

## Development

```bash
uv run --extra fits --extra dev --extra serve pytest -q
```

Tests build small synthetic DTU-shaped FITS trees; no real data is needed. GitHub Actions
(`.github/workflows/tests.yml`) runs them on every push to main and on pull requests:
Ubuntu with Python 3.12, 3.13 and 3.14 (all extras), and Windows with 3.13 (reported, not yet
required to pass).

The version comes from git tags via setuptools-scm (`labcatalog --version`): a release is a
tag such as `v0.1.0` (pre-releases `v0.1.0a1`, PEP 440); between tags the version reads
like `0.1.1.dev3+g1a2b3c4`. It is
written to `src/labcatalog/_version.py` at install time (not tracked) and recorded in package
manifests.
[CLAUDE.md](CLAUDE.md) holds the design rules and detailed notes for coding sessions.
