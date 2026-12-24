#!/usr/bin/env python3
"""Export one YAML sidecar per run from the MAGIS DAQ database (OPMD_dh SQLite schema).

Standalone and read-only: the database is opened with `mode=ro`, nothing in it is changed,
and files are written only under --out (existing sidecars are kept unless --force). It is
not part of labcatalog's core: it knows the OPMD_dh tables, which is instrument knowledge.

Each run (OPMD_dh "procedure") gets `<out>/<artifact_path>/<name>` (default
`magis_run.yml`), where artifact_path is the run directory stored in the database, i.e. the
same repository-relative path as in the data repo (e.g.
`cameras/PTC_Continuous/240402597/2025-09-12_14-34-08`). Contents:

    format: magis-dh-run/2
    exported: <UTC time>, source_db: {name, sha256}
    run:      id, uuid, type_name, procedure_type (or null when type_name names no type),
              operator (name, institution), location (constant RUN_LOCATION, not from the
              database), device_under_test (serial as stored),
              device (its component record, component type and location), create/start/end_time, db_status, status (from the steps),
              notes, code_git_commit/dirty, parameter_values, status_info, dset_metadata
    summary:  n_steps, steps per status, first_step_start, last_step_end, n_files
    steps:    [{seq, status, start, end, plan, files: [stems]}] in seq order
    artifact_types: {<name>: comment} for the types used in this run
    traveler_entries: log entries for this run or its device (only if there are any)
    files:    {<file stem>: {step: seq, status, artifact_type, plan}}   (stem = name without extension,
              so labcatalog key paths never contain a dot)

`status` is derived because the database never updates the procedure's own status (all
TODO): complete (every step COMPLETE), error (any ERROR), partial (some COMPLETE, rest TODO),
not_started (no step COMPLETE), no_steps. Times: the database stores UTC as
`YYYY-MM-DD HH:MM:SS.ffffff` with no zone (checked on pplxdaq30: create_time equals the UTC
run directory name, and every filename time, Europe/London, falls inside its step); run and
step times (and the summary's) are written as ISO 8601 with a `Z`
(`2025-09-03T04:28:22.080069Z`); anything else, and traveler_entries[].recorded_at (zone
unverified), is copied as stored. Step `seq` is 0-based and equals the first number in the
file names (`...-009-0_...` = seq 9; the second number is the file's index within the step).
Operator emails are left out unless --operator-email is given. Also left out, as they do not
describe the run: procedure_types.base_file_path/module_name and artifact_types.file_path_format
(templates the DAQ overwrites), and upd_local. Rows in tables this script does not know are
counted as unexported_<table>. Values are not converted: plan exposure_time is in
microseconds, as the DAQ writes it.

    python export_run_sidecars.py --db db.sqlite --out /scratch/sidecars [--repo REPO]
           [--name magis_run.yml] [--json] [--force] [--dry-run] [--source-name NAME]
           [--locate] [--operator-email] [--skip-no-files]

--repo REPO only exports runs whose directory exists in that checkout (it is only read), and
counts listed files missing from their directory (files_missing_in_repo; the sidecars do not
record presence, which is the catalog's job). --locate (needs --repo) finds a run whose stored
directory is gone by its files' names: if the files found all sit in one directory, the
sidecar is written there with a `moved:` block (otherwise found_in_several_dirs or
not_in_repo). --source-name sets source_db.name (e.g. when exporting from a copy).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

FORMAT = "magis-dh-run/2"

# Classes renamed in OPMD_acq commit 986724d (2024-03-26); procedure_types still has the old
# class_name. Only listed names are linked: any other mismatch still counts as type_unresolved.
RENAMED_CLASSES = {"MagisDark": "MagisDarkTest", "MagisBias": "MagisBiasTest"}

# Where every run was taken. Not from the database (it records no locations): confirmed by the
# MAGIS100 DAQ maintainer on 2026-12-24. The data set is historical, so this is a constant.
RUN_LOCATION = "Oxford University OPMD Lab"
_DB_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d+)?$")


def utc(value):
    """A database time (UTC, no zone) -> ISO 8601 with Z; other values unchanged."""
    if isinstance(value, str) and _DB_TIME.match(value):
        return value.replace(" ", "T") + "Z"
    return value


def _json(value):
    """A JSON column as stored (text) -> Python value; anything unparsable stays as text."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _stem(name: str) -> str:
    base = PurePosixPath(name).name
    return base.rsplit(".", 1)[0] if "." in base else base


