"""labcatalog's Datasette plugin (installed with the `serve` extra; Datasette finds it through
the `datasette` entry-point group). Display only: the database stays read-only and JSON/CSV
exports keep the stored values.

- numbers: floats shown to `float_digits` significant digits (full value on hover), with the
  column's unit from the metadata;
- content_id columns: cut short with CSS (the full hash is still the link / the value);
- run keys: shown without the profile's `run_prefix` (leading directories all its runs share),
  full key on hover; links, filters and exports use the whole key;
- home page: per profile, counts and the latest runs;
- run pages (`<profile>__runs` rows): the run's exposures and the sidecar excerpts the profile
  picks (`browse.run_page`, copied into `run_sidecar` by resolve).

Everything is driven by the `plugins: {labcatalog: ...}` block that `labcatalog datasette`
writes per database; databases without it are left alone.
"""
from __future__ import annotations

import json
import math
from typing import Any

import markupsafe
from datasette import hookimpl
from datasette.utils import tilde_encode, urlsafe_components

NAME = "labcatalog"
MAX_EXPOSURES = 500       # rows listed on a run page; the rest via the exposures table link
LATEST_RUNS = 10


def fmt(value: Any, digits: int, unit: str | None = None) -> str:
    if isinstance(value, float) and math.isfinite(value):
        text = f"{value:.{digits}g}"
    elif value is None:
        return ""
    else:
        text = str(value)
    return f"{text} {unit}" if unit else text


def _config(datasette, database: str | None) -> dict | None:
    if not database:
        return None
    return datasette.plugin_config(NAME, database=database)


def short_key(key: Any, prefix: str | None) -> Any:
    """A run key without the display prefix (unchanged if it does not start with it)."""
    if prefix and isinstance(key, str) and key.startswith(prefix) and len(key) > len(prefix):
        return key[len(prefix):]
    return key


def _tables_of(cfg: dict, table: str | None) -> dict | None:
    """The profile's table settings if `table` is one of its runs/exposures/files tables."""
    for t in (cfg.get("profiles") or {}).values():
        if table in (t.get("runs"), t.get("exposures"), t.get("files")):
            return t
    return None


def _run_link(datasette, database: str, t: dict, key: str) -> markupsafe.Markup:
    return markupsafe.Markup('<a href="{}" title="{}">{}</a>').format(
        datasette.urls.row(database, t["runs"], tilde_encode(key)), key,
        short_key(key, t.get("run_prefix")))


@hookimpl
def render_cell(value, column, table, database, datasette):
    cfg = _config(datasette, database)
    if cfg is None:
        return None
    if column == "run_key":     # files and exposures tables (the runs table's key is its link)
        t = _tables_of(cfg, table)
        key = value.get("value") if isinstance(value, dict) else value
        if t and t.get("run_prefix") and isinstance(key, str) and table != t["runs"]:
            return _run_link(datasette, database, t, key)
        return None
    if not isinstance(value, float) or not math.isfinite(value):
        return None
    unit = ((datasette.metadata("units", database=database, table=table) or {}).get(column)
            if table else None)
    text = fmt(value, int(cfg.get("float_digits", 6)), unit)
    return markupsafe.Markup('<span title="{}">{}</span>').format(
        repr(value), markupsafe.Markup("&nbsp;").join(text.split(" ")))


