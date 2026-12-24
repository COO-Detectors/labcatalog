"""Chart dashboards for Datasette, generated from the catalog: configuration for the
datasette-dashboards plugin (Vega-Lite charts from SQL), written into the metadata by
`labcatalog datasette` / `labcatalog package`. Without the plugin installed Datasette ignores it.

Per profile, two dashboards:

  <profile>-run    one test run (filter: run key): each plotted concept per file over time,
                   coloured by image type (or variant)
  <profile>-runs   all runs (filter: test type): a histogram of each concept over all files
                   (binned in SQL, so a 2M-file catalog sends one row per bin), each run's
                   [min, max] over time, and files per run; split and filtered by test type
                   (or variant)

Which concepts are plotted is generic by default (the numeric core concepts the files table
has); a profile picks its own:

    browse:
      plots:
        concepts: [exposure_time, detector_temp, back_bias]
        color: image_type          # files column the per-run charts colour by
        group: test_type           # column the all-runs charts split and filter by
      # plots: false               # no dashboards for this profile

These are metadata summaries for browsing; analysis plots belong in analysis tools.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .concepts.tables import table_name

BINS = 40
NUMERIC = ("float", "int")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class Dashboards:
    def __init__(self, db, profiles: Mapping[str, Any], warnings: list[str]):
        self.db, self.profiles, self.warnings = db, profiles, warnings

    def build(self, db_name: str, profiles: list[str],
              concepts: Mapping[str, dict]) -> dict[str, Any]:
        """{dashboard slug: config} for datasette-dashboards."""
        out: dict[str, Any] = {}
        for p in profiles:
            out.update(self._profile(db_name, p, concepts))
        return out

    def _columns(self, table: str) -> list[str]:
        return [r[1] for r in self.db.execute(f"PRAGMA table_info({_q(table)})")]

    def _profile(self, db_name: str, p: str, concepts: Mapping[str, dict]) -> dict[str, Any]:
        files, runs = table_name(p, "files"), table_name(p, "runs")
        fcols, rcols = self._columns(files), self._columns(runs)
        if not fcols or not rcols:
            return {}
        cfg = ((self.profiles[p].get("browse") or {}).get("plots")
               if p in self.profiles else None)
        if cfg is False:
            return {}
        cfg = cfg if isinstance(cfg, dict) else {}
        want = cfg.get("concepts")
        if want is None:
            core = {n for n, (t, is_core) in self._core().items() if t in NUMERIC and is_core}
            want = [c for c in fcols if c in core]
        plot = []
        for c in want:
            if c in fcols and concepts.get(c, {}).get("type") in NUMERIC:
                plot.append(c)
            else:
                self.warnings.append(f"profile {p}: browse.plots.concepts: {c!r} is not a "
                                     f"numeric column of {files}")
        color = cfg.get("color") or ("image_type" if "image_type" in fcols else "variant")
        if color not in fcols:
            self.warnings.append(f"profile {p}: browse.plots.color: no column {color!r} in "
                                 f"{files}")
            color = "variant"
        x = "timestamp" if "timestamp" in fcols else None
        # the all-runs charts split by test type when files and runs have it, else variant
        group = cfg.get("group") or ("test_type" if "test_type" in fcols and "test_type" in rcols
                                     else "variant")
        return {f"{p}-run": self._run(db_name, p, files, runs, plot, color, x, concepts),
                f"{p}-runs": self._runs(db_name, p, files, runs, rcols, plot, concepts, group)}

    def _core(self) -> dict[str, tuple[str, int]]:
        return {n: (t, c) for n, t, c in self.db.execute("SELECT name, type, core FROM concept")}

    @staticmethod
    def _title(c: str, concepts: Mapping[str, dict]) -> str:
        unit = concepts.get(c, {}).get("unit")
        return f"{c} ({unit})" if unit else c

    def _run(self, db_name, p, files, runs, plot, color, x, concepts) -> dict[str, Any]:
        latest = self.db.execute(
            f"SELECT run_key FROM {_q(runs)} ORDER BY "
            + ("timestamp_min DESC" if "timestamp_min" in self._columns(runs) else "run_key DESC")
            + " LIMIT 1").fetchone()
        charts: dict[str, Any] = {}
        xenc = ({"field": "timestamp", "type": "temporal"} if x else
                {"field": "frame", "type": "quantitative", "title": "file (path order)"})
        order = "timestamp" if x else "rel_path"
        xsel = "timestamp" if x else f"ROW_NUMBER() OVER (ORDER BY rel_path) AS frame"
        for c in plot:
            charts[c] = {
                "title": f"{c} per file", "db": db_name, "library": "vega-lite",
                "query": (f"SELECT {xsel}, {_q(c)}, {_q(color)}, rel_path FROM {_q(files)} "
                          f"WHERE run_key = :run_key AND {_q(c)} IS NOT NULL ORDER BY {order}"),
                "display": {"mark": {"type": "point", "tooltip": True},
                            "encoding": {"x": xenc,
                                         "y": {"field": c, "type": "quantitative",
                                               "scale": {"zero": False},
                                               "title": self._title(c, concepts)},
                                         "color": {"field": color, "type": "nominal"}}}}
        present = "content_present" in self._columns(files)
        charts["files"] = {
            "title": "Files by " + color, "db": db_name, "library": "vega-lite",
            "query": (f"SELECT {_q(color)}{', content_present' if present else ''}, "
                      f"count(*) AS n FROM {_q(files)} WHERE run_key = :run_key "
                      f"GROUP BY {'1, 2' if present else '1'}"),
            "display": {"mark": {"type": "bar", "tooltip": True},
                        "encoding": {"x": {"field": color, "type": "nominal"},
                                     "y": {"field": "n", "type": "quantitative",
                                           "title": "files"},
                                     **({"color": {"field": "content_present",
                                                   "type": "nominal",
                                                   "title": "content present"}}
                                        if present else {})}}}
        keys = list(charts)
        return {"title": f"{p}: one run",
                "description": ("Values of each file of one test run (files without "
                                "extracted headers have no header values). Set the run key "
                                "(whole, as in the runs table)."),
                "filters": {"run_key": {"name": "Run key", "type": "text",
                                        **({"default": latest[0]} if latest else {})}},
                "layout": [keys[i:i + 2] if i + 1 < len(keys) else [keys[i], keys[i]]
                           for i in range(0, len(keys), 2)],
                "charts": charts}

    def _runs(self, db_name, p, files, runs, rcols, plot, concepts, group) -> dict[str, Any]:
        charts: dict[str, Any] = {}
        vf = f"[[ AND {_q(group)} = :{group} ]]"
        for c in plot:
            lo, hi = self.db.execute(f"SELECT min({_q(c)}), max({_q(c)}) FROM {_q(files)}") \
                .fetchone()
            if lo is None:
                continue
            width = (hi - lo) / BINS or 1.0
            title = self._title(c, concepts)
            charts[f"{c}_hist"] = {
                "title": f"{c}: all files", "db": db_name, "library": "vega-lite",
                "query": (f"SELECT {_q(group)}, {lo!r} + {width!r} * CAST(({_q(c)} - {lo!r}) / "
                          f"{width!r} AS INTEGER) AS bin, count(*) AS n FROM {_q(files)} "
                          f"WHERE {_q(c)} IS NOT NULL {vf} GROUP BY 1, 2"),
                "display": {"mark": {"type": "bar", "tooltip": True},
                            "encoding": {"x": {"field": "bin", "type": "quantitative",
                                               "bin": {"binned": True, "step": width},
                                               "title": title},
                                         "x2": {"field": "bin_end"},
                                         "y": {"field": "n", "type": "quantitative",
                                               "aggregate": "sum", "title": "files"},
                                         "color": {"field": group, "type": "nominal"}},
                            "transform": [{"calculate": f"datum.bin + {width!r}",
                                           "as": "bin_end"}]}}
            if f"{c}_min" in rcols and "timestamp_min" in rcols:
                charts[f"{c}_runs"] = {
                    "title": f"{c}: each run's range over time", "db": db_name,
                    "library": "vega-lite",
                    "query": (f"SELECT run_key, {_q(group)}, timestamp_min, {_q(c + '_min')} AS lo, "
                              f"{_q(c + '_max')} AS hi FROM {_q(runs)} WHERE {_q(c + '_min')} IS NOT NULL "
                              f"{vf} ORDER BY timestamp_min"),
                    "display": {"layer": [
                        {"mark": {"type": "rule"},
                         "encoding": {"x": {"field": "timestamp_min", "type": "temporal",
                                            "title": "run start"},
                                      "y": {"field": "lo", "type": "quantitative",
                                            "scale": {"zero": False}, "title": title},
                                      "y2": {"field": "hi"},
                                      "color": {"field": group, "type": "nominal"}}},
                        {"mark": {"type": "point", "tooltip": True, "filled": True},
                         "encoding": {"x": {"field": "timestamp_min", "type": "temporal"},
                                      "y": {"field": "hi", "type": "quantitative"},
                                      "color": {"field": group, "type": "nominal"},
                                      "tooltip": [{"field": "run_key"}, {"field": "lo"},
                                                  {"field": "hi"}]}}]}}
        charts["n_files"] = {
            "title": "Files per run", "db": db_name, "library": "vega-lite",
            "query": f"SELECT n_files, {_q(group)} FROM {_q(runs)} WHERE 1=1 {vf}",
            "display": {"mark": {"type": "bar", "tooltip": True},
                        "encoding": {"x": {"field": "n_files", "type": "quantitative",
                                           "bin": {"maxbins": 40}, "title": "files per run"},
                                     "y": {"aggregate": "count", "type": "quantitative",
                                           "title": "runs"},
                                     "color": {"field": group, "type": "nominal"}}}}
        keys = list(charts)
        return {"title": f"{p}: all runs",
                "description": ("Statistics over all runs and files (header values only "
                                f"where headers were extracted). Leave {group} empty for all."),
                "filters": {group: {"name": group, "type": "select", "db": db_name,
                                    "query": (f"SELECT DISTINCT {_q(group)} FROM {_q(runs)} "
                                              f"WHERE {_q(group)} IS NOT NULL ORDER BY 1")}},
                "layout": [keys[i:i + 2] if i + 1 < len(keys) else [keys[i], keys[i]]
                           for i in range(0, len(keys), 2)],
                "charts": charts}
