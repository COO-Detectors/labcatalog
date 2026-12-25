# labcatalog

[![tests](https://github.com/COO-Detectors/labcatalog/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/COO-Detectors/labcatalog/actions/workflows/tests.yml)
[![release](https://img.shields.io/github/v/tag/COO-Detectors/labcatalog?include_prereleases&sort=semver&label=release)](https://github.com/COO-Detectors/labcatalog/tags)
![python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue)

A searchable catalog of your **detector test data**: CCD, CMOS and IR characterization runs
(PTC, QE, darks, superflats, linearity, ...) stored as FITS or HDF5 files.

labcatalog reads the headers, filenames and sidecar files (run plans, logs) your test stands
already write, and turns them into a catalog you can browse in a web browser or query from
scripts. Then a question like *"which flats of device X were taken at -70 V back bias and
160 K?"* is a filter on a web page, not an afternoon of opening files.

## What you get

- **A web view of every run, exposure and file**, newest first: test type, device, exposure
  time, temperature, voltages, light source, with units. Filter and facet on any of them.
- **Run pages** showing the run's plan and log, its exposures, and the notes people have left.
- **Notes**: "amp 3 is broken", "light leak in this dark". Anyone can add one from the command
  line. Notes are informational and never change a value.
- **Download links** to the files, from the data server you already have.
- **Access for scripts and AI tools**: JSON, SQL, GraphQL and MCP through the same server, and
  per-amplifier pixel access by file ID (Tiled, experimental).
- **A standalone copy** you can serve from any machine, without the data or a checkout.

labcatalog catalogs and browses. Analysis (PTC curves, QE, ...) is left to your analysis tools,
which can read the catalog.

## Is it for you?

It is built for labs with **several test stands that each write things differently**: different
acquisition software, header keywords, filename schemes and sidecar files. Each instrument is
described in a YAML **profile**, so adding one means writing a profile, not changing code.

- Data in **plain directories** or **git-annex / DataLad repositories**. Annex files that aren't
  fetched locally are still catalogued from their paths and sidecars.
- A file is identified by its content (SHA-256), not its path. Data copied from a lab machine
  to a NAS is the same entry in two places and isn't read twice.
- Re-running a command only reads what changed, so keeping the catalog current is a cron job.
- Everything is stored in SQLite: one small catalog file to serve, plus a larger file holding
  every raw header card.

## Try it on your own files

Install it (Python 3.12 or newer):

```bash
pip install -e '.[fits,hdf5,serve]'
```

Point it at a directory of FITS or HDF5 files. No configuration is needed for this step:

```bash
labcatalog extract --root /data/my_run --db catalog.db --raw-db raw.db --scan
labcatalog discover --db catalog.db --raw-db raw.db --out discovered/
```

`discover` lists every header keyword it found, with its type, unit and whether it is constant,
varies per run, per file or per amplifier. It also writes a draft profile
(`discovered/*.draft.yml`) to start from. To look at the raw header cards in a browser, run
`datasette catalog.db raw.db`.

## Setting it up for your lab

1. **Say where the data lives.** For one directory or annex repo, pass `--root DIR`. For
   several, such as the lab machine and the NAS, write a `sources.yml` (see
   [sources.example.yml](sources.example.yml)).
2. **Describe each instrument in a profile.** It says which files belong to the instrument,
   what the filename fields mean, and which header keyword or sidecar entry gives each
   quantity, in which unit. Start from the draft `discover` wrote, or from one of the
   [shipped profiles](profiles/).
3. **Build and check the catalog.**
   ```bash
   labcatalog extract --sources sources.yml --profiles profiles --db lab.db --raw-db lab_raw.db --scan
   labcatalog resolve --db lab.db --raw-db lab_raw.db --profiles profiles
   labcatalog check   --db lab.db --profiles profiles
   ```
   `check` shows, for each quantity, how many files have a value, its range, and values that
   look implausible, so you can fix the profile before anyone relies on it.
4. **Serve it.**
   ```bash
   labcatalog datasette --db lab.db --profiles profiles --out metadata.yml
   datasette lab.db -m metadata.yml
   ```
   To serve it from another machine, `labcatalog package` writes a self-contained, read-only
   copy.
5. **Keep it current.** Re-run steps 3 and 4 when data arrives (e.g. from cron). Only new or
   changed files are read.

The [usage guide](docs/usage.md) walks through each step with real output.

## Documentation

| I want to... | Read |
|---|---|
| catalog data, keep it up to date, serve it, fix problems | [Usage guide](docs/usage.md) |
| write or change a profile for an instrument | [Writing profiles](docs/profiles.md) |
| query the catalog from a script or an AI tool | [Querying from code and AI tools](docs/api.md) |
| see a complete real profile | [`dtu_v0.yml`](profiles/dtu_v0.yml) (Archon, FITS, 8 test types), [`opmd_teststand.yml`](profiles/opmd_teststand.yml) (FITS, JSON run notes), [`magis.yml`](profiles/magis.yml) (HDF5) |
| understand or extend the code | [Architecture](docs/architecture.md) |

## Status

Early alpha (`labcatalog --version`). It is used on data from three test stands (DTU Archon
CCDs, the Oxford OPMD CCD stand, the MAGIS-100 cameras). The profile format and database layout
may still change between releases.

Not built yet: joining time-series logs (monochromator, photodiode) to exposures by time,
background hashing of large plain-directory sources, image previews, and table data over Tiled.

## Development

```bash
uv sync --extra fits --extra hdf5 --extra dev --extra serve --extra tiled --extra charts
uv run --no-sync pytest -q
uv run --no-sync ruff check .
uv run --no-sync mypy
```

The tests build small synthetic data trees, so no real data is needed. GitHub Actions runs the
tests, ruff (lint) and mypy (types) on every push and pull request. Versions come from git tags (`v0.1.0a1`, `v0.1.0`) via
setuptools-scm. [docs/architecture.md](docs/architecture.md) describes the code, and
[CLAUDE.md](CLAUDE.md) holds the design rules and detailed notes.