@hookimpl
def extra_template_vars(template, database, table, view_name, request, datasette):
    async def home():
        out = []
        for db_name in datasette.databases:
            cfg = _config(datasette, db_name)
            if cfg is None:
                continue
            db = datasette.get_database(db_name)
            for prof, t in (cfg.get("profiles") or {}).items():
                counts = {}
                for kind in ("runs", "exposures", "files"):
                    counts[kind] = (await db.execute(
                        f"SELECT count(*) FROM [{t[kind]}]")).first()[0]
                order = t.get("latest_by")
                cols = ["run_key"] + [c for c in t.get("run_columns", [])]
                rows = await db.execute(
                    f"SELECT {', '.join(f'[{c}]' for c in cols)} FROM [{t['runs']}] "
                    + (f"ORDER BY [{order}] DESC " if order else "ORDER BY rowid DESC ")
                    + f"LIMIT {LATEST_RUNS}")
                digits = int(cfg.get("float_digits", 6))
                out.append({
                    "profile": prof, "database": db_name, "counts": counts,
                    "links": {k: datasette.urls.table(db_name, t[k])
                              for k in ("runs", "exposures", "files")},
                    "columns": cols[1:],
                    "run_prefix": t.get("run_prefix"),
                    "latest": [{"run_key": r[0], "short": short_key(r[0], t.get("run_prefix")),
                                "link": datasette.urls.row(db_name, t["runs"], tilde_encode(r[0])),
                                "values": [fmt(v, digits) for v in r[1:]]} for r in rows],
                })
        return out

    async def run_page():
        cfg = _config(datasette, database)
        prof, t = next(((p, t) for p, t in (cfg.get("profiles") or {}).items()
                        if t.get("runs") == table), (None, None))
        (run_key,) = urlsafe_components(request.url_vars["pks"])
        db = datasette.get_database(database)
        digits = int(cfg.get("float_digits", 6))
        units = datasette.metadata("units", database=database, table=t["exposures"]) or {}
        cols = ["exposure_key", "n_files"] + list(t.get("exposure_columns", []))
        total = (await db.execute(f"SELECT count(*) FROM [{t['exposures']}] WHERE run_key=?",
                                  [run_key])).first()[0]
        order = t.get("exposures_by")
        rows = await db.execute(
            f"SELECT {', '.join(f'[{c}]' for c in cols)} FROM [{t['exposures']}] "
            "WHERE run_key=? " + (f"ORDER BY [{order}] " if order else "")
            + f"LIMIT {MAX_EXPOSURES}", [run_key])
        exposures = [{
            "link": datasette.urls.row(database, t["exposures"],
                                       f"{tilde_encode(run_key)},{tilde_encode(r[0])}"),
            "values": [fmt(v, digits, units.get(c)) for c, v in zip(cols, r)],
        } for r in rows]
        sidecars = []
        for name, path, vj in await db.execute(
                "SELECT name, path, value_json FROM run_sidecar WHERE profile=? AND run_key=? "
                "ORDER BY name, path", [prof, run_key]):
            sidecars.append({"title": name + (f": {path}" if path else ""),
                             **_present(json.loads(vj) if vj is not None else None)})
        overrides = []
        if await db.table_exists("run_override"):
            for c, vj, why in await db.execute(
                    "SELECT concept, value_json, why FROM run_override WHERE profile=? AND "
                    "run_key=? ORDER BY concept", [prof, run_key]):
                v = json.loads(vj) if vj is not None else None
                overrides.append({"concept": c, "why": why,
                                  "value": "(cleared)" if v is None else str(v)})
        q = f"?run_key={tilde_encode(run_key)}"
        return {
            "run_key": run_key, "run_prefix": t.get("run_prefix"),
            "overrides": overrides,
            "profile": prof, "columns": cols, "exposures": exposures, "total": total,
            "exposures_link": datasette.urls.table(database, t["exposures"]) + q,
            "files_link": datasette.urls.table(database, t["files"]) + q,
            "sidecars": sidecars,
        }

    # Datasette awaits a returned function (not values inside a dict).
    if view_name == "table" and table:
        cfg = _config(datasette, database)
        t = _tables_of(cfg, table) if cfg else None
        if t and t.get("run_prefix"):
            async def table_vars():
                return {"labcatalog_pk": lambda cell: _short_pk(cell, t["run_prefix"])}
            return table_vars
    if view_name == "index":
        async def index_vars():
            return {"labcatalog_home": await home()}
        return index_vars
    if view_name == "row" and table:
        cfg = _config(datasette, database)
        if cfg and any(t.get("runs") == table for t in (cfg.get("profiles") or {}).values()):
            async def row_vars():
                return {"labcatalog_run": await run_page()}
            return row_vars
    return {}


def _short_pk(cell: dict, prefix: str) -> Any:
    """A primary-key link cell (runs: run_key; exposures: run_key,exposure_key) with the run
    key's display prefix left out of the link text; the link itself is unchanged."""
    if cell.get("value_type") != "pk" or not isinstance(cell.get("raw"), str):
        return cell["value"]
    raw = cell["raw"]
    if not raw.startswith(prefix) or len(raw) <= len(prefix):
        return cell["value"]
    full = str(markupsafe.escape(raw))
    text = str(cell["value"])
    end = f">{full}</a>"
    if not text.endswith(end):
        return cell["value"]
    return markupsafe.Markup(text[:-len(end)] + f' title="{full}">'
                             + str(markupsafe.escape(raw[len(prefix):])) + "</a>")


def _present(value: Any) -> dict[str, Any]:
    """How a sidecar excerpt is shown: a key/value list, lines of text, or a JSON block."""
    if isinstance(value, dict) and all(not isinstance(v, (dict, list)) or
                                       (isinstance(v, list) and len(v) <= 20 and
                                        all(not isinstance(x, (dict, list)) for x in v))
                                       for v in value.values()):
        return {"kind": "mapping", "items": [(k, ", ".join(map(str, v)) if isinstance(v, list)
                                              else str(v)) for k, v in value.items()]}
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return {"kind": "lines", "text": "\n".join(value), "n": len(value)}
    if value is None:
        return {"kind": "none"}
    return {"kind": "json", "text": json.dumps(value, indent=2, default=str)}
