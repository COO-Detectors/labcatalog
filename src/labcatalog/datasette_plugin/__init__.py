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
  picks (`browse.run_page`, copied into `run_sidecar` by resolve);
- Tiled links, only when the block has `tiled_url` (`labcatalog datasette --tiled-url`): file
  paths in files tables, file pages and run pages link to the run or file on that server. The
  links carry no API key: the Tiled server does its own authentication.

Everything is driven by the `plugins: {labcatalog: ...}` block that `labcatalog datasette`
writes per database; databases without it are left alone.
"""
from __future__ import annotations

import importlib.util
import json
import math
import shlex
import urllib.parse
from typing import Any
from urllib.parse import quote

import markupsafe
from datasette import hookimpl
from datasette.utils import tilde_encode, urlsafe_components

NAME = "labcatalog"
MAX_EXPOSURES = 500       # rows listed on a run page; the rest via the exposures table link
TILED_NODE = "/api/v1/metadata/"
LATEST_RUNS = 10          # per profile on the home page
LATEST_RUNS_SHARED = 3    # the same when the server has several catalogs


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


def tiled_links(base: str, profile: str, run_key: str | None = None,
                content_id: str | None = None) -> dict[str, str]:
    """URLs on a `labcatalog tiled` server: a file by content_id (its HDUs, each linking to
    its pixels), a run by its whole key ("/" written "~"). base: the server, or on a server
    with several catalogs Tiled's own URL of this one (<server>/api/v1/metadata/<catalog>), which
    `from_uri` opens as well. A plain <server>/<catalog> could be a server behind a path."""
    server, _, node = base.partition(TILED_NODE)
    api, node = f"{server}/api/v1", f"{node}/" if node else ""
    if content_id:
        cid = quote(content_id, safe=":")
        return {"hdus": f"{api}/search/{node}by_content/{cid}",
                "metadata": f"{api}/metadata/{node}by_content/{cid}",
                "python": f'c["by_content"]["{content_id}"]'}
    if run_key is None:
        raise ValueError("tiled_links needs a run key or a content_id")
    key = quote(run_key.replace("/", "~"), safe="~")
    return {"files": f"{api}/search/{node}{quote(profile)}/{key}",
            "metadata": f"{api}/metadata/{node}{quote(profile)}/{key}",
            "python": f'c["{profile}"]["{run_key.replace("/", "~")}"]'}


def _profile_of(cfg: dict, table: str | None, kind: str) -> str | None:
    return next((p for p, t in (cfg.get("profiles") or {}).items() if t.get(kind) == table), None)


def _run_link(datasette, database: str, t: dict, key: str) -> markupsafe.Markup:
    return markupsafe.Markup('<a href="{}" title="{}">{}</a>').format(
        datasette.urls.row(database, t["runs"], tilde_encode(key)), key,
        short_key(key, t.get("run_prefix")))


PRESENT = {   # content_present cells: whether the scan found the content (annex: fetched)
    1: markupsafe.Markup('<span class="lc-here" title="1: content present at the last scan">'
                         '&#10003; present</span>'),
    0: markupsafe.Markup('<span class="lc-absent" title="0: listed, content not fetched at the '
                         'last scan">not fetched</span>'),
}


@hookimpl
def render_cell(row, value, column, table, database, datasette):
    cfg = _config(datasette, database)
    if cfg is None:
        return None
    if column == "content_present" and value in (0, 1) and _profile_of(cfg, table, "files"):
        return PRESENT[value]
    if column == "rel_path" and isinstance(value, str) and _profile_of(cfg, table, "files"):
        out = markupsafe.Markup("{}").format(value)
        if _row_value(row, "content_present") == 0:
            out = markupsafe.Markup('<span class="lc-absent" title="content not fetched on the '
                                    'machine that built the catalog">{}</span>').format(value)
        url = data_url(cfg, _profile_of(cfg, table, "files"), value)
        if url:
            out += markupsafe.Markup(' <a class="lc-tiled" href="{}" title="download this file '
                                     'from the data server">download</a>').format(url)
        cid = _row_value(row, "content_id")
        if cfg.get("tiled_url") and isinstance(cid, str):
            url = tiled_links(cfg["tiled_url"], _profile_of(cfg, table, "files"),
                              content_id=cid)["hdus"]
            out += markupsafe.Markup(' <a class="lc-tiled" href="{}" title="this file\'s HDUs '
                                     'and pixels on the Tiled server">Tiled</a>').format(url)
        return out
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
        catalogs = [(n, cfg) for n in datasette.databases
                    if (cfg := _config(datasette, n)) is not None]
        catalogs.sort(key=lambda c: c[1].get("order", 0))
        latest = LATEST_RUNS if len(catalogs) == 1 else LATEST_RUNS_SHARED
        for db_name, cfg in catalogs:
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
                    + f"LIMIT {latest}")
                digits = int(cfg.get("float_digits", 6))
                out.append({
                    "profile": prof, "database": db_name, "counts": counts,
                    "data_note": cfg.get("data_note"), "several": len(catalogs) > 1,
                    "plots": (datasette.urls.path(f"/-/dashboards/{t['dashboards']['runs']}")
                              if t.get("dashboards") and _dashboards_installed() else None),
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
        shown = t.get("exposure_columns", [])
        if t.get("exposure_columns_by_type"):       # the run's test type may have its own
            row = (await db.execute(f"SELECT test_type FROM [{table}] WHERE run_key=?",
                                    [run_key])).first()
            shown = t["exposure_columns_by_type"].get(row[0] if row else None, shown)
        # (heading, its column, the _max column when a range is shown as one)
        cols = [("exposure_key", "exposure_key", None), ("n_files", "n_files", None)] + [
            (c, c, None) if isinstance(c, str) else tuple(c) for c in shown]
        select = dict.fromkeys(c for _, lo, hi in cols for c in (lo, hi) if c)
        total = (await db.execute(f"SELECT count(*) FROM [{t['exposures']}] WHERE run_key=?",
                                  [run_key])).first()[0]
        order = t.get("exposures_by")
        rows = await db.execute(
            f"SELECT {', '.join(f'[{c}]' for c in select)} FROM [{t['exposures']}] "
            "WHERE run_key=? " + (f"ORDER BY [{order}] " if order else "")
            + f"LIMIT {MAX_EXPOSURES}", [run_key])
        exposures = [{
            "link": datasette.urls.row(database, t["exposures"],
                                       f"{tilde_encode(run_key)},{tilde_encode(r[0])}"),
            "values": [fmt(r[lo], digits, units.get(lo)) if hi is None or r[lo] == r[hi] else
                       f"{fmt(r[lo], digits)} to {fmt(r[hi], digits, units.get(hi))}"
                       for _, lo, hi in cols],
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
        notes = await _notes(datasette, database, request, "run", run_key,
                             files_table=t["files"])
        run_dir = data_url(cfg, prof, run_key, directory=True)
        q = f"?run_key={tilde_encode(run_key)}"
        plots = (datasette.urls.path(f"/-/dashboards/{t['dashboards']['run']}?"
                                     + urllib.parse.urlencode({"run_key": run_key}))
                 if t.get("dashboards") and _dashboards_installed() else None)
        tiled = (tiled_links(cfg["tiled_url"], prof, run_key=run_key)
                 if cfg.get("tiled_url") else None)
        return {
            "tiled": tiled, "tiled_url": cfg.get("tiled_url"), "plots": plots,
            "run_dir": run_dir, "data_note": cfg.get("data_note"),
            "run_key": run_key, "run_prefix": t.get("run_prefix"),
            "overrides": overrides,
            "profile": prof, "columns": [c[0] for c in cols], "exposures": exposures, "total": total,
            "exposures_link": datasette.urls.table(database, t["exposures"]) + q,
            "files_link": datasette.urls.table(database, t["files"]) + q,
            "sidecars": sidecars, **notes,
        }

    async def file_page():
        cfg = _config(datasette, database)
        prof = _profile_of(cfg, table, "files")
        (cid,) = urlsafe_components(request.url_vars["pks"])
        db = datasette.get_database(database)
        run = (await db.execute(f"SELECT run_key FROM [{table}] WHERE content_id=?",
                                [cid])).first()
        out = {"tiled": tiled_links(cfg["tiled_url"], prof, content_id=cid)
               if cfg.get("tiled_url") else None, "tiled_url": cfg.get("tiled_url"),
               "data_note": cfg.get("data_note")}
        if cfg.get("data_urls"):
            paths = [r[0] for r in await db.execute(
                "SELECT DISTINCT rel_path FROM file_path WHERE content_id=? ORDER BY rel_path",
                [cid])] if await db.table_exists("file_path") else []
            out["downloads"] = [{"path": p, "url": data_url(cfg, prof, p)} for p in paths
                                if data_url(cfg, prof, p)]
        out.update(await _notes(datasette, database, request, "file", cid,
                                run_key=run[0] if run else None))
        return out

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
        if cfg and _profile_of(cfg, table, "files"):
            async def file_vars():
                return {"labcatalog_file": await file_page()}
            return file_vars
    return {}


def data_url(cfg: dict, profile: str | None, rel_path: str | None,
              directory: bool = False) -> str | None:
    """The data server's URL of a repository-relative path (`--data-url`: one base URL, or
    one per profile), or None when no data server is configured for the profile."""
    urls = cfg.get("data_urls") or {}
    base = urls.get(profile or "") or urls.get("*")
    if not base or not rel_path:
        return None
    return f"{base}/{quote(rel_path.strip('/'), safe='/')}" + ("/" if directory else "")


async def _notes(datasette, database: str, request, target_type: str, key: str,
                 files_table: str | None = None, run_key: str | None = None) -> dict[str, Any]:
    """Notes on a run (and on its files) or on a file (and on its run), and the
    `labcatalog note` command that adds one, with this server as the key check."""
    db = datasette.get_database(database)
    scheme = "https" if datasette.setting("force_https_urls") else request.scheme   # behind a proxy
    base = f"{scheme}://{request.host}{datasette.urls.path('/')}".rstrip("/")
    cmd = (f"labcatalog note {shlex.quote(key)} \"your note\" --notes NOTES_CLONE "
           f"--catalog-url {base} --push")
    if not await db.table_exists("annotation"):
        return {"notes": [], "note_command": cmd}
    cols = "note_id, target_type, target_key, kind, tags, author, created, body"
    # notes written against a provisional content ID that has since been hashed
    alias = await db.table_exists("content_alias")
    if target_type == "run":
        files = f"SELECT content_id FROM [{files_table}] WHERE run_key=?"
        if files_table and alias:
            files += f" UNION SELECT alias FROM content_alias WHERE content_id IN ({files})"
        sql = (f"SELECT {cols} FROM annotation WHERE (target_type='run' AND target_key=?)"
               + (f" OR (target_type='file' AND target_key IN ({files}))" if files_table else "")
               + " ORDER BY created")
        args = [key] + ([key, key] if files_table and alias else [key] if files_table else [])
    else:
        same = ("target_key=? OR target_key IN (SELECT alias FROM content_alias WHERE "
                "content_id=?)") if alias else "target_key=?"
        sql = (f"SELECT {cols} FROM annotation WHERE (target_type='file' AND ({same}))"
               + (" OR (target_type='run' AND target_key=?)" if run_key else "")
               + " ORDER BY created")
        args = ([key, key] if alias else [key]) + ([run_key] if run_key else [])
    notes = []
    for nid, ttype, tkey, kind, tags, author, created, body in await db.execute(sql, args):
        notes.append({"id": nid, "about": "" if ttype == target_type else
                      ("on file " + tkey[:20] + "…" if ttype == "file" else "on its run"),
                      "kind": kind, "tags": json.loads(tags) if tags else [],
                      "author": author, "created": created, "body": body})
    return {"notes": notes, "note_command": cmd}


def _dashboards_installed() -> bool:
    """Whether the datasette-dashboards plugin (extra `charts`) can serve the generated
    dashboards; their links are left out otherwise."""
    return importlib.util.find_spec("datasette_dashboards") is not None


def _row_value(row, column: str) -> Any:
    """A column of the row Datasette passes to render_cell (sqlite3.Row or mapping)."""
    try:
        return row[column]
    except (KeyError, IndexError, TypeError):
        return None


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
