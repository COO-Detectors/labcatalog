"""The two SQLite databases. All SQL lives here; pipeline stages call methods.

- Catalog: paths, content, locations, discovered attributes, concepts (schema.sql). The
  per-profile tables generated from concepts are built in concepts/tables.py.
- RawHeaderStore: every header card of every HDU, keyed by content_id (raw_schema.sql). Kept in a
  separate file because it is large and only discovery and re-extraction read it.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .identity import PROVISIONAL, is_provisional
from .model import UNPROFILED, Card, FileRecord, Hdu, PathRow, TableData

if TYPE_CHECKING:
    from .config import ProfileSet
    from .discover.registry import Registry


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _schema(name: str) -> str:
    return resources.files("labcatalog").joinpath(name).read_text()


@dataclass
class DbView:
    """A bare connection, for code that only reads a catalog's `.db` (e.g. a package copy)."""
    db: sqlite3.Connection


class _Store:
    SCHEMA = ""
    WAL = False

    def __init__(self, path: str | Path):
        self.path = path
        self.db = sqlite3.connect(path)
        if self.WAL:
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_schema(self.SCHEMA))

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.commit()
        self.close()


class Catalog(_Store):
    SCHEMA = "schema.sql"
    # Columns added after a table shipped: (table, column, type). CREATE IF NOT EXISTS leaves
    # an older DB's table as it was, so these are added on open.
    ADDED_COLUMNS = [("resolution", "rel_path", "TEXT"), ("resolution", "run_key", "TEXT"),
                     ("resolution", "exposure_key", "TEXT"), ("resolution", "headers", "INTEGER"),
                     ("resolution", "present", "INTEGER"), ("file_path", "present", "INTEGER")]

    def __init__(self, path: str | Path):
        super().__init__(path)
        # sidecar_link before it had source_id: derived data, rebuilt by the next extract
        if not any(r[1] == "source_id" for r in self.db.execute("PRAGMA table_info(sidecar_link)")):
            self.db.execute("DROP TABLE sidecar_link")
            self.db.executescript(_schema(self.SCHEMA))
        for table, col, typ in self.ADDED_COLUMNS:
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        # after the columns exist (an older catalog's resolution has no run_key)
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_resolution_run ON resolution(profile, run_key)")

    # -- paths and content ------------------------------------------------------------------

    def upsert_path(self, source_id: str, rel_path: str, content_id: str | None,
                    size: int | None, mtime: float | None, profile: str | None,
                    fields: dict | None, status: str, present: bool | None = None,
                    key_id: str | None = None) -> None:
        """key_id: the provisional ID of the annex key the file has now (Backend.key_id)."""
        old = self.db.execute(
            "SELECT content_id, size, mtime FROM file_path WHERE source_id=? AND rel_path=?",
            (source_id, rel_path)).fetchone()
        self._learn(key_id, content_id)
        if old and old[0] is not None and (old[0] != key_id or is_provisional(content_id)):
            unchanged = old[1] == size and old[2] == mtime
            if (content_id is not None and content_id != old[0]) or (content_id is None and not unchanged):
                self._supersede(source_id, rel_path, old[0])
        self.db.execute(
            "INSERT INTO file_path(source_id, rel_path, content_id, size, mtime, profile, fields_json, "
            "status, present) VALUES (?,?,?,?,?,?,?,?,?) "
            # Keep a hash filled in later (extract/hasher) while (size, mtime) is unchanged.
            "ON CONFLICT(source_id, rel_path) DO UPDATE SET "
            "content_id=CASE WHEN excluded.content_id IS NOT NULL THEN excluded.content_id "
            "  WHEN file_path.size IS excluded.size AND file_path.mtime IS excluded.mtime "
            "  THEN file_path.content_id END, "
            "status=CASE WHEN excluded.status='pending_hash' AND file_path.content_id IS NOT NULL "
            "  AND file_path.size IS excluded.size AND file_path.mtime IS excluded.mtime "
            "  THEN 'indexed' ELSE excluded.status END, "
            "size=excluded.size, mtime=excluded.mtime, profile=excluded.profile, "
            "fields_json=excluded.fields_json, present=excluded.present",
            (source_id, rel_path, content_id, size, mtime, profile,
             json.dumps(fields) if fields else None, status,
             None if present is None else int(bool(present))),
        )

    def record_content(self, source_id: str, rel_path: str, content_id: str,
                       size: int | None, profile: str | None, key_id: str | None = None) -> None:
        """Attach a known content_id to a path: content row, location, and the path row itself.
        key_id is the provisional ID of the annex key the file has now: a real content_id
        replaces that ID everywhere (rekey), as both name the same bytes. Any other ID the path
        had was another file's, and is superseded."""
        self._learn(key_id, content_id)
        old = self.db.execute("SELECT content_id FROM file_path WHERE source_id=? AND rel_path=?",
                              (source_id, rel_path)).fetchone()
        if old and old[0] is not None and old[0] != content_id:
            self._supersede(source_id, rel_path, old[0])
        # A touched-but-unchanged file (posix: mtime moved, same bytes) was superseded only
        # provisionally by upsert_path; the hash shows the content is still here.
        self.db.execute("DELETE FROM superseded WHERE source_id=? AND rel_path=? AND content_id=?",
                        (source_id, rel_path, content_id))
        self.db.execute(
            "INSERT INTO file_content(content_id, size, profile) VALUES (?,?,?) "
            "ON CONFLICT(content_id) DO NOTHING",
            (content_id, size, profile),
        )
        self.db.execute(
            "INSERT INTO location(content_id, source_id, uri) VALUES (?,?,?) "
            "ON CONFLICT(content_id, source_id) DO UPDATE SET uri=excluded.uri",
            (content_id, source_id, rel_path),
        )
        self.db.execute(
            "UPDATE file_path SET content_id=?, status=CASE WHEN status='pending_hash' THEN 'indexed' "
            "ELSE status END WHERE source_id=? AND rel_path=?",
            (content_id, source_id, rel_path),
        )

    def _learn(self, key_id: str | None, content_id: str | None) -> None:
        """The present annex key and a real ID name the same bytes: record it, once."""
        if (key_id is not None and content_id is not None and not is_provisional(content_id)
                and self.canonical(key_id) != content_id):
            self.rekey(key_id, content_id)

    def canonical(self, content_id: str | None) -> str | None:
        """The sha256 ID a hashed provisional ID stands for; any other ID unchanged."""
        if not is_provisional(content_id):
            return content_id
        r = self.db.execute("SELECT content_id FROM content_alias WHERE alias=?",
                            (content_id,)).fetchone()
        return r[0] if r else content_id

    def aliases(self, content_id: str) -> list[str]:
        """Provisional IDs that were replaced by this content_id."""
        return [r[0] for r in self.db.execute(
            "SELECT alias FROM content_alias WHERE content_id=? ORDER BY alias", (content_id,))]

    def rekey(self, provisional: str, content_id: str) -> None:
        """Replace a provisional content ID by the real one in every catalog table that names
        content, merging with rows the real ID already has, and record the alias. Results
        computed for the provisional ID (resolution, conditions, generated-table rows) are left:
        no path binds them any more, so the next resolve removes them and resolves the real ID
        (now with headers). Raw headers read under the provisional ID follow later
        (RawHeaderStore.adopt)."""
        db = self.db
        db.execute("INSERT INTO content_alias(alias, content_id, hashed_at) VALUES (?,?,?) "
                   "ON CONFLICT(alias) DO UPDATE SET content_id=excluded.content_id, "
                   "hashed_at=excluded.hashed_at", (provisional, content_id, _now()))
        db.execute("INSERT INTO file_content(content_id, size, extracted_at, profile) "
                   "SELECT ?, size, extracted_at, profile FROM file_content WHERE content_id=? "
                   "ON CONFLICT(content_id) DO UPDATE SET "
                   "extracted_at=COALESCE(extracted_at, excluded.extracted_at)",
                   (content_id, provisional))
        db.execute("UPDATE file_path SET content_id=? WHERE content_id=?", (content_id, provisional))
        db.execute("INSERT OR IGNORE INTO location(content_id, source_id, uri) "
                   "SELECT ?, source_id, uri FROM location WHERE content_id=?",
                   (content_id, provisional))
        db.execute("DELETE FROM location WHERE content_id=?", (provisional,))
        db.execute("UPDATE OR IGNORE superseded SET content_id=? WHERE content_id=?",
                   (content_id, provisional))
        db.execute("DELETE FROM superseded WHERE content_id=?", (provisional,))
        db.execute("UPDATE sidecar_link SET content_id=? WHERE content_id=?",
                   (content_id, provisional))
        db.execute("UPDATE OR IGNORE sidecar_link SET target=? WHERE scope='file' AND target=?",
                   (content_id, provisional))
        db.execute("UPDATE run_sidecar SET content_id=? WHERE content_id=?",
                   (content_id, provisional))
        db.execute("DELETE FROM file_content WHERE content_id=?", (provisional,))

    def _supersede(self, source_id: str, rel_path: str, old_content_id: str) -> None:
        self.db.execute(
            "INSERT INTO superseded(source_id, rel_path, content_id, superseded_at) VALUES (?,?,?,?) "
            "ON CONFLICT(source_id, rel_path, content_id) DO UPDATE SET superseded_at=excluded.superseded_at",
            (source_id, rel_path, old_content_id, _now()))

    def prune(self, source_id: str, seen: Iterable[str]) -> int:
        """After a full enumeration: drop path rows the source no longer has, then location rows
        whose content no path of the source holds any more, and point each remaining location at
        a path that still exists. Content rows are kept (raw headers are keyed by them).
        Returns the number of path rows removed."""
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS _seen(rel_path TEXT PRIMARY KEY)")
        self.db.execute("DELETE FROM _seen")
        self.db.executemany("INSERT OR IGNORE INTO _seen VALUES (?)", ((r,) for r in seen))
        removed = self.db.execute(
            "DELETE FROM file_path WHERE source_id=? AND rel_path NOT IN (SELECT rel_path FROM _seen)",
            (source_id,)).rowcount
        self.db.execute("DELETE FROM _seen")
        self.db.execute(
            "DELETE FROM location WHERE source_id=? AND content_id NOT IN "
            "(SELECT content_id FROM file_path WHERE source_id=? AND content_id IS NOT NULL)",
            (source_id, source_id))
        self.db.execute(
            "UPDATE location SET uri=(SELECT MIN(rel_path) FROM file_path p WHERE "
            "p.source_id=location.source_id AND p.content_id=location.content_id) "
            "WHERE source_id=? AND uri NOT IN (SELECT rel_path FROM file_path p WHERE "
            "p.source_id=location.source_id AND p.content_id=location.content_id)",
            (source_id,))
        return removed

    def mark_extracted(self, content_id: str) -> None:
        self.db.execute("UPDATE file_content SET extracted_at=? WHERE content_id=?",
                        (_now(), content_id))

    def paths(self, source_id: str, only_profiled: bool = False) -> list[PathRow]:
        q = ("SELECT rel_path, content_id, size, mtime, profile, fields_json, present "
             "FROM file_path WHERE source_id=?")
        if only_profiled:
            q += " AND profile IS NOT NULL"
        rows = self.db.execute(q + " ORDER BY rel_path", (source_id,))
        return [PathRow(rel, cid, size, mtime, prof, json.loads(fj) if fj else None, here != 0)
                for rel, cid, size, mtime, prof, fj, here in rows]

    def files(self, profile: str | None = None, source_id: str | None = None,
              only: set[str] | None = None,
              key: Callable[[FileRecord], Hashable] | None = None) -> list[FileRecord]:
        """One record per distinct key, by default (profile, content); discovery passes a key
        that adds the profile variant, so the same bytes under two test types count in both.
        profile=UNPROFILED: unmatched files only. only: keep content_ids in this set (e.g.
        successfully extracted)."""
        q = ("SELECT source_id, rel_path, content_id, profile, fields_json FROM file_path "
             "WHERE content_id IS NOT NULL")
        args: list[Any] = []
        if profile == UNPROFILED:
            q += " AND profile IS NULL"
        elif profile:
            q += " AND profile=?"
            args.append(profile)
        if source_id:
            q += " AND source_id=?"
            args.append(source_id)
        seen, out = set(), []
        for sid, rel, cid, prof, fj in self.db.execute(q + " ORDER BY source_id, rel_path", args):
            if only is not None and cid not in only:
                continue
            fields = {k: v for k, v in json.loads(fj).items() if not k.startswith("_")} if fj else {}
            rec = FileRecord(cid, rel, sid, prof or UNPROFILED, fields)
            k = key(rec) if key else (rec.profile, cid)
            if k in seen:
                continue
            seen.add(k)
            out.append(rec)
        return out

    # -- checks -----------------------------------------------------------------------------

    # -- concepts ---------------------------------------------------------------------------

    def resolutions(self) -> dict[tuple[str, str], tuple[str, tuple[str, str, str]]]:
        """(content_id, profile) -> (mapping_hash, (rel_path, run_key, exposure_key)) of what is
        already resolved."""
        return {(cid, prof): (h, (rel, run, exp)) for cid, prof, h, rel, run, exp in self.db.execute(
            "SELECT content_id, profile, mapping_hash, rel_path, run_key, exposure_key "
            "FROM resolution")}

    def presence(self) -> dict[str, int]:
        """content_id -> 1 if some source's path had the content at its last scan, else 0
        (contents no scan recorded presence for are left out)."""
        return dict(self.db.execute("SELECT content_id, MAX(present) FROM file_path "
                                    "WHERE content_id IS NOT NULL AND present IS NOT NULL "
                                    "GROUP BY content_id"))

    def resolved_presence(self) -> dict[tuple[str, str], int | None]:
        """(content_id, profile) -> the presence the generated tables last saw."""
        return {(c, p): v for c, p, v in self.db.execute(
            "SELECT content_id, profile, present FROM resolution")}

    def set_presence(self, rows: Iterable[tuple[int | None, str, str]]) -> None:
        """rows: (present, content_id, profile)."""
        self.db.executemany("UPDATE resolution SET present=? WHERE content_id=? AND profile=?", rows)

    def profiled_contents(self) -> set[tuple[str, str]]:
        """(content_id, profile) that some path in some source binds together now."""
        return set(self.db.execute("SELECT DISTINCT content_id, profile FROM file_path "
                                   "WHERE content_id IS NOT NULL AND profile IS NOT NULL"))

    def delete_resolutions(self, keys: Iterable[tuple[str, str]]) -> None:
        """Forget resolved contents under profiles: their concept values and resolution rows."""
        keys = list(keys)
        self.db.executemany("DELETE FROM condition WHERE content_id=? AND profile=?", keys)
        self.db.executemany("DELETE FROM resolution WHERE content_id=? AND profile=?", keys)

    def store_run_conditions(self, rows: Mapping[tuple[str, str, str], list]) -> None:
        """Replace run-level values: {(profile, run_key, variant or ''): [(concept, qualifier,
        hdu_index, value)]}, the same for every file of that run and variant."""
        for (p, rk, var), vals in rows.items():
            self.db.execute("DELETE FROM run_condition WHERE profile=? AND run_key=? AND variant=?",
                            (p, rk, var))
            self.db.executemany(
                "INSERT OR IGNORE INTO run_condition(profile, run_key, variant, concept, qualifier, "
                "value_num, value_text) VALUES (?,?,?,?,?,?,?)",
                [(p, rk, var, c, qual, float(v) if isinstance(v, (int, float)) else None,
                  None if v is None or isinstance(v, (int, float)) else str(v))
                 for c, qual, _, v in vals])

    def copy_run_conditions(self, moves: Iterable[tuple[str, str, str, str]]) -> None:
        """Copy run-level values to the run their files moved to: (profile, old run_key, new
        run_key, variant). The old rows go when no file is left in the old run."""
        for p, old, new, var in moves:
            self.db.execute(
                "INSERT OR REPLACE INTO run_condition(profile, run_key, variant, concept, "
                "qualifier, value_num, value_text) SELECT profile, ?, variant, concept, qualifier, "
                "value_num, value_text FROM run_condition WHERE profile=? AND run_key=? "
                "AND variant=?", (new, p, old, var))

    def prune_run_conditions(self) -> int:
        """Drop run-level values of runs (and run variants) no resolved file belongs to."""
        return self.db.execute(
            "DELETE FROM run_condition WHERE NOT EXISTS (SELECT 1 FROM resolution r "
            "WHERE r.profile=run_condition.profile AND r.run_key=run_condition.run_key "
            "AND COALESCE(r.variant, '')=run_condition.variant)").rowcount

    def generated_profiles(self) -> set[str]:
        """Profiles that have generated tables or recorded concept columns."""
        return {p for (p,) in self.db.execute(
            "SELECT profile FROM generated_table UNION SELECT profile FROM profile_concept")}

    def set_group_keys(self, content_id: str, profile: str, keys: tuple[str, str, str]) -> None:
        """Update a resolved content's (rel_path, run_key, exposure_key) without re-resolving."""
        self.db.execute("UPDATE resolution SET rel_path=?, run_key=?, exposure_key=? "
                        "WHERE content_id=? AND profile=?", (*keys, content_id, profile))

    def store_conditions(self, content_id: str, profile: str, variant: str | None,
                         mapping_hash: str, plugins: dict[str, str],
                         values: list[tuple[str, str, int, Any]],
                         keys: tuple[str | None, str | None, str | None] = (None, None, None),
                         headers: bool = True, n_values: int | None = None) -> None:
        """Replace a content's concept values under a profile. values: (concept, qualifier,
        hdu_index, value); bools and numbers go to value_num, everything else to value_text.
        headers: False when the content was not extracted (path fields and sidecars only)."""
        self.db.execute("DELETE FROM condition WHERE content_id=? AND profile=?",
                        (content_id, profile))
        self.db.executemany(
            "INSERT OR IGNORE INTO condition(content_id, profile, concept, qualifier, hdu_index, "
            "value_num, value_text) VALUES (?,?,?,?,?,?,?)",
            [(content_id, profile, c, q, i,
              float(v) if isinstance(v, (int, float)) else None,
              None if v is None or isinstance(v, (int, float)) else str(v))
             for c, q, i, v in values])   # v None: a rule decided "no value" (both NULL)
        self.db.execute(
            "INSERT INTO resolution(content_id, profile, variant, mapping_hash, plugins_json, "
            "resolved_at, n_values, rel_path, run_key, exposure_key, headers) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(content_id, profile) DO "
            "UPDATE SET variant=excluded.variant, mapping_hash=excluded.mapping_hash, "
            "plugins_json=excluded.plugins_json, resolved_at=excluded.resolved_at, "
            "n_values=excluded.n_values, rel_path=excluded.rel_path, run_key=excluded.run_key, "
            "exposure_key=excluded.exposure_key, headers=excluded.headers",
            (content_id, profile, variant, mapping_hash,
             json.dumps(plugins, sort_keys=True) if plugins else None, _now(),
             len(values) if n_values is None else n_values, *keys,
             1 if headers else 0))

    def set_sidecar_links(self, source_id: str,
                          links: Iterable[tuple[str, str, str, str, str, str, str, str]]
                          ) -> int:
        """Replace a source's sidecar links with (profile, name, scope, target, rel_path,
        content_id, form, tag) rows; links the source no longer has are deleted. Returns how
        many were deleted."""
        links = list(links)
        before = set(self.db.execute("SELECT profile, name, target FROM sidecar_link "
                                     "WHERE source_id=?", (source_id,)))
        self.db.execute("DELETE FROM sidecar_link WHERE source_id=?", (source_id,))
        self.db.executemany(
            "INSERT OR REPLACE INTO sidecar_link(source_id, profile, name, scope, target, "
            "rel_path, content_id, parser, tag) VALUES (?,?,?,?,?,?,?,?,?)",
            [(source_id, *link) for link in links])
        return len(before - {(p, n, t) for p, n, _, t, *_ in links})

    def sidecar_forms(self) -> set[tuple[str, str]]:
        """(content_id, form) of every parsed sidecar a link refers to."""
        return set(self.db.execute("SELECT DISTINCT content_id, parser FROM sidecar_link"))

    def run_links(self, profile: str) -> dict[tuple[str, str], tuple[str, str]]:
        """(run_key, sidecar name) -> (content_id, form) of a profile's run-scope sidecars."""
        return {(t, n): (c, f) for t, n, c, f in self.db.execute(
            "SELECT target, name, content_id, parser FROM sidecar_link WHERE profile=? "
            "AND scope='run' ORDER BY source_id DESC", (profile,))}

    def rel_paths(self) -> set[str]:
        """Every scanned rel_path, at any source (rel paths are repo-relative, so the same run
        has the same paths everywhere)."""
        return {r for (r,) in self.db.execute("SELECT DISTINCT rel_path FROM file_path")}

    def set_run_overrides(self, profile: str, rows: list[tuple[str, str, Any, str]],
                          runs: set[str] | None = None) -> None:
        """Record the overrides applied to a profile's runs: (run_key, concept, value, why).
        runs=None replaces the profile's rows; else only those runs' rows are replaced."""
        if runs is None:
            self.db.execute("DELETE FROM run_override WHERE profile=?", (profile,))
        else:
            self.db.executemany("DELETE FROM run_override WHERE profile=? AND run_key=?",
                                [(profile, r) for r in runs])
        self.db.executemany(
            "INSERT OR REPLACE INTO run_override(profile, run_key, concept, value_json, why) "
            "VALUES (?,?,?,?,?)",
            [(profile, rk, c, None if v is None else json.dumps(v, default=str), why)
             for rk, c, v, why in rows])

    def run_sidecars(self, profile: str) -> dict[tuple[str, str, str], tuple[str, str]]:
        """(run_key, name, path) -> (content_id, form) of the stored run-page excerpts."""
        return {(r, n, p): (c, f) for r, n, p, c, f in self.db.execute(
            "SELECT run_key, name, path, content_id, form FROM run_sidecar WHERE profile=?",
            (profile,))}

    def set_run_sidecar(self, profile: str, run_key: str, name: str, path: str,
                        content_id: str | None, form: str | None, value_json: str | None) -> None:
        """Store a run-page excerpt; content_id None deletes it."""
        if content_id is None:
            self.db.execute("DELETE FROM run_sidecar WHERE profile=? AND run_key=? AND name=? "
                            "AND path=?", (profile, run_key, name, path))
            return
        self.db.execute("INSERT OR REPLACE INTO run_sidecar(profile, run_key, name, path, "
                        "content_id, form, value_json) VALUES (?,?,?,?,?,?,?)",
                        (profile, run_key, name, path, content_id, form, value_json))

    def sidecar_links(self) -> dict[tuple[str, str], dict[str, tuple[str, str, str]]]:
        """(profile, target) -> {sidecar name: (content_id, parser, tag)}. A target that two
        sources hold (lab and NAS) takes the first source's, by source id."""
        out: dict[tuple[str, str], dict[str, tuple[str, str, str]]] = defaultdict(dict)
        for prof, name, target, cid, parser, tag in self.db.execute(
                "SELECT profile, name, target, content_id, parser, tag FROM sidecar_link "
                "ORDER BY source_id DESC"):
            out[(prof, target)][name] = (cid, parser, tag)
        return out

    def store_profile_concepts(self, profile: str, concepts: list[Any]) -> None:
        """Replace the concepts a profile maps (Concept objects, in column order)."""
        self.db.execute("DELETE FROM profile_concept WHERE profile=?", (profile,))
        self.db.executemany(
            "INSERT INTO profile_concept(profile, concept, type, qualified, position) "
            "VALUES (?,?,?,?,?)",
            [(profile, c.name, c.type, int(c.qualified), i) for i, c in enumerate(concepts)])

    def add_qualifiers(self, rows: Iterable[tuple[str, str, str]]) -> None:
        """Record (profile, concept, qualifier) seen; never removed (a pivot keeps its column)."""
        self.db.executemany("INSERT OR IGNORE INTO concept_qualifier(profile, concept, qualifier) "
                            "VALUES (?,?,?)", rows)

    def store_vocabulary(self, concepts: Iterable[Any]) -> None:
        self.db.execute("DELETE FROM concept")
        self.db.executemany(
            "INSERT INTO concept(name, type, unit, core, qualified, origin, description, obs_info) "
            "VALUES (?,?,?,?,?,?,?,?)",
            [(c.name, c.type, c.unit, int(c.core), int(c.qualified), c.origin, c.description,
              c.obs_info) for c in concepts])

    def store_concept_values(self, rows: Iterable[tuple[str, str, str, str | None]]) -> None:
        """Known values of text concepts: (concept, value, origin, description)."""
        self.db.execute("DELETE FROM concept_value")
        self.db.executemany("INSERT INTO concept_value(concept, value, origin, description) "
                            "VALUES (?,?,?,?)", rows)

    def build_concept_view(self) -> list[str]:
        """(Re)create `file_concepts`: one row per (content, profile) with a column per core
        concept (unqualified, file-level values), plus the file's paths. Returns the columns."""
        cols = [(n, t) for n, t in self.db.execute(
            "SELECT name, type FROM concept WHERE core=1 AND qualified=0 ORDER BY rowid")]
        sel = ",\n  ".join(
            f"MAX(CASE WHEN c.concept='{n}' "
            f"THEN c.{'value_text' if t in ('str', 'datetime') else 'value_num'} END) AS \"{n}\""
            for n, t in cols)
        self.db.execute("DROP VIEW IF EXISTS file_concepts")
        self.db.execute(
            "CREATE VIEW file_concepts AS SELECT r.content_id, r.profile, r.variant"
            + (",\n  " + sel if sel else "") +
            "\nFROM resolution r LEFT JOIN condition_all c ON c.content_id=r.content_id "
            "AND c.profile=r.profile AND c.qualifier='' AND c.hdu_index=-1 "
            "GROUP BY r.content_id, r.profile")
        return [n for n, _ in cols]

    def completeness(self, source_id: str, profiles: ProfileSet) -> list[str]:
        """For each profile declaring `grouping.complete_by: <filename field>` (e.g. one value per
        detector), report, within each run (directory), values whose file counts differ from the
        run's most common count. Per run, so a gap in one run cannot be hidden by another. The
        field comes from each file's effective config, so a profile variant can set its own."""
        out = []
        for name, prof in profiles.items():
            by_run: dict[tuple[str, str], Counter] = defaultdict(Counter)
            fld_of: dict[str | None, str | None] = {}  # variant -> complete_by
            for rel, fj in self.db.execute(
                    "SELECT rel_path, fields_json FROM file_path "
                    "WHERE source_id=? AND profile=? AND fields_json IS NOT NULL",
                    (source_id, name)):
                fields = json.loads(fj)
                v = prof.variant(fields)
                if v not in fld_of:
                    fld_of[v] = (prof.effective(fields).get("grouping") or {}).get("complete_by")
                fld = fld_of[v]
                if fld:
                    by_run[(posixpath.dirname(rel) or ".", fld)][fields.get(fld)] += 1
            for run, fld in sorted(by_run):
                counts = by_run[(run, fld)]
                tally = Counter(counts.values())
                mode = max(tally, key=lambda c: (tally[c], c))  # ties: the larger count
                out += [f"{name}: {run}: {fld} {v}: {c} files (expected {mode})"
                        for v, c in sorted(counts.items(), key=lambda kv: str(kv[0])) if c != mode]
        return out

    # -- discovery --------------------------------------------------------------------------

    def store_registry(self, reg: Registry) -> None:
        self.db.execute("DELETE FROM attribute WHERE profile=?", (reg.name,))
        for scope, sr in reg.scopes.items():
            for kw, e in sr["keywords"].items():
                self.db.execute(
                    "INSERT INTO attribute(profile, scope, keyword, type, unit_guess, presence, "
                    "cardinality, vmin, vmax, varies, info_json, discovered_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (reg.name, scope, kw, e["type"], e.get("unit_guess"), e["presence"],
                     e["cardinality"] if isinstance(e["cardinality"], int) else None,
                     _s(e.get("min")), _s(e.get("max")), e["varies"],
                     json.dumps(e, default=str), reg.generated))
        self.db.commit()


