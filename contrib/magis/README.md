# MAGIS run sidecars from the DAQ database

`export_run_sidecars.py` reads the MAGIS DAQ database (OPMD_dh's SQLite schema: procedures,
procedure_steps, artifacts) and writes one sidecar per run, `magis_run.yml`, at the run's
repository-relative directory under `--out`. It is standalone (Python 3.8+, PyYAML for YAML
output, or `--json` with no dependencies), read-only on the database, and not part of
labcatalog's core: knowledge of the OPMD_dh tables is instrument knowledge.

Try it on a copy of the database, writing to a scratch directory:

```bash
cp /localdata/magis/magis_db/db.sqlite /tmp/magis_db_copy.sqlite
python3 export_run_sidecars.py --db /tmp/magis_db_copy.sqlite --dry-run
python3 export_run_sidecars.py --db /tmp/magis_db_copy.sqlite --source-name db.sqlite --out /tmp/magis_sidecars --repo /localdata/magis/magis_testdata
```

Trial on pplxdaq30 (2026-12-24, copy of db.sqlite, first version of the script): dry run
`procedures=835 status_complete=645 status_error=42 status_no_steps=2 status_not_started=118
status_partial=28 type_unresolved=152`; with `--repo`, 299 sidecars written (536 runs not in
the checkout), 3.5 MB, all valid YAML. In those 299 runs every file name's step number equals
its step's `seq` (0-based), and 3,729 listed files are on disk, 39 missing (two runs).

The report counts runs written, runs without a stored path, runs whose directory is not in
`--repo`, runs whose `type_name` names no procedure type, and runs per derived status.
Existing sidecars are kept unless `--force`.

What a sidecar holds (see the script's docstring for every key):

- `run`: uuid, procedure type, device under test, times, the database's own status
  (`db_status`, always TODO today) and a `status` derived from the steps (complete, error,
  partial, not_started, no_steps), notes, git commit, `parameter_values`.
- `summary`: step counts per status, first step start, last step end, number of files.
- `steps`: each step's sequence number, status, times, plan (`gain`, `exposure_time` in
  microseconds, `nframes`) and its files.
- `files`: per file stem, its step, status and plan, so a profile can read a file's own
  step plan with a key path.

Format `magis-dh-run/2` (merged from the DAQ session's version, 2026-12-24) adds: `run.id`,
`run.operator` (id, name, institution; email only with `--operator-email`), `run.location`
(the constant "Oxford University OPMD Lab": the database records none, decided on the DAQ
side), `run.device` (component record and type), `procedure_type.procedure_class`,
`intake_catalog_path`, top-level `artifact_types`, each file's `artifact_type` (and
`metadata` when any), `traveler_entries` when a log entry applies, and counts of rows in
tables it does not export (`unexported_<table>`). Operator names lose trailing commas (Unix
account style `Name,,,`), and `--skip-no-files` leaves out runs whose steps list no files.
Runs stored with the same folder never overwrite each other's sidecar: the second is skipped
(`shared_folder_skipped`), even with `--force`; and with `--locate`, a stored folder that holds
none of a run's files does not count as its folder, so a run whose folder was split off later
is found by its file names.
Times are UTC in the database and written as
ISO 8601 with `Z` (file names, by contrast, use Europe/London local time). With `--repo` the
report also counts listed files missing from their run directory (`files_missing_in_repo`);
the sidecars themselves do not record presence. Moving the sidecars into the data repository
is a separate, deliberate step.

Renamed classes: 152 procedures (60 of the exported runs) have `type_name` MagisDark or
MagisBias, which match no `procedure_types.class_name`: OPMD_acq commit 986724d (2024-03-26)
renamed MagisDarkTest and MagisBiasTest and the table kept the old names. They are the same
procedures (decided by the user, 2026-12-24, "keep an eye on this in case we uncover
inconsistencies"), so `RENAMED_CLASSES` maps them and their sidecars carry
`run.procedure_type.matched_via_old_class_name` (counted as `type_via_rename`). Parameter
names changed too (older MagisDarkTest runs use `nframes_per_step`), so `parameter_values`
has no fixed layout. Any other mismatch stays `type_unresolved`.

Where the sidecars are: on pplxdaq30, `/home/weatherill/Documents/magis_sidecars/runs/`
(299 runs, `runs/<artifact_path>/magis_run.yml`), a separate folder for now (user: "we'll
integrate them eventually"); nothing is in magis_testdata. That export was made with
intermediate copies of this script (rename, `--source-name`, a `--locate` like this one) but
not the UTC `Z` times; re-export with this version to get those.

Runs moved by hand inside magis_testdata: `--locate` (with `--repo`) finds a run whose stored
directory is gone by its files' names and writes the sidecar at the run's current directory,
with a `moved:` block (original path, current path, files recorded and found). On pplxdaq30
this added 47 runs (e.g. `cameras/MTF/230300156/old/testing/<run>/`), 346 in all. Still
without sidecars: 17 runs (16 MagisDark, 1 MagisSuperflat; 189 files) that exist only as
git-annex objects with no path in the tree (found by the HDF5 `experiment metadata`
procedure_uuid), and 203 MagisMTF runs whose files were not found. **Do not run
`git annex dropunused` on magis_testdata**: it could delete those 17 runs' objects.
