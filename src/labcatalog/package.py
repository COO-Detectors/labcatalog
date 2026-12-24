"""Package a catalog for serving elsewhere: a self-contained, read-only directory that needs no
checkout, no profiles and no raw DB.

The directory is a Datasette configuration directory, so `datasette DIR` serves it:
  <name>.db            compacted copy of the catalog DB (VACUUM INTO; rollback journal, not WAL).
                       By default slim: without the long `condition` and `run_condition` tables
                       (and the `condition_all` view, indexes and
                       the `file_concepts` view on it), which the generated per-profile tables
                       already hold and which only resolve, check and cross-profile SQL read
                       (about 60% of an OPMD catalog). `full=True` keeps everything.
  <name>_raw.db        optional compacted copy of the raw-header DB
  metadata.yml         Datasette metadata, generated for <name>
  inspect-data.json    precomputed row counts and hashes: Datasette serves the files immutable
  manifest.json        what is in the package (labcatalog version, profiles, sources, counts,
                       file sizes and sha256)
  README.md            how to serve it
Optionally also <dir>.tar.gz of the whole directory.

`presence=False` leaves out which files had their content on the building machine
(`content_present`, `n_present` and the columns they come from): for a package served on its
own, where no file content is reachable, "not fetched" everywhere would only mislead.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from .browse import DatasetteMetadata
from .guide import CatalogGuide
from .notes import rebuild_search

if TYPE_CHECKING:
    from .app import LabCatalog


# Left out with presence=False: (table, column); generated tables by kind.
PRESENCE_COLUMNS = [("file_path", "present"), ("resolution", "present")]
PRESENCE_GENERATED = {"files": "content_present", "exposures": "n_present", "runs": "n_present"}

# Left out of a slim package, with the indexes on them.
SLIM_DROPS = ["file_concepts", "condition_all", "condition", "run_condition"]
_CREATE = re.compile(r"^(CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)\s+"
                     r"(?:IF\s+NOT\s+EXISTS\s+)?)", re.I)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for block in iter(lambda: fp.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _labcatalog_version() -> str:
    try:
        return version("labcatalog")
    except PackageNotFoundError:
        return "unknown"


@dataclass
class PackageResult:
    out_dir: Path
    files: dict[str, int] = field(default_factory=dict)   # file name -> size in bytes
    archive: Path | None = None
    manifest: dict[str, Any] = field(default_factory=dict)


class Packager:
    def __init__(self, lc: LabCatalog):
        self.lc = lc

    def write(self, out_dir: Path | str, name: str | None = None, *, include_raw: bool = False,
              title: str = "labcatalog", float_digits: int = 6, archive: bool = False,
              force: bool = False, full: bool = False,
              tiled_url: str | None = None, presence: bool = True,
              data_urls: Mapping[str, str] | None = None) -> PackageResult:
        out = Path(out_dir)
        self.tiled_url = tiled_url
        self.data_urls = dict(data_urls or {})
        name = name or Path(self.lc.catalog.path).stem
        if not name.replace("_", "").replace("-", "").isalnum():
            raise ValueError(f"package name {name!r}: use letters, digits, '_' or '-'")
        if out.exists() and any(out.iterdir()) and not force:
            raise ValueError(f"{out} exists and is not empty (use --force to overwrite)")
        out.mkdir(parents=True, exist_ok=True)
        res = PackageResult(out)

        cat = out / f"{name}.db"
        if full:
            self._snapshot(self.lc.catalog.db, cat)
            left_out: list[str] = []
        else:
            left_out = self._slim_snapshot(self.lc.catalog.db, cat, SLIM_DROPS)
        if not presence:
            self._drop_presence(cat)
        self._finish_catalog(cat, out / "metadata.yml", name, title, float_digits)
        meta = out / "metadata.yml"
        db_files = [cat]
        if include_raw:
            raw = out / f"{name}_raw.db"
            self._snapshot(self.lc.raw.db, raw)
            self._freeze(raw)
            db_files.append(raw)

        inspect = {p.stem: self._inspect(p) for p in db_files}
        (out / "inspect-data.json").write_text(json.dumps(inspect, indent=2) + "\n")
        res.manifest = self._manifest(name, cat, inspect)
        res.manifest["slim"] = {"left_out": left_out} if left_out else None
        res.manifest["tiled_url"] = tiled_url
        res.manifest["data_urls"] = self.data_urls or None
        res.manifest["presence"] = presence
        (out / "manifest.json").write_text(json.dumps(res.manifest, indent=2) + "\n")
        (out / "README.md").write_text(self._readme(name, include_raw, res.manifest))
        for p in [*db_files, meta, out / "inspect-data.json", out / "manifest.json",
                  out / "README.md"]:
            res.files[p.name] = p.stat().st_size
        if archive:
            res.archive = out.with_name(out.name + ".tar.gz")
            with tarfile.open(res.archive, "w:gz") as tar:
                tar.add(out, arcname=out.name)
        return res

    @staticmethod
    def _snapshot(db: sqlite3.Connection, dest: Path) -> None:
        """Compacted, consistent copy of a live DB (WAL or not)."""
        db.commit()
        if dest.exists():
            dest.unlink()
        db.execute("VACUUM INTO ?", (str(dest),))

    @staticmethod
    def _freeze(path: Path) -> None:
        """Rollback-journal mode, so the file can sit on read-only media and be opened
        immutable."""
        c = sqlite3.connect(path)
        try:
            c.execute("PRAGMA journal_mode=DELETE")
        finally:
            c.close()

    @staticmethod
    def _slim_snapshot(db: sqlite3.Connection, dest: Path, drops: list[str]) -> list[str]:
        """Copy every table, index and view except `drops` (and the indexes, views and triggers
        on them) into a new file, in one read transaction: a consistent snapshot that never
        needs room for the dropped parts. Indexes are built after the rows are in."""
        db.commit()
        if dest.exists():
            dest.unlink()
        objs = db.execute("SELECT type, name, tbl_name, sql FROM main.sqlite_master "
                          "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'").fetchall()
        left_out = [n for n in drops if any(o[1] == n for o in objs)]
        # full-text indexes (virtual tables and their shadow tables) are rebuilt in the copy
        virtual = [o[1] for o in objs if o[3].lstrip().upper().startswith("CREATE VIRTUAL")]
        skip = set(drops) | set(virtual)
        kept = [o for o in objs if o[1] not in skip and o[2] not in skip
                and not any(o[1].startswith(v + "_") for v in virtual)]
        db.execute("ATTACH DATABASE ? AS pkg", (str(dest),))
        try:
            db.execute("BEGIN")
            for typ, name, _, sql in kept:
                if typ == "table":
                    db.execute(_CREATE.sub(r"\1pkg.", sql, count=1))
                    db.execute(f'INSERT INTO pkg."{name}" SELECT * FROM main."{name}"')
            for typ, _, _, sql in kept:
                if typ in ("index", "view", "trigger"):
                    db.execute(_CREATE.sub(r"\1pkg.", sql, count=1))
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            db.execute("DETACH DATABASE pkg")
        return left_out

    @staticmethod
    def _drop_presence(path: Path) -> None:
        """Remove the content-presence columns from the copy (before its guide and metadata
        are written, so neither mentions them)."""
        c = sqlite3.connect(path)
        try:
            cols = list(PRESENCE_COLUMNS) + [
                (name, PRESENCE_GENERATED[kind]) for name, kind in c.execute(
                    "SELECT name, kind FROM generated_table") if kind in PRESENCE_GENERATED]
            for table, col in cols:
                have = {r[1] for r in c.execute(f"PRAGMA table_info({json.dumps(table)})")}
                if col in have:
                    c.execute(f"ALTER TABLE {json.dumps(table)} DROP COLUMN {col}")
            c.commit()
            c.execute("VACUUM")
        finally:
            c.close()

    def _finish_catalog(self, path: Path, meta: Path, name: str, title: str,
                        digits: int) -> None:
        """Write the copy's guide and Datasette metadata from what the copy holds (so neither
        describes a table that is not there), add planner statistics, freeze the journal."""
        c = sqlite3.connect(path)
        try:
            view = SimpleNamespace(db=c)          # the generators only need .db
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='annotation'").fetchone():
                rebuild_search(c)
            CatalogGuide(view).write()
            c.commit()
            DatasetteMetadata(view, self.lc.profiles, digits,
                              getattr(self, "tiled_url", None),
                              getattr(self, "data_urls", None)).write(meta, name, title)
            c.execute("ANALYZE")
            c.commit()
            c.execute("PRAGMA journal_mode=DELETE")
        finally:
            c.close()

    @staticmethod
    def _inspect(path: Path) -> dict[str, Any]:
        """Datasette's `inspect` record for one immutable file (row counts per table)."""
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            counts = {t: {"count": c.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]}
                      for t in tables}
        finally:
            c.close()
        return {"hash": _sha256(path), "size": path.stat().st_size, "file": path.name,
                "tables": counts}

    def _manifest(self, name: str, db_path: Path, inspect: dict[str, Any]) -> dict[str, Any]:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            profiles: dict[str, Any] = {}
            for prof, variant, n, nh in c.execute(
                    "SELECT profile, coalesce(variant, ''), count(*), sum(coalesce(headers, 1)) "
                    "FROM resolution GROUP BY profile, variant ORDER BY profile, variant"):
                p = profiles.setdefault(prof, self._profile_entry(prof))
                p["variants"].append({"variant": variant or None, "files": n,
                                      "files_with_headers": nh})
            for tname, prof, kind in c.execute(
                    "SELECT name, profile, kind FROM generated_table ORDER BY name"):
                rows = inspect.get(name, {}).get("tables", {}).get(tname, {}).get("count")
                profiles.setdefault(prof, self._profile_entry(prof))["tables"][tname] = {
                    "kind": kind, "rows": rows}
            plugins: dict[str, str] = {}
            for (pj,) in c.execute("SELECT DISTINCT plugins_json FROM resolution "
                                   "WHERE plugins_json IS NOT NULL"):
                plugins.update(json.loads(pj) or {})
            sources = {s: {"paths": n, "profiled": np_} for s, n, np_ in c.execute(
                "SELECT source_id, count(*), count(profile) FROM file_path GROUP BY source_id")}
            last = c.execute("SELECT max(resolved_at) FROM resolution").fetchone()[0]
        finally:
            c.close()
        return {
            "name": name,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "labcatalog_version": _labcatalog_version(),
            "last_resolved_at": last,
            "sources": sources,
            "profiles": profiles,
            "plugins": plugins,
            "files": {k: {"size": v["size"], "sha256": v["hash"]} for k, v in
                      ((v["file"], v) for v in inspect.values())},
        }

    def _profile_entry(self, name: str) -> dict[str, Any]:
        """Manifest entry for a profile: a fingerprint of its merged config when the profiles
        were loaded (so two packages built from different profile versions differ)."""
        entry: dict[str, Any] = {"config_sha256": None, "variants": [], "tables": {}}
        if name in self.lc.profiles:
            cfg = json.dumps(self.lc.profiles[name].config, sort_keys=True, default=str)
            entry["config_sha256"] = hashlib.sha256(cfg.encode()).hexdigest()[:16]
        return entry

    @staticmethod
    def _readme(name: str, include_raw: bool, manifest: dict[str, Any]) -> str:
        slim = manifest.get("slim")
        lines = [f"# {name}: labcatalog package", "",
                 f"Made {manifest['created_at']} by labcatalog {manifest['labcatalog_version']}"
                 f" (last resolve {manifest['last_resolved_at']}). Read-only: no checkout,"
                 " profiles or raw files are needed to serve it.", ""]
        for prof, p in manifest["profiles"].items():
            counts = ", ".join(f"{t['rows']} {t['kind']}" for t in p["tables"].values()
                               if t["kind"] in ("runs", "exposures", "files"))
            lines.append(f"- `{prof}`: {counts}")
        lines += ["", "## Serve", "",
                  "Install labcatalog with the `serve` extra (Datasette and the labcatalog display",
                  "plugin), then serve this directory:", "",
                  "```bash", "datasette .", "```", "",
                  "Datasette reads `metadata.yml` and `inspect-data.json` from the directory and",
                  "serves the databases immutable (precomputed row counts). Add `--host 0.0.0.0"
                  " --port 8001` to serve on the network. Without the labcatalog plugin the tables",
                  "still serve, without the home and run pages.", "",
                  "## Files", "",
                  f"- `{name}.db`: the catalog (start with table `catalog_guide`)"]
        if include_raw:
            lines.append(f"- `{name}_raw.db`: every raw header card, by content_id")
        lines += ["- `metadata.yml`: Datasette descriptions, units, facets",
                  "- `inspect-data.json`: row counts and hashes for immutable serving",
                  "- `manifest.json`: profiles, sources, counts, sizes and sha256 of the files", ""]
        if slim:
            lines += ["Slim package: left out " + ", ".join(f"`{n}`" for n in slim["left_out"])
                      + " (the long table of every concept value, and the view on it). The",
                      "per-profile tables hold the same values; `labcatalog package --full` keeps"
                      " them.", ""]
        if not manifest.get("presence", True):
            lines += ["Built with `--no-presence`: no column says which files had their content "
                      "on the machine", "that built it (this package serves metadata only).", ""]
        return "\n".join(lines)