def run_status(statuses: Counter) -> str:
    n = sum(statuses.values())
    if not n:
        return "no_steps"
    if statuses.get("ERROR"):
        return "error"
    done = statuses.get("COMPLETE", 0)
    if done == n:
        return "complete"
    return "partial" if done else "not_started"


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _columns(db, table: str) -> set[str]:
    return {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}


def index_files(repo: Path) -> dict[str, set[str]]:
    """File name -> repo-relative directories holding it (annex links count; .git skipped)."""
    index: dict[str, set[str]] = {}
    for root, dirs, names in os.walk(repo):
        dirs[:] = [d for d in dirs if d != ".git"]
        for n in names:
            if n.upper().endswith(".H5"):
                index.setdefault(n, set()).add(Path(root).relative_to(repo).as_posix())
    return index


# Tables whose contents reach the sidecars; rows anywhere else are reported, not ignored.
EXPORTED_TABLES = {"procedures", "procedure_steps", "artifacts", "procedure_types", "operators",
                   "components", "component_types", "locations", "artifact_types",
                   "traveler_entries"}


def _rows(db, table: str, key: str) -> dict:
    """{key value: row as dict} for a table, or {} when the database lacks it."""
    if not _columns(db, table):
        return {}
    return {r[key]: dict(r) for r in db.execute(f'SELECT * FROM "{table}"')}


def _pick(row: dict | None, *names: str) -> dict | None:
    return {n: row.get(n) for n in names} if row else None


