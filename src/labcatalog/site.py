"""One Datasette site from several packages: one database per catalog, no search across them.

`SiteBuilder` reads a site config (YAML) and merges packages (package.py) into a Datasette
configuration directory, which `datasette DIR` serves:

    title: Lab detector test data          # optional; also `description`
    catalogs:
      mycam:                               # database name = the package's name; the URL is /mycam
        package: /srv/packages/mycam       # paths may be relative to the config file
        tiled_url: https://...             # pixel links (optional): the Tiled server, or if it has
                                           # several catalogs https://SERVER/api/v1/metadata/mycam
        data_url: https://...              # download links: one URL, or {profile: URL}
        data_note: "Catalog only: ..."     # shown on the catalog's pages (optional)
        notes: /srv/notes/mycam            # notes directory, read into the site's copy (optional)

Links belong to the server, not to whoever made a package: the site config's links replace those a
package was built with, and none given means none shown. Packages are only read. The site is built
beside the output directory and swapped in at the end; files somebody added to an earlier site
(settings.json, static/, ...) are kept.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .notes import NoteError, NoteIngest
from .package import inspect_db, installed_version, sha256_file

MANIFEST = "site.json"


class SiteError(ValueError):
    pass


@dataclass
class CatalogEntry:
    """One catalog of the site config."""
    name: str
    package: Path
    tiled_url: str | None = None
    data_urls: dict[str, str] = field(default_factory=dict)     # profile or "*" -> base URL
    data_note: str | None = None
    notes: Path | None = None

    KEYS = ("package", "tiled_url", "data_url", "data_note", "notes")

    @classmethod
    def parse(cls, name: str, raw: Any, base: Path) -> CatalogEntry:
        if not isinstance(raw, dict) or not raw.get("package"):
            raise SiteError(f"catalog {name}: give `package: DIR`")
        unknown = sorted(set(raw) - set(cls.KEYS))
        if unknown:
            raise SiteError(f"catalog {name}: unknown key(s) {', '.join(map(str, unknown))} "
                            f"(known: {', '.join(cls.KEYS)})")
        urls = raw.get("data_url") or {}
        if not isinstance(urls, dict):
            urls = {"*": urls}
        for key, url in [("tiled_url", raw.get("tiled_url")), *(("data_url", u) for u in urls.values())]:
            if url is not None and "://" not in str(url):
                raise SiteError(f"catalog {name}: {key} {url!r} is not a URL (https://...)")
        tiled = raw.get("tiled_url")
        return cls(name, _path(base, raw["package"]),
                   str(tiled).rstrip("/") if tiled else None,
                   {str(p): str(u).rstrip("/") for p, u in urls.items()},
                   str(raw["data_note"]) if raw.get("data_note") else None,
                   _path(base, raw["notes"]) if raw.get("notes") else None)


@dataclass
class SiteConfig:
    catalogs: list[CatalogEntry]
    title: str = "labcatalog"
    description: str | None = None

    @classmethod
    def load(cls, path: Path | str) -> SiteConfig:
        path = Path(path)
        try:
            raw = yaml.safe_load(path.read_text())
        except OSError as e:
            raise SiteError(f"{path}: {e.strerror or e}") from None
        except yaml.YAMLError as e:
            raise SiteError(f"{path}: {e}") from None
        if not isinstance(raw, dict) or not isinstance(raw.get("catalogs"), dict) \
                or not raw["catalogs"]:
            raise SiteError(f"{path}: needs `catalogs:`, a mapping of database name to settings")
        unknown = sorted(set(raw) - {"title", "description", "catalogs"})
        if unknown:
            raise SiteError(f"{path}: unknown key(s) {', '.join(map(str, unknown))}")
        return cls([CatalogEntry.parse(str(n), c, path.parent) for n, c in raw["catalogs"].items()],
                   str(raw.get("title") or "labcatalog"), raw.get("description"))


@dataclass
class SiteResult:
    out_dir: Path
    manifest: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Package:
    """A package directory as read: manifest, metadata and Datasette's inspect records."""
    entry: CatalogEntry
    manifest: dict[str, Any]
    metadata: dict[str, Any]
    inspect: dict[str, Any]