def _s(v):
    return None if v is None else str(v)


class RawHeaderStore(_Store):
    SCHEMA = "raw_schema.sql"
    WAL = True

    def extracted(self, extractors: Iterable[str] | None = None) -> set[str]:
        """content_ids extracted without error (by one of these extractor versions, if given)."""
        q = "SELECT content_id, extractor FROM extraction WHERE error IS NULL"
        keep = set(extractors) if extractors is not None else None
        return {cid for cid, ex in self.db.execute(q) if keep is None or ex in keep}

    def adopt(self, catalog: Catalog) -> int:
        """Move headers and tables read under a provisional ID to the ID that replaced it in the
        catalog. The two are separate files, so this runs after the catalog is saved and can be
        repeated: extract, resolve and discover call it first. Returns how many moved."""
        n = 0
        for done, rows in (("extraction", "hdu"), ("table_extraction", "table_data")):
            for (old,) in self.db.execute(f"SELECT content_id FROM {done} WHERE content_id "
                                          "LIKE ? || '%'", (PROVISIONAL,)).fetchall():
                new = catalog.canonical(old)
                if new == old:
                    continue
                have = self.db.execute(f"SELECT 1 FROM {done} WHERE content_id=? AND error IS NULL",
                                       (new,)).fetchone()
                for t in (done, rows):
                    self.db.execute(f"DELETE FROM {t} WHERE content_id=?", (old if have else new,))
                    self.db.execute(f"UPDATE {t} SET content_id=? WHERE content_id=?", (new, old))
                n += 1
        if n:
            self.commit()
        return n

    def extractors(self, content_ids: Iterable[str]) -> set[str]:
        """Reader versions these files were extracted with (without error)."""
        ids = list(content_ids)
        out: set[str] = set()
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            out |= {r[0] for r in self.db.execute(
                f"SELECT DISTINCT extractor FROM extraction WHERE error IS NULL AND content_id IN "
                f"({','.join('?' * len(chunk))})", chunk)}
        return out

    def store(self, content_id: str, hdus: list[Hdu] | None, extractor: str,
              error: str | None = None) -> None:
        self.db.execute("DELETE FROM hdu WHERE content_id=?", (content_id,))
        for h in hdus or []:
            self.db.execute(
                "INSERT INTO hdu(content_id, hdu_index, kind, extname, extver, n_cards, cards_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (content_id, h.index, h.kind, h.extname, h.extver, len(h.cards),
                 json.dumps(h.cards, separators=(",", ":"))),
            )
        self.db.execute(
            "INSERT INTO extraction(content_id, extracted_at, extractor, n_hdus, error) VALUES (?,?,?,?,?) "
            "ON CONFLICT(content_id) DO UPDATE SET extracted_at=excluded.extracted_at, "
            "extractor=excluded.extractor, n_hdus=excluded.n_hdus, error=excluded.error",
            (content_id, _now(), extractor, len(hdus or []), error),
        )

    def hdus(self, content_ids: list[str]) -> Iterator[tuple[str, Hdu]]:
        """(content_id, Hdu) for the given contents, in content_id then HDU order."""
        for i in range(0, len(content_ids), 500):
            batch = content_ids[i:i + 500]
            q = ("SELECT content_id, hdu_index, kind, extname, extver, cards_json FROM hdu "
                 f"WHERE content_id IN ({','.join('?' * len(batch))}) ORDER BY content_id, hdu_index")
            for cid, idx, kind, extname, extver, cj in self.db.execute(q, batch):
                yield cid, Hdu(idx, kind, extname, extver, [Card(*c) for c in json.loads(cj)])

    # -- small tables -----------------------------------------------------------------------

    def tables_done(self) -> dict[str, tuple[str, str]]:
        """content_id -> (spec_hash, extractor) of table reads that succeeded."""
        return {cid: (h, ex) for cid, h, ex in self.db.execute(
            "SELECT content_id, spec_hash, extractor FROM table_extraction WHERE error IS NULL")}

    def store_tables(self, content_id: str, tables: list[TableData] | None, spec_hash: str,
                     extractor: str, error: str | None = None) -> None:
        if error is None:  # keep earlier good rows if this read failed
            self.db.execute("DELETE FROM table_data WHERE content_id=?", (content_id,))
            for t in tables or []:
                dj = json.dumps({"key": t.key, "label": t.label, "columns": t.columns,
                                 "rows": t.rows}, separators=(",", ":"))
                h = hashlib.sha256(dj.encode()).hexdigest()
                self.db.execute("INSERT OR IGNORE INTO table_blob(blob_hash, data_json) VALUES (?,?)",
                                (h, dj))
                self.db.execute(
                    "INSERT INTO table_data(content_id, hdu_index, extname, n_rows, blob_hash) "
                    "VALUES (?,?,?,?,?)", (content_id, t.hdu_index, t.extname, len(t.rows), h))
        self.db.execute(
            "INSERT INTO table_extraction(content_id, spec_hash, extractor, extracted_at, n_tables, "
            "error) VALUES (?,?,?,?,?,?) ON CONFLICT(content_id) DO UPDATE SET "
            "spec_hash=excluded.spec_hash, extractor=excluded.extractor, "
            "extracted_at=excluded.extracted_at, n_tables=excluded.n_tables, error=excluded.error",
            (content_id, spec_hash, extractor, _now(), len(tables or []), error))

    def tables(self, content_ids: list[str]) -> Iterator[tuple[str, TableData]]:
        """(content_id, TableData) for the given contents, in content_id then HDU order."""
        for i in range(0, len(content_ids), 500):
            batch = content_ids[i:i + 500]
            q = ("SELECT d.content_id, d.hdu_index, d.extname, b.data_json FROM table_data d "
                 "JOIN table_blob b USING (blob_hash) "
                 f"WHERE d.content_id IN ({','.join('?' * len(batch))}) "
                 "ORDER BY d.content_id, d.hdu_index")
            parsed: dict[str, dict] = {}
            for cid, idx, extname, dj in self.db.execute(q, batch):
                d = parsed.get(dj)
                if d is None:
                    d = parsed[dj] = json.loads(dj)
                yield cid, TableData(idx, extname, d["key"], d["label"], d["columns"], d["rows"])

    # -- sidecars ---------------------------------------------------------------------------

    def sidecar_tag(self, content_id: str, parser: str) -> str | None:
        """Parser tag of a successful parse of this content, if any."""
        r = self.db.execute("SELECT tag FROM sidecar WHERE content_id=? AND parser=? "
                            "AND error IS NULL", (content_id, parser)).fetchone()
        return r[0] if r else None

    def store_sidecar(self, content_id: str, parser: str, tag: str, data_json: str | None,
                      error: str | None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO sidecar(content_id, parser, tag, parsed_at, data_json, error) "
            "VALUES (?,?,?,?,?,?)", (content_id, parser, tag, _now(), data_json, error))

    def sidecar_data(self, content_id: str, parser: str) -> Any:
        """Parsed sidecar data (None if not parsed)."""
        r = self.db.execute("SELECT data_json FROM sidecar WHERE content_id=? AND parser=? "
                            "AND error IS NULL", (content_id, parser)).fetchone()
        return json.loads(r[0]) if r and r[0] is not None else None

    def prune_sidecars(self, keep: set[tuple[str, str]]) -> int:
        """Delete stored sidecar forms not in `keep` (no catalog link refers to them, e.g. after
        a drop list changed). Failed parses stay, to be reported and retried. Returns how many
        were deleted. The file shrinks on VACUUM."""
        gone = [k for k in self.db.execute(
                    "SELECT content_id, parser FROM sidecar WHERE error IS NULL")
                if tuple(k) not in keep]
        self.db.executemany("DELETE FROM sidecar WHERE content_id=? AND parser=?", gone)
        return len(gone)

    def sidecar_errors(self, limit: int = 5) -> list[tuple[str, str]]:
        return self.db.execute(
            "SELECT content_id, error FROM sidecar WHERE error IS NOT NULL LIMIT ?",
            (limit,)).fetchall()

    def table_errors(self, limit: int = 5) -> list[tuple[str, str]]:
        return self.db.execute(
            "SELECT content_id, error FROM table_extraction WHERE error IS NOT NULL LIMIT ?",
            (limit,)).fetchall()

    def errors(self, limit: int = 5) -> list[tuple[str, str]]:
        return self.db.execute(
            "SELECT content_id, error FROM extraction WHERE error IS NOT NULL LIMIT ?",
            (limit,)).fetchall()