def export(db_path: Path, out: Path | None, repo: Path | None = None,
           name: str = "magis_run.yml", as_json: bool = False, force: bool = False,
           dry_run: bool = False, source_name: str | None = None,
           locate: bool = False, operator_email: bool = False,
           skip_no_files: bool = False) -> dict:
    """Write the sidecars; returns counts (and the documents when dry_run)."""
    if locate and repo is None:
        raise ValueError("locate needs repo")
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    have = _columns(db, "procedures")
    types = {}
    if _columns(db, "procedure_types"):
        for r in db.execute("SELECT * FROM procedure_types"):
            if r["class_name"]:
                types[r["class_name"]] = {"name": r["oneword_name"],
                                          "friendly_name": r["friendly_name"],
                                          "procedure_class": r["procclass"]}
    op_fields = ("id", "name", "institution") + (("email",) if operator_email else ())
    operators = {k: _pick(v, *op_fields) for k, v in _rows(db, "operators", "id").items()}
    for op in operators.values():   # names taken from the Unix account can end in ",,,"
        if isinstance(op["name"], str):
            op["name"] = op["name"].rstrip(", ")
    locations = {k: _pick(v, "descriptive_name", "lat", "lon")
                 for k, v in _rows(db, "locations", "id").items()}
    comp_types = {k: _pick(v, "descriptive_name", "manufacturer", "manufacturer_part_number",
                           "supplier", "supplier_part_number")
                  for k, v in _rows(db, "component_types", "id").items()}
    devices = {}
    for k, v in _rows(db, "components", "project_serial_number").items():
        devices[k] = {**_pick(v, "project_serial_number", "manufacturer_serial_number", "notes"),
                      "parent": v["parent_id"], "type": comp_types.get(v["typeid"]),
                      "location": locations.get(v["location_id"]),
                      "entered_by": operators.get(v["entered_by_id"])}
    afact_types = _rows(db, "artifact_types", "name")
    travelers = list(_rows(db, "traveler_entries", "id").values())
    steps_by_proc: dict[int, list] = {}
    for r in db.execute("SELECT * FROM procedure_steps ORDER BY procedure_id, procstepseq, id"):
        steps_by_proc.setdefault(r["procedure_id"], []).append(r)
    files_by_step: dict[int, list[str]] = {}
    afact = {}
    for r in db.execute("SELECT * FROM artifacts ORDER BY path"):
        files_by_step.setdefault(r["step_id"], []).append(r["path"])
        afact[r["path"]] = (r["afact_type_id"], _json(r["_afact_metadata"]))

    source = {"name": source_name or db_path.name, "sha256": file_sha256(db_path)}
    exported = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats = Counter()
    index = index_files(repo) if locate and repo is not None else {}
    docs, targets = {}, set()
    for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        if t not in EXPORTED_TABLES and not t.startswith("sqlite_"):
            n = db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            if n:
                stats["unexported_" + t] = n
    for p in db.execute("SELECT * FROM procedures ORDER BY id"):
        stats["procedures"] += 1
        rel = (p["artifact_path"] or "").strip("/")
        if not rel or ".." in PurePosixPath(rel).parts or PurePosixPath(rel).is_absolute():
            stats["no_artifact_path"] += 1
            continue
        if skip_no_files and not any(files_by_step.get(s["id"])
                                     for s in steps_by_proc.get(p["id"], [])):
            stats["skipped_no_files"] += 1
            continue
        moved = None
        names = [f for s in steps_by_proc.get(p["id"], []) for f in files_by_step.get(s["id"], [])]
        # With --locate, a folder holding none of the run's files is not its folder: runs that
        # shared one folder may since have been split up.
        elsewhere = locate and names and not any(
            os.path.lexists(repo / rel / PurePosixPath(f).name) for f in names) and any(
            f in index for f in names)
        if repo is not None and (elsewhere or not (repo / rel).is_dir()):
            found = [f for f in names if f in index]
            where = {d for f in found for d in index[f]}
            if len(where) != 1:
                stats["found_in_several_dirs" if where else "not_in_repo"] += 1
                continue
            moved = {"original_artifact_path": rel, "current_path": where.pop(),
                     "n_files_recorded": len(names), "n_files_found": len(found)}
            rel = moved["current_path"]
            stats["moved"] += 1
        steps, files, statuses = [], {}, Counter()
        starts, ends = [], []
        for s in steps_by_proc.get(p["id"], []):
            plan = _json(s["plan_data"])
            paths = files_by_step.get(s["id"], [])
            stems = [_stem(f) for f in paths]
            statuses[s["status"]] += 1
            start, end = utc(s["starttime"]), utc(s["endtime"])
            if start:
                starts.append(str(start))
            if end:
                ends.append(str(end))
            steps.append({"seq": s["procstepseq"], "status": s["status"],
                          "start": start, "end": end, "plan": plan, "files": stems})
            if repo is not None:
                for f in paths:
                    if not os.path.lexists(repo / rel / PurePosixPath(f).name):
                        stats["files_missing_in_repo"] += 1
            for path, stem in zip(paths, stems):
                if stem in files:
                    stats["duplicate_file_stem"] += 1
                atype, ameta = afact[path]
                files[stem] = {"step": s["procstepseq"], "status": s["status"],
                               "artifact_type": atype, "plan": plan}
                if ameta:
                    files[stem]["metadata"] = ameta
        ptype = types.get(p["type_name"])
        old = RENAMED_CLASSES.get(p["type_name"])
        if ptype is None and old in types:
            ptype = {**types[old], "matched_via_old_class_name": old}
            stats["type_via_rename"] += 1
        if ptype is None:
            stats["type_unresolved"] += 1
        run = {"id": p["id"], "uuid": p["uuid"], "type_name": p["type_name"], "procedure_type": ptype,
               "operator": operators.get(p["operator_id"]),
               "location": RUN_LOCATION,
               "device_under_test": p["device_under_test_id"],
               "device": devices.get(p["device_under_test_id"]),
               "create_time": utc(p["create_time"]), "start_time": utc(p["start_time"]),
               "end_time": utc(p["end_time"]), "db_status": p["status"],
               "status": run_status(statuses), "notes": p["notes"],
               "code_git_commit": p["code_git_commit"], "code_git_dirty": p["code_git_dirty"]}
        stats["operator_unresolved"] += run["operator"] is None
        stats["device_unresolved"] += run["device"] is None
        for col in ("intake_catalog_path", "parameter_values", "status_info", "dset_metadata"):
            run[col] = _json(p[col]) if col in have else None
        doc = {"format": FORMAT, "exported": exported, "source_db": source, "run": run,
               "summary": {"n_steps": len(steps), "steps": dict(sorted(statuses.items())),
                           "first_step_start": min(starts) if starts else None,
                           "last_step_end": max(ends) if ends else None,
                           "n_files": len(files)},
               "artifact_types": {t: (afact_types.get(t) or {}).get("comment")
                                  for t in sorted({f["artifact_type"] for f in files.values()
                                                   if f["artifact_type"]})},
               "steps": steps, "files": files}
        log = [{"recorded_at": t["recorded_at"], "entry_type": t["entry_type"],
                "notes": t["notes"], "metadata": _json(t["traveler_metadata"]),
                "component": t["component_id"], "this_run": t["procedure_id"] == p["id"],
                "entered_by": operators.get(t["operator_id"])}
               for t in travelers if t["procedure_id"] == p["id"] or
               (t["procedure_id"] is None and t["component_id"] == p["device_under_test_id"])]
        if log:
            doc["traveler_entries"] = log
        if moved:
            doc["moved"] = moved
        stats["status_" + run["status"]] += 1
        if dry_run:
            docs[rel] = doc
            stats["would_write"] += 1
            continue
        target = out / rel / name
        if target in targets:       # one sidecar per folder: never replace another run's
            stats["shared_folder_skipped"] += 1
            continue
        targets.add(target)
        if target.exists() and not force:
            stats["kept_existing"] += 1
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(_dump(doc, as_json), encoding="utf-8")
        tmp.replace(target)
        stats["written"] += 1
    db.close()
    result = dict(sorted(stats.items()))
    if dry_run:
        result["docs"] = docs
    return result