class SiteBuilder:
    def __init__(self, config: SiteConfig):
        self.config = config
        self.warnings: list[str] = []

    def write(self, out_dir: Path | str) -> SiteResult:
        out = Path(out_dir)
        if out.exists() and (not out.is_dir() or (any(out.iterdir())
                                                  and not (out / MANIFEST).is_file())):
            raise SiteError(f"{out} exists and is not a site made by `labcatalog site`")
        self.warnings = []
        packages = [self._read(e) for e in self.config.catalogs]
        metadata = self._merge(packages)
        out.parent.mkdir(parents=True, exist_ok=True)
        new = out.with_name(f".{out.name}.new")
        if new.exists():
            shutil.rmtree(new)          # left by a build that was killed
        new.mkdir()
        try:
            manifest = self._fill(new, packages, metadata)
            if out.exists():
                self._keep_added(out, new)
        except BaseException:
            shutil.rmtree(new, ignore_errors=True)
            raise
        self._swap(new, out)
        return SiteResult(out, manifest, self.warnings)

    # -- reading ----------------------------------------------------------------------------

    def _read(self, e: CatalogEntry) -> _Package:
        if not e.package.is_dir():
            raise SiteError(f"catalog {e.name}: no package directory {e.package}")
        try:
            manifest = json.loads((e.package / "manifest.json").read_text())
            inspect = json.loads((e.package / "inspect-data.json").read_text())
            metadata = yaml.safe_load((e.package / "metadata.yml").read_text())
            name, files = manifest["name"], manifest["files"]
            block = metadata["databases"][name]["plugins"]["labcatalog"]
        except OSError as err:
            raise SiteError(f"catalog {e.name}: {e.package} is not a package "
                            f"({err.filename}: {err.strerror})") from None
        except (KeyError, TypeError, ValueError, yaml.YAMLError) as err:
            raise SiteError(f"catalog {e.name}: {e.package} is not a readable package "
                            f"({type(err).__name__}: {err})") from None
        if name != e.name:      # the name is also inside the dashboards' queries
            raise SiteError(f"catalog {e.name}: the package's database is called {name!r}; use that "
                            f"name in the site config, or package it with --name {e.name}")
        for f, info in files.items():
            path = e.package / f
            if Path(f).name != f or not path.is_file():
                raise SiteError(f"catalog {e.name}: {path} is missing")
            if sha256_file(path) != info["sha256"]:
                raise SiteError(f"catalog {e.name}: {path} does not match the package's manifest "
                                "(damaged, or changed after packaging)")
        made, here = manifest.get("labcatalog_version"), installed_version()
        if made != here:
            self.warnings.append(f"catalog {e.name}: packaged by labcatalog {made}, this is {here}; "
                                 "pages may lack something until it is packaged again")
        if manifest.get("presence", True) and not e.tiled_url and not e.data_urls:
            self.warnings.append(f"catalog {e.name}: no links to its data, but its tables say which "
                                 "files were present where it was packaged; package it with "
                                 "--no-presence")
        unknown = sorted(set(e.data_urls) - set(block.get("profiles") or {}) - {"*"})
        if unknown:
            raise SiteError(f"catalog {e.name}: data_url for unknown profile(s) {', '.join(unknown)}")
        return _Package(e, manifest, metadata, inspect)

    # -- merging ----------------------------------------------------------------------------

    def _merge(self, packages: list[_Package]) -> dict[str, Any]:
        names = ", ".join(p.entry.name for p in packages)
        out: dict[str, Any] = {
            "title": self.config.title,
            "description": self.config.description or f"Lab detector test data catalogs: {names}.",
            "databases": {}}
        units: dict[str, tuple[str, str]] = {}          # unit -> (definition, catalog)
        dashboards: dict[str, Any] = {}
        dash_of: dict[str, str] = {}
        file_of: dict[str, str] = {}
        tiled_of: dict[str, str] = {}
        for i, p in enumerate(packages):
            e = p.entry
            for f in p.manifest["files"]:
                if f in file_of:
                    raise SiteError(f"catalogs {file_of[f]} and {e.name} both have a file {f}")
                file_of[f] = e.name
            if e.tiled_url and tiled_of.setdefault(e.tiled_url, e.name) != e.name:
                raise SiteError(f"catalogs {tiled_of[e.tiled_url]} and {e.name} have the same "
                                "tiled_url; for several catalogs on one Tiled server give each its "
                                "own, https://SERVER/api/v1/metadata/CATALOG")
            db = dict(p.metadata["databases"][e.name])
            block = self._links(e, db["plugins"]["labcatalog"])
            block["order"] = i      # the home page's; Datasette itself lists files as found on disk
            db["plugins"] = {**db["plugins"], "labcatalog": block}
            if e.data_note:         # also without the display plugin: on the database's page
                db["description"] = e.data_note
            out["databases"][e.name] = db
            for d in p.metadata.get("custom_units") or []:
                unit = d.split("=")[0].strip()
                if units.setdefault(unit, (d, e.name))[0] != d:
                    raise SiteError(f"catalogs {units[unit][1]} and {e.name} define the unit {unit} "
                                    f"differently: {units[unit][0]!r}, {d!r}")
            for slug, dash in ((p.metadata.get("plugins") or {}).get("datasette-dashboards")
                               or {}).items():
                if slug in dashboards:
                    raise SiteError(f"catalogs {dash_of[slug]} and {e.name} both have a dashboard "
                                    f"{slug} (the same profile): not supported yet")
                dashboards[slug], dash_of[slug] = dash, e.name
        if units:
            out["custom_units"] = [units[u][0] for u in sorted(units)]
        if dashboards:
            out["plugins"] = {"datasette-dashboards": dashboards}
        return out

    @staticmethod
    def _links(e: CatalogEntry, block: dict[str, Any]) -> dict[str, Any]:
        """The display plugin's settings with this server's links in place of the package's."""
        block = {k: v for k, v in block.items() if k not in ("tiled_url", "data_urls", "data_note")}
        if e.tiled_url:
            block["tiled_url"] = e.tiled_url
        if e.data_urls:
            block["data_urls"] = dict(e.data_urls)
        if e.data_note:
            block["data_note"] = e.data_note
        return block

    # -- writing ----------------------------------------------------------------------------

    def _fill(self, new: Path, packages: list[_Package], metadata: dict[str, Any]) -> dict[str, Any]:
        inspect: dict[str, Any] = {}
        catalogs: dict[str, Any] = {}
        for p in packages:
            e, m = p.entry, p.manifest
            for f in m["files"]:
                shutil.copyfile(e.package / f, new / f)
            inspect.update(p.inspect)
            entry: dict[str, Any] = {
                "package": {k: m.get(k) for k in ("created_at", "labcatalog_version",
                                                  "last_resolved_at", "presence")},
                "profiles": {n: {t["kind"]: t["rows"] for t in v["tables"].values()
                                 if t["kind"] in ("runs", "exposures", "files")}
                             for n, v in m["profiles"].items()},
                "tiled_url": e.tiled_url, "data_urls": e.data_urls or None, "data_note": e.data_note}
            if e.notes:
                db = new / f"{e.name}.db"
                entry["notes"] = self._add_notes(e, db)
                inspect[e.name] = inspect_db(db)
            catalogs[e.name] = entry
        (new / "metadata.yml").write_text(
            "# Generated by `labcatalog site`; edit the site config, not this file.\n"
            + yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True, width=100))
        (new / "inspect-data.json").write_text(json.dumps(inspect, indent=2) + "\n")
        manifest = {"title": self.config.title,
                    "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "labcatalog_version": installed_version(),
                    "catalogs": catalogs, "warnings": self.warnings,
                    "files": sorted([*(p.name for p in new.iterdir()), MANIFEST])}
        (new / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        return manifest

    def _add_notes(self, e: CatalogEntry, db: Path) -> int:
        """Read the notes directory into the site's copy; returns the number of notes it has."""
        assert e.notes is not None
        c = sqlite3.connect(db)
        try:
            st = NoteIngest(c).ingest(e.notes)
            n = c.execute("SELECT count(*) FROM annotation").fetchone()[0]
        except (NoteError, sqlite3.Error) as err:
            raise SiteError(f"catalog {e.name}: notes: {err}") from None
        finally:
            c.close()
        if st.kept:
            self.warnings.append(f"catalog {e.name}: no notes in {e.notes}; kept the package's {n}")
        self.warnings += [f"catalog {e.name}: note {nid}: no {kind} {key} in this catalog"
                          for nid, kind, key in st.orphans]
        self.warnings += [f"catalog {e.name}: unreadable note {err}" for _, err in st.invalid]
        return n

    @staticmethod
    def _keep_added(old: Path, new: Path) -> None:
        """Copy over what somebody added to the earlier site (settings.json, templates/, ...)."""
        ours = set(json.loads((old / MANIFEST).read_text())["files"])
        for p in old.iterdir():
            # SQLite's own files beside a database are not worth keeping
            if p.name in ours or (new / p.name).exists() or p.name.endswith(("-wal", "-shm", "-journal")):
                continue
            if p.is_dir() and not p.is_symlink():
                shutil.copytree(p, new / p.name, symlinks=True)
            else:
                shutil.copy2(p, new / p.name, follow_symlinks=False)

    @staticmethod
    def _swap(new: Path, out: Path) -> None:
        old = out.with_name(f".{out.name}.old")
        if old.exists():
            shutil.rmtree(old)
        if out.exists():
            out.rename(old)
        try:
            new.rename(out)
        except OSError:
            if old.exists():
                old.rename(out)
            raise
        if old.exists():
            shutil.rmtree(old)


def _path(base: Path, p: Any) -> Path:
    return base / Path(str(p)).expanduser()
