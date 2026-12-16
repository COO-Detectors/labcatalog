"""Bind a source to profiles and write file_path / file_content rows."""
from __future__ import annotations

import json
import sqlite3
from importlib import resources
from pathlib import Path

from .backends import make_backend
from .profiles import load_profiles, matching_profiles, parse_filename


def open_db(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(resources.files("labcatalog").joinpath("schema.sql").read_text())
    return db


def scan_source(source_cfg: dict, profiles: dict[str, dict], db: sqlite3.Connection) -> dict:
    backend = make_backend(source_cfg)
    only = source_cfg.get("profiles")
    stats = {"files": 0, "matched": 0, "unmatched": 0, "pending_hash": 0, "overlaps": []}

    for entry in backend.enumerate():
        stats["files"] += 1
        names = matching_profiles(profiles, entry.rel_path, only)
        if len(names) > 1:  # report, never silently resolve
            stats["overlaps"].append((entry.rel_path, names))
        prof_name = names[0] if len(names) == 1 else None
        fields = parse_filename(profiles[prof_name], entry.rel_path) if prof_name else None

        cid = backend.content_id(entry)
        status = "indexed" if prof_name and fields else "unmatched"
        if cid is None:
            status = "pending_hash" if status == "indexed" else status
            stats["pending_hash"] += 1
        stats["matched" if status != "unmatched" else "unmatched"] += 1

        if cid:
            db.execute(
                "INSERT INTO file_content(content_id, size, profile) VALUES (?,?,?) "
                "ON CONFLICT(content_id) DO NOTHING",
                (cid, entry.size, prof_name),
            )
        db.execute(
            "INSERT INTO file_path(source_id, rel_path, content_id, size, mtime, profile, fields_json, status) "
            "VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_id, rel_path) DO UPDATE SET content_id=excluded.content_id, "
            "size=excluded.size, mtime=excluded.mtime, profile=excluded.profile, "
            "fields_json=excluded.fields_json, status=excluded.status",
            (backend.id, entry.rel_path, cid, entry.size, entry.mtime, prof_name,
             json.dumps(fields) if fields else None, status),
        )
        if cid:
            db.execute(
                "INSERT INTO location(content_id, source_id, uri) VALUES (?,?,?) "
                "ON CONFLICT(content_id, source_id) DO UPDATE SET uri=excluded.uri",
                (cid, backend.id, entry.rel_path),
            )
    db.commit()
    return stats


def completeness(db: sqlite3.Connection, source_id: str) -> list[str]:
    """Report CCD slots whose file counts differ from the most common count."""
    rows = db.execute(
        "SELECT json_extract(fields_json,'$.slot') s, COUNT(*) FROM file_path "
        "WHERE source_id=? AND fields_json IS NOT NULL GROUP BY s", (source_id,)
    ).fetchall()
    if not rows:
        return []
    counts = [c for _, c in rows]
    mode = max(set(counts), key=counts.count)
    return [f"slot {s}: {c} files (expected {mode})" for s, c in rows if c != mode]