def _dump(doc, as_json: bool) -> str:
    if as_json:
        return json.dumps(doc, indent=1, sort_keys=False, default=str) + "\n"
    import yaml   # PyYAML

    return yaml.safe_dump(json.loads(json.dumps(doc, default=str)), sort_keys=False,
                          allow_unicode=True, width=100)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", type=Path, required=True, help="OPMD_dh SQLite file (read-only)")
    ap.add_argument("--out", type=Path, help="directory to write the run tree under")
    ap.add_argument("--repo", type=Path, help="only runs whose directory exists here")
    ap.add_argument("--name", default="magis_run.yml", help="sidecar file name per run")
    ap.add_argument("--json", action="store_true", help="write JSON instead of YAML")
    ap.add_argument("--force", action="store_true", help="overwrite existing sidecars")
    ap.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    ap.add_argument("--source-name", help="database name to record (default: the --db name)")
    ap.add_argument("--locate", action="store_true",
                    help="with --repo: find moved runs by file name; write at the current path")
    ap.add_argument("--operator-email", action="store_true", help="include operator emails")
    ap.add_argument("--skip-no-files", action="store_true",
                    help="leave out runs for which the database lists no files")
    a = ap.parse_args(argv)
    if not a.db.is_file():
        ap.error(f"no such database: {a.db}")
    if not a.dry_run and a.out is None:
        ap.error("--out is required (or --dry-run)")
    if a.locate and a.repo is None:
        ap.error("--locate needs --repo")
    if a.json and a.name == "magis_run.yml":
        a.name = "magis_run.json"
    r = export(a.db, a.out, a.repo, a.name, a.json, a.force, a.dry_run, a.source_name, a.locate, a.operator_email,
               a.skip_no_files)
    r.pop("docs", None)
    print(" ".join(f"{k}={v}" for k, v in r.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
