"""Datasette metadata for a catalog DB: titles, table and column descriptions, units, facets and
sort orders, generated from what the catalog records (concept vocabulary, generated per-profile
tables) and the profiles. Serve with

    datasette catalog.db -m metadata.yml

Instrument specifics stay in profiles: the defaults below are generic (facets on the core text
concepts a table has, newest first by the `timestamp` concept), and a profile may override facets
and sort per table kind:

    browse:
      facets: {files: [image_type, slot], exposures: [image_type], runs: [test_type]}
      sort_desc: {runs: timestamp_min}

It also writes the settings of labcatalog's own Datasette plugin (labcatalog.datasette_plugin:
number formatting, the home page, run pages), per database under `plugins: {labcatalog: ...}`.
A profile picks what its run pages show:

    browse:
      run_page:
        sidecars: [{sidecar: run_plan, path: settings}, {sidecar: run_log}]
        exposure_columns: [image_type, exposure_time]
        test_types:
          speckle: {exposure_columns: [motion_stage_position, exposure_time]}

Run keys are shown without the leading directories all of a profile's runs share (or the
profile's `browse.run_prefix`); the stored keys, links and exports stay whole.

Target: Datasette 0.65 metadata (`-m`). Units are rendered with pint; unit names pint does not
know (electron, adu) are declared as their own base units (`custom_units`); offset units (degC)
are left unrendered.
"""
from __future__ import annotations

import json
import re
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .charts import Dashboards
from .concepts.tables import table_name
from .concepts.units import _UNITS
from .config import ProfileSet
from .guide import CORE_TABLES, FIXED
from .store import Catalog, DbView

HIDDEN = ("profile_concept", "concept_qualifier", "generated_table", "content_alias")
SORT = {"files": "timestamp", "exposures": "timestamp_min", "runs": "timestamp_min"}
# Not faceted by default: test_run has one value per run (the runs table is the better view); an
# exposure or run usually spans several devices, so device there is mostly empty.
NO_DEFAULT_FACET = {"files": {"test_run"}, "exposures": {"test_run", "device"},
                    "runs": {"test_run", "device"}}
_UNIT_NAME = re.compile(r"[A-Za-z_]+")


def datasette_unit(unit: str | None, custom: set[str]) -> str | None:
    """The unit for Datasette's pint, or None to leave the column unrendered (offset units such
    as degC cannot be multiplied). Names labcatalog does not know as pint units are added to
    `custom` to be defined as base units."""
    if not unit:
        return None
    for name in _UNIT_NAME.findall(unit):
        known = _UNITS.get(name)
        if known is not None and known[2] != 0.0:
            return None
        if known is None:
            custom.add(name)
    return unit


