#!/usr/bin/env python3
"""Export one YAML sidecar per run from the MAGIS DAQ database (OPMD_dh SQLite schema).

Standalone and read-only: the database is opened with `mode=ro`, nothing in it is changed,
and files are written only under --out (existing sidecars are kept unless --force). It is
not part of labcatalog's core: it knows the OPMD_dh tables, which is instrument knowledge.

Each run (OPMD_dh "procedure") gets `<out>/<artifact_path>/<name>` (default
`magis_run.yml`), where artifact_path is the run directory stored in the database, i.e. the
same repository-relative path as in the data repo (e.g.
`cameras/PTC_Continuous/240402597/2025-09-12_14-34-08`). Contents:

    format: magis-dh-run/1
    exported: <UTC time>, source_db: {name, sha256}
    run:      uuid, type_name, procedure_type (or null when type_name names no type; see
              RENAMED_CLASSES),
              device_under_test, create/start/end_time, db_status, status (from the steps),
              notes, code_git_commit/dirty, parameter_values, status_info, dset_metadata
    summary:  n_steps, steps per status, first_step_start, last_step_end, n_files
    steps:    [{seq, status, start, end, plan, files: [stems]}] in seq order
    files:    {<file stem>: {step: seq, status, plan}}   (stem = name without extension,
              so labcatalog key paths never contain a dot)

`status` is derived because the database never updates the procedure's own status (all
TODO): complete (every step COMPLETE), error (any ERROR), partial (some COMPLETE, rest TODO),
not_started (no step COMPLETE), no_steps. Times: the database stores UTC as
`YYYY-MM-DD HH:MM:SS.ffffff` with no zone (checked on pplxdaq30: create_time equals the UTC
run directory name, and every filename time, Europe/London, falls inside its step); they are
written as ISO 8601 with a `Z` (`2025-09-03T04:28:22.080069Z`); anything else is copied as is.
Step `seq` is 0-based and equals the first number in the file names (`...-009-0_...` = seq 9;
the second number is the file's index within the step).
Operators (names, emails) are left out. Values are not converted: plan exposure_time is in
microseconds, as the DAQ writes it.

    python export_run_sidecars.py --db db.sqlite --out /scratch/sidecars [--repo REPO]
           [--name magis_run.yml] [--source-name db.sqlite] [--json] [--force] [--dry-run]

--repo REPO only exports runs whose directory exists in that checkout (it is only read), and
counts listed files missing from their directory (files_missing_in_repo; the sidecars do not
record presence, which is the catalog's job). With --locate, a run whose stored directory is
gone is looked for by its files' names (every .H5 in the repo is indexed, .git skipped): if
the files found all sit in one directory, the sidecar is written there with a top-level
`moved: {original_artifact_path, current_path, n_files_recorded, n_files_found}` block, so
the sidecar's path is then not the database's artifact_path; files found in several
directories are left out (locate_ambiguous). --source-name sets source_db.name (default the
file name given, e.g. when exporting from a copy).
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

FORMAT = "magis-dh-run/1"
# type_name -> the class_name procedure_types still holds: OPMD_acq commit 986724d
# (2024-03-26) renamed these classes and procedure_types kept the old names. Same
# procedures (user, 2026-12-24; watch for inconsistencies). Sidecars matched this way carry
# run.procedure_type.matched_via_old_class_name. Parameter names changed over time too
# (older MagisDarkTest runs: nframes_per_step), so parameter_values has no fixed layout.
RENAMED_CLASSES = {"MagisDark": "MagisDarkTest", "MagisBias": "MagisBiasTest"}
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


def index_h5(repo: Path) -> dict[str, set[str]]:
    """File name -> repo-relative directories holding an .H5 of that name (.git skipped)."""
    where: dict[str, set[str]] = {}
    for d, subdirs, names in os.walk(repo):
        subdirs[:] = [s for s in subdirs if s != ".git"]
        rel = Path(d).relative_to(repo).as_posix()
        for n in names:
            if n.lower().endswith(".h5"):
                where.setdefault(n, set()).add(rel)
    return where


def _columns(db, table: str) -> set[str]:
    return {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}


def export(db_path: Path, out: Path | None, repo: Path | None = None,
           name: str = "magis_run.yml", as_json: bool = False, force: bool = False,
           dry_run: bool = False, source_name: str | None = None,
           locate: bool = False) -> dict:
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
                                          "friendly_name": r["friendly_name"]}
    steps_by_proc: dict[int, list] = {}
    for r in db.execute("SELECT * FROM procedure_steps ORDER BY procedure_id, procstepseq, id"):
        steps_by_proc.setdefault(r["procedure_id"], []).append(r)
    files_by_step: dict[int, list[str]] = {}
    for r in db.execute("SELECT path, step_id FROM artifacts ORDER BY path"):
        files_by_step.setdefault(r["step_id"], []).append(r["path"])

    where = index_h5(repo) if locate else {}
    source = {"name": source_name or db_path.name, "sha256": file_sha256(db_path)}
    exported = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats = Counter()
    docs = {}
    for p in db.execute("SELECT * FROM procedures ORDER BY id"):
        stats["procedures"] += 1
        rel = (p["artifact_path"] or "").strip("/")
        if not rel or ".." in PurePosixPath(rel).parts or PurePosixPath(rel).is_absolute():
            stats["no_artifact_path"] += 1
            continue
        moved = None
        if repo is not None and not (repo / rel).is_dir():
            recorded = [PurePosixPath(f).name for s in steps_by_proc.get(p["id"], [])
                        for f in files_by_step.get(s["id"], [])]
            found = {n: where[n] for n in recorded if n in where}
            dirs = {d for ds in found.values() for d in ds}
            if found and len(dirs) == 1:
                current = dirs.pop()
                moved = {"original_artifact_path": rel, "current_path": current,
                         "n_files_recorded": len(recorded), "n_files_found": len(found)}
                rel = current
                stats["moved"] += 1
            else:
                if len(dirs) > 1:
                    stats["locate_ambiguous"] += 1
                stats["not_in_repo"] += 1
                continue
        steps, files, statuses = [], {}, Counter()
        starts, ends = [], []
        for s in steps_by_proc.get(p["id"], []):
            plan = _json(s["plan_data"])
            stems = [_stem(f) for f in files_by_step.get(s["id"], [])]
            statuses[s["status"]] += 1
            start, end = utc(s["starttime"]), utc(s["endtime"])
            if start:
                starts.append(str(start))
            if end:
                ends.append(str(end))
            steps.append({"seq": s["procstepseq"], "status": s["status"],
                          "start": start, "end": end, "plan": plan, "files": stems})
            if repo is not None:
                for f in files_by_step.get(s["id"], []):
                    if not os.path.lexists(repo / rel / PurePosixPath(f).name):
                        stats["files_missing_in_repo"] += 1
            for stem in stems:
                if stem in files:
                    stats["duplicate_file_stem"] += 1
                files[stem] = {"step": s["procstepseq"], "status": s["status"], "plan": plan}
        ptype = types.get(p["type_name"])
        old = RENAMED_CLASSES.get(p["type_name"])
        if ptype is None and old in types:
            ptype = {**types[old], "matched_via_old_class_name": old}
            stats["type_via_rename"] += 1
        if ptype is None:
            stats["type_unresolved"] += 1
        run = {"uuid": p["uuid"], "type_name": p["type_name"], "procedure_type": ptype,
               "device_under_test": p["device_under_test_id"],
               "create_time": utc(p["create_time"]), "start_time": utc(p["start_time"]),
               "end_time": utc(p["end_time"]), "db_status": p["status"],
               "status": run_status(statuses), "notes": p["notes"],
               "code_git_commit": p["code_git_commit"], "code_git_dirty": p["code_git_dirty"]}
        for col in ("parameter_values", "status_info", "dset_metadata"):
            run[col] = _json(p[col]) if col in have else None
        doc = {"format": FORMAT, "exported": exported, "source_db": source, "run": run,
               "summary": {"n_steps": len(steps), "steps": dict(sorted(statuses.items())),
                           "first_step_start": min(starts) if starts else None,
                           "last_step_end": max(ends) if ends else None,
                           "n_files": len(files)},
               "steps": steps, "files": files}
        if moved:
            doc["moved"] = moved
        stats["status_" + run["status"]] += 1
        if dry_run:
            docs[rel] = doc
            stats["would_write"] += 1
            continue
        target = out / rel / name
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
    ap.add_argument("--source-name", help="source_db.name (default: the --db file name)")
    ap.add_argument("--locate", action="store_true",
                    help="with --repo: find runs moved inside the repo by their file names")
    ap.add_argument("--json", action="store_true", help="write JSON instead of YAML")
    ap.add_argument("--force", action="store_true", help="overwrite existing sidecars")
    ap.add_argument("--dry-run", action="store_true", help="count only, write nothing")
    a = ap.parse_args(argv)
    if not a.db.is_file():
        ap.error(f"no such database: {a.db}")
    if not a.dry_run and a.out is None:
        ap.error("--out is required (or --dry-run)")
    if a.json and a.name == "magis_run.yml":
        a.name = "magis_run.json"
    if a.locate and a.repo is None:
        ap.error("--locate needs --repo")
    r = export(a.db, a.out, a.repo, a.name, a.json, a.force, a.dry_run, a.source_name,
               a.locate)
    r.pop("docs", None)
    print(" ".join(f"{k}={v}" for k, v in r.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