class DatasetteMetadata:
    def __init__(self, catalog: Catalog | DbView, profiles: ProfileSet | None = None,
                 float_digits: int = 6, tiled_url: str | None = None,
                 data_urls: Mapping[str, str] | None = None):
        """tiled_url: base URL of a `labcatalog tiled` server for this catalog, or the
        catalog's own Tiled URL (.../api/v1/metadata/NAME) on a server with several; file and run
        pages then link to it (no links without it)."""
        self.db = catalog.db
        self.profiles = profiles or ProfileSet()
        self.float_digits = float_digits
        self.tiled_url = tiled_url.rstrip("/") if tiled_url else None
        # data_urls: profile (or "*" for all) -> base URL serving the files at their
        # repository-relative paths; file paths then link to downloads
        self.data_urls = {k: v.rstrip("/") for k, v in (data_urls or {}).items()}
        self.warnings: list[str] = []

    def build(self, db_name: str, title: str = "labcatalog") -> dict[str, Any]:
        concepts = {n: dict(zip(("type", "unit", "description", "origin"), r, strict=True)) for n, *r in
                    self.db.execute("SELECT name, type, unit, description, origin FROM concept")}
        custom: set[str] = set()
        tables: dict[str, Any] = {}
        existing = {n for (n,) in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
        for name, desc in CORE_TABLES.items():
            if name in existing:
                tables[name] = {"description": desc}
        if "catalog_guide" in tables:
            tables["catalog_guide"]["facets"] = ["table_name", "kind"]
        if "annotation" in tables:
            tables["annotation"].update(facets=["kind", "target_type", {"array": "tags"},
                                                "orphan", "author"], sort_desc="created")
        for name in HIDDEN:
            if name in existing:
                tables[name] = {"hidden": True}
        if "file_concepts" in existing:
            tables["file_concepts"]["columns"] = {
                c: concepts[c]["description"] for c in self._columns("file_concepts")
                if c in concepts and concepts[c]["description"]}
        gen = self.db.execute(
            "SELECT name, profile, kind, concept FROM generated_table ORDER BY profile, "
            "CASE kind WHEN 'runs' THEN 0 WHEN 'exposures' THEN 1 WHEN 'files' THEN 2 ELSE 3 END, "
            "name").fetchall()
        for name, profile, kind, concept in gen:
            if name in existing:
                tables[name] = self._table(name, profile, kind, concept, concepts, custom)
        profiles = sorted({p for _, p, _, _ in gen})
        out: dict[str, Any] = {
            "title": title,
            "description": ("Lab detector test data catalog. Browse per profile: "
                            + ", ".join(f"{p} ({table_name(p, 'runs')}, "
                                        f"{table_name(p, 'exposures')}, "
                                        f"{table_name(p, 'files')})" for p in profiles)
                            if profiles else "Lab detector test data catalog."),
            "databases": {db_name: {"tables": tables,
                                    "plugins": {"labcatalog": self._plugin(profiles, existing)}}},
        }
        if custom:
            out["custom_units"] = [f"{n} = [{n}]" for n in sorted(custom)]
        dash = Dashboards(self.db, self.profiles, self.warnings).build(db_name, profiles, concepts)
        if dash:   # for the datasette-dashboards plugin (extra `charts`); ignored without it
            out["plugins"] = {"datasette-dashboards": dash}
            for p, t in out["databases"][db_name]["plugins"]["labcatalog"]["profiles"].items():
                if f"{p}-run" in dash:
                    t["dashboards"] = {"run": f"{p}-run", "runs": f"{p}-runs"}
        return out

    def _plugin(self, profiles: list[str], existing: set[str]) -> dict[str, Any]:
        """Settings of labcatalog's Datasette plugin: per profile with all three generated
        tables, their names and the columns its home-page and run-page lists show."""
        out: dict[str, Any] = {"float_digits": self.float_digits, "profiles": {}}
        if self.tiled_url:
            out["tiled_url"] = self.tiled_url
        if self.data_urls:
            unknown = set(self.data_urls) - set(profiles) - {"*"}
            if unknown:
                self.warnings.append(f"--data-url for unknown profile(s): {sorted(unknown)}")
            out["data_urls"] = dict(self.data_urls)
        for p in profiles:
            t: dict[str, Any] = {k: table_name(p, k) for k in ("runs", "exposures", "files")}
            if not set(t.values()) <= existing:
                continue
            run_cols, exp_cols = self._columns(t["runs"]), self._columns(t["exposures"])
            page = ((self.profiles[p].get("browse") or {}).get("run_page") or {}) \
                if p in self.profiles else {}
            want = page.get("exposure_columns")
            if want is None:
                want = [c for c in ("image_type", "timestamp_min") if c in exp_cols]
            at = f"profile {p}: browse.run_page"
            t["exposure_columns"] = self._shown(want, exp_cols, t["exposures"],
                                                f"{at}.exposure_columns")
            by_type = page.get("test_types") or {}
            if not isinstance(by_type, Mapping) or not all(
                    isinstance(v, Mapping) and isinstance(v.get("exposure_columns"), list)
                    for v in by_type.values()):
                self.warnings.append(f"{at}.test_types: must map a test type to "
                                     "{exposure_columns: [...]}; ignored")
                by_type = {}
            if by_type and "test_type" not in run_cols:
                self.warnings.append(f"{at}.test_types: the profile maps no test_type; ignored")
            elif by_type:
                t["exposure_columns_by_type"] = {
                    str(k): self._shown(v["exposure_columns"], exp_cols, t["exposures"],
                                        f"{at}.test_types.{k}") for k, v in by_type.items()}
            home = ((self.profiles[p].get("browse") or {}).get("home") or {}) \
                if p in self.profiles else {}
            want = home.get("run_columns")
            if want is None:
                want = ["variant", "n_files", "n_exposures", "timestamp_min"]
            missing = [c for c in want if c not in run_cols]
            if missing and home.get("run_columns") is not None:
                self.warnings.append(f"profile {p}: browse.home.run_columns: no "
                                     f"column(s) {missing} in {t['runs']}")
            t["run_columns"] = [c for c in want if c in run_cols and c != "run_key"]
            if "timestamp_min" in run_cols:
                t["latest_by"] = "timestamp_min"
            if "timestamp_min" in exp_cols:
                t["exposures_by"] = "timestamp_min"
            prefix = self._run_prefix(p, t["runs"])
            if prefix:
                t["run_prefix"] = prefix
            out["profiles"][p] = t
        return out

    def _shown(self, want: list[str], cols: list[str], table: str,
               where: str) -> list[str | list[str]]:
        """The columns a list shows: a column's name, or for a number or time concept
        [concept, its _min column, its _max column], shown as one."""
        out: list[str | list[str]] = []
        for c in want:
            if c in cols:
                if c not in ("exposure_key", "n_files"):    # always shown
                    out.append(c)
            elif f"{c}_min" in cols and f"{c}_max" in cols:
                out.append([c, f"{c}_min", f"{c}_max"])
            else:
                self.warnings.append(f"{where}: no column {c!r} in {table}")
        return out

    def _run_prefix(self, p: str, runs: str) -> str:
        """The leading directories shown run keys leave out (display only; stored keys and
        links stay whole): the profile's `browse.run_prefix`, else the directories every run of
        the profile shares (a run keeps at least its own directory name)."""
        given = ((self.profiles[p].get("browse") or {}).get("run_prefix")
                 if p in self.profiles else None)
        if given is not None:
            given = str(given).strip("/")
            return given + "/" if given else ""
        lo, hi = self.db.execute(f"SELECT min(run_key), max(run_key) FROM [{runs}]") \
            .fetchone()
        if not lo or not hi:
            return ""
        n = 0
        while n < min(len(lo), len(hi)) and lo[n] == hi[n]:
            n += 1
        common = lo[:n]
        if n == len(lo) == len(hi):     # one run: keep its own directory name
            common = lo.rpartition("/")[0] + "/" if "/" in lo else ""
        return common[:common.rfind("/") + 1]

    def _columns(self, table: str) -> list[str]:
        return [r[1] for r in self.db.execute(f"PRAGMA table_info({json.dumps(table)})")]

    def _table(self, name: str, profile: str, kind: str, concept: str | None,
               concepts: Mapping[str, dict], custom: set[str]) -> dict[str, Any]:
        cols = self._columns(name)
        descs: dict[str, str] = {}
        units: dict[str, str] = {}
        if kind == "pivot":
            c = concepts.get(concept or "", {})
            unit = datasette_unit(c.get("unit"), custom)
            if unit:
                units = {col: unit for col in cols if col != "content_id"}
            descs["content_id"] = FIXED["content_id"] + f" (row in {table_name(profile, 'files')})"
            return {"description": f"{concept} of each {profile} file, one column per qualifier"
                                   + (f": {c['description']}" if c.get("description") else "")
                                   + (f" [{c['unit']}]" if c.get("unit") else ""),
                    "columns": descs, **({"units": units} if units else {})}
        agg = kind != "files"
        for col in cols:
            if col in FIXED:
                if not agg or col in ("exposure_key", "n_files", "n_with_headers", "n_present",
                                      "n_exposures"):
                    descs[col] = FIXED[col]
                continue
            base, how = col, None
            if col not in concepts:
                for suffix in ("_min", "_max", "_n"):
                    if col.endswith(suffix) and col[:-len(suffix)] in concepts:
                        base, how = col[:-len(suffix)], suffix
                        break
            if base not in concepts:
                continue
            c = concepts[base]
            if how != "_n":
                unit = datasette_unit(c["unit"], custom)
                if unit:
                    units[col] = unit
            if agg:
                continue  # Datasette lists every description above the table: the files table
                          # describes the concepts, the aggregate tables state the convention
            d = c["description"] or base
            if c["origin"] != "vocabulary":
                d += f" (defined by profile {c['origin']})"
            descs[col] = d
        files = table_name(profile, "files")
        what = {"files": f"One row per {profile} file, a column per concept the profile maps "
                         "(descriptions below)",
                "exposures": f"One row per {profile} exposure: the files of a run that share the "
                             "exposure key",
                "runs": f"One row per {profile} test run (directory)"}[kind]
        if agg:
            what += (f". Per concept of {files}: <c>_min / <c>_max for numbers and times; "
                     "<c> = the value when the whole group agrees (else empty) and <c>_n = its "
                     "number of distinct values, for text")
        meta: dict[str, Any] = {"description": what + ". Values in the concept's unit.",
                                "columns": descs}
        if units:
            meta["units"] = units
        facets, sort = self._facets_sort(profile, kind, cols, concepts)
        if facets:
            meta["facets"] = facets
        if sort:
            meta["sort_desc"] = sort
        return meta

    def _facets_sort(self, profile: str, kind: str, cols: list[str],
                     concepts: Mapping[str, dict]) -> tuple[list[str], str | None]:
        browse = (self.profiles[profile].get("browse") or {}) if profile in self.profiles else {}
        facets = (browse.get("facets") or {}).get(kind)
        if facets is None:
            core = {n for n, t, is_core in self.db.execute(
                "SELECT name, type, core FROM concept") if t == "str" and is_core}
            facets = (["variant"] if "variant" in cols else []) + [
                c for c in cols if c in core and c not in NO_DEFAULT_FACET[kind]] + (
                ["has_headers"] if "has_headers" in cols else []) + (
                ["content_present"] if "content_present" in cols else [])
        else:
            missing = [f for f in facets if f not in cols and f != "content_present"]
            if missing:
                self.warnings.append(f"profile {profile}: browse.facets.{kind}: no column(s) "
                                     f"{missing} in {table_name(profile, kind)}")
            facets = [f for f in facets if f in cols]
        sort = (browse.get("sort_desc") or {}).get(kind, SORT.get(kind))
        if sort not in cols:
            if (browse.get("sort_desc") or {}).get(kind):
                self.warnings.append(f"profile {profile}: browse.sort_desc.{kind}: no column "
                                     f"{sort!r} in {table_name(profile, kind)}")
            sort = None
        return facets, sort

    def write(self, out: Path | str, db_name: str, title: str = "labcatalog") -> Path:
        out = Path(out)
        out.write_text("# Generated by `labcatalog datasette`; edit profiles, not this file.\n"
                       + yaml.safe_dump(self.build(db_name, title), sort_keys=False,
                                        allow_unicode=True, width=100))
        for w in self.warnings:
            warnings.warn(w, stacklevel=2)
        return out

