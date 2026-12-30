"""Per-profile tables generated from the long `condition` table, for browsing (Datasette).

For each profile with concepts (column sets from `profile_concept` / `concept_qualifier`):

- `<profile>__files`: one row per resolved content, a typed column per unqualified concept the
  profile maps in any variant (file-level values), plus rel_path, run_key, exposure_key and
  has_headers (0 when the content was not extracted: values from path fields and sidecars only).
- `<profile>__<concept>`: one per qualified concept, one row per content, a column per qualifier
  (e.g. bias_voltage per bias line). Named `<profile>__<concept>_pivot` if the concept is
  called files, exposures or runs.
- `<profile>__exposures` (run_key, exposure_key) and `<profile>__runs` (run_key): aggregates of
  the files table. Numbers and datetimes give `<c>_min`/`<c>_max`; text gives `<c>` (the value
  when the group agrees, else NULL) and `<c>_n` (distinct values); n_with_headers counts the
  files whose headers were read.

Tables, not views: a view over the long table would pivot millions of rows per page. They are
kept up to date incrementally (contents re-resolved or regrouped, and their runs); a table whose
column set changed (a profile mapping a new concept, a new qualifier) is rebuilt. `generated_table`
lists them with the spec they were built for. Foreign keys (files/exposures run_key -> runs,
pivot content_id -> files) let a browser link rows; they are not enforced.

Indexes (named `<table>__ix_<column>`) are kept in step with what is wanted after every update:
the default sort column of each kind (timestamp / timestamp_min) and the concepts a profile lists
in `browse.indexes` (a list for all three kinds, or a mapping per kind). On aggregate tables a
concept means its `<c>_min` and `<c>_max` columns (text: `<c>`); a column name works too. Files and
exposures are indexed by (run_key, exposure_key) anyway (index / primary key), for run pages.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..store import Catalog

FIXED = ("content_id", "variant", "rel_path", "run_key", "exposure_key", "has_headers",
         "content_present")
SQLTYPE = {"float": "REAL", "int": "INTEGER", "bool": "INTEGER", "str": "TEXT", "datetime": "TEXT"}
KINDS = ("files", "exposures", "runs")
LAYOUT = 5              # bump when the generated DDL changes: every table is rebuilt once
MAX_QUALIFIERS = 1000   # SQLite's default limit is 2000 columns
SORT_INDEX = {"files": "timestamp", "exposures": "timestamp_min", "runs": "timestamp_min"}
BATCH = 500


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def q(name: str) -> str:
    """A quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


def table_name(profile: str, suffix: str) -> str:
    return re.sub(r"\W", "_", profile) + "__" + suffix


def _value(ctype: str) -> str:
    return "value_text" if ctype in ("str", "datetime") else "value_num"


@dataclass
class TableStats:
    rebuilt: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    indexed: list[str] = field(default_factory=list)      # indexes created
    unindexed: list[str] = field(default_factory=list)    # indexes dropped
    warnings: list[str] = field(default_factory=list)


class ConceptTables:
    def __init__(self, catalog: Catalog):
        self.catalog = catalog
        self.db = catalog.db
        self._tell: Callable[[str], None] = lambda what: None

    def begin(self, profile: str | None = None) -> set[str]:
        """Mark the tables (of one profile) as being updated, until `end`. Returns the profiles
        still marked from a resolve that was stopped: files it finished count as done now, so only
        a full rebuild is sure to show them."""
        where, args = (" WHERE profile=?", (profile,)) if profile else ("", ())
        left = {p for p, at in self.db.execute(
            "SELECT profile, built_at FROM generated_table" + where, args) if not at}
        self.db.execute("UPDATE generated_table SET built_at=''" + where, args)
        return left

    def end(self) -> None:
        self.db.execute("UPDATE generated_table SET built_at=? WHERE built_at=''", (_now(),))

    def update(self, profiles: Iterable[str], touched: Mapping[str, set[str]],
               runs: Mapping[str, set[str]], full: Container[str] = (),
               indexes: Mapping[str, object] | None = None,
               tell: Callable[[str], None] = lambda what: None) -> TableStats:
        """Bring each profile's tables up to date. touched: profile -> content_ids re-resolved
        or regrouped; runs: profile -> run_keys those files are in or left. full: profiles to
        rebuild. indexes: profile -> its `browse.indexes` value. tell: called with what is about to
        be done, for progress displays."""
        st, self._tell = TableStats(), tell
        for p in sorted(profiles):
            self._profile(p, touched.get(p, set()), runs.get(p, set()), p in full, st)
            if self.db.execute("SELECT 1 FROM generated_table WHERE profile=? LIMIT 1",
                               (p,)).fetchone():
                self._indexes(p, (indexes or {}).get(p), st)
        if st.indexed:
            self.db.execute("PRAGMA optimize")   # statistics for the planner
        return st

    # -- indexes ----------------------------------------------------------------------------

    def _indexes(self, p: str, declared: object, st: TableStats) -> None:
        if declared is None:
            declared = {}
        if isinstance(declared, list):
            declared = {k: declared for k in KINDS}
        if not isinstance(declared, dict) or not all(isinstance(v, list) for v in declared.values()):
            st.warnings.append(f"profile {p}: browse.indexes must be a list of concepts or a "
                               f"mapping kind -> list; ignored")
            declared = {}
        for k in sorted(set(declared) - set(KINDS)):
            st.warnings.append(f"profile {p}: browse.indexes.{k}: not one of {', '.join(KINDS)}")
        for kind in KINDS:
            name = table_name(p, kind)
            cols = [r[1] for r in self.db.execute(f"PRAGMA table_info({q(name)})")]
            if not cols:
                continue
            want: list[list[str]] = []
            if SORT_INDEX[kind] in cols:
                want.append([SORT_INDEX[kind]])
            for c in declared.get(kind, []):
                c = str(c)
                found = ([c] if c in cols else
                         [x for x in (c + "_min", c + "_max") if x in cols] if kind != "files"
                         else [])
                if not found:
                    st.warnings.append(f"profile {p}: browse.indexes: {name} has no column {c!r}"
                                       + (" (nor _min/_max)" if kind != "files" else ""))
                want += [[x] for x in found if [x] not in want]
            wanted = {f"{name}__ix_{'__'.join(w)}": w for w in want}
            have = {n for (n,) in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?", (name,))
                if n.startswith(name + "__ix_")}
            for n in sorted(have - set(wanted)):
                self.db.execute(f"DROP INDEX {q(n)}")
                st.unindexed.append(n)
            for n in sorted(set(wanted) - have):
                self._tell(f"indexing {n}")
                self.db.execute(f"CREATE INDEX {q(n)} ON {q(name)}("
                                f"{', '.join(q(c) for c in wanted[n])})")
                st.indexed.append(n)

    # -- one profile ------------------------------------------------------------------------

    def drop_profile(self, p: str) -> list[str]:
        """Drop a profile's generated tables and column bookkeeping; returns the tables."""
        names = [n for (n,) in self.db.execute(
            "SELECT name FROM generated_table WHERE profile=? ORDER BY name", (p,))]
        for n in names:
            self.db.execute(f"DROP TABLE IF EXISTS {q(n)}")
        for t in ("generated_table", "profile_concept", "concept_qualifier", "run_sidecar",
                  "run_override"):
            self.db.execute(f"DELETE FROM {t} WHERE profile=?", (p,))
        return names

    def _profile(self, p: str, ids: set[str], runs: set[str], full: bool, st: TableStats) -> None:
        rows = self.db.execute("SELECT concept, type, qualified FROM profile_concept "
                               "WHERE profile=? ORDER BY position", (p,)).fetchall()
        if not rows:  # the profile maps no concepts (any more)
            st.dropped += self.drop_profile(p)
            return
        plain = []
        for c, t, qual in rows:
            if qual:
                continue
            if c in FIXED:
                st.warnings.append(f"{p}: concept {c!r} has a reserved column name; "
                                   f"left out of {table_name(p, 'files')}")
                continue
            plain.append((c, t))
        existing = {n: cj for n, cj in self.db.execute(
            "SELECT name, columns_json FROM generated_table WHERE profile=?", (p,))}
        keep: set[str] = set()

        files = table_name(p, "files")
        keep.add(files)
        files_rebuilt = self._sync(files, p, "files", None, plain, existing, full, ids, st,
                                   self._create_files, self._fill_files)

        for c, t in ((c, t) for c, t, qual in rows if qual):
            name = table_name(p, c + "_pivot" if c in KINDS else c)
            keep.add(name)
            quals = [r[0] for r in self.db.execute(
                "SELECT qualifier FROM concept_qualifier WHERE profile=? AND concept=? "
                "ORDER BY qualifier", (p, c))]
            if not quals:
                continue
            if len(quals) > MAX_QUALIFIERS:
                st.warnings.append(f"{p}: {c} has {len(quals)} qualifiers; {name} keeps the "
                                   f"first {MAX_QUALIFIERS}")
                quals = quals[:MAX_QUALIFIERS]
            spec = {"type": t, "columns": _columns(quals)}
            self._sync(name, p, "pivot", c, spec, existing, full, ids, st,
                       self._create_pivot, self._fill_pivot)

        aggs = _aggregates(plain, st, p)
        for kind in ("exposures", "runs"):
            name = table_name(p, kind)
            keep.add(name)
            self._sync(name, p, kind, None, aggs, existing, full or files_rebuilt, runs, st,
                       self._create_agg, self._fill_agg)

        for name in sorted(set(existing) - keep):
            self.db.execute(f"DROP TABLE IF EXISTS {q(name)}")
            self.db.execute("DELETE FROM generated_table WHERE name=?", (name,))
            st.dropped.append(name)

    def _sync(self, name, p, kind, concept, spec, existing, full, keys, st, create, fill) -> bool:
        """Rebuild `name` if asked or its spec changed, else refresh the rows of `keys`
        (content_ids, or run_keys for aggregates). True if rebuilt."""
        spec_json = json.dumps({"layout": LAYOUT, "spec": spec}, sort_keys=True)
        if full or existing.get(name) != spec_json:
            self._tell(f"building {name}")
            self.db.execute(f"DROP TABLE IF EXISTS {q(name)}")
            create(name, p, kind, spec)
            fill(name, p, kind, concept, spec, None)
            self.db.execute(
                "INSERT OR REPLACE INTO generated_table(name, profile, kind, concept, columns_json, "
                "built_at) VALUES (?,?,?,?,?,?)",
                (name, p, kind, concept, spec_json, _now()))
            st.rebuilt.append(name)
            return True
        if keys:
            self._tell(f"updating {name}")
            key_col = "run_key" if kind in ("exposures", "runs") else "content_id"
            ks = sorted(keys)
            for i in range(0, len(ks), BATCH):
                b = ks[i:i + BATCH]
                self.db.execute(f"DELETE FROM {q(name)} WHERE {key_col} IN "
                                f"({','.join('?' * len(b))})", b)
                fill(name, p, kind, concept, spec, b)
            st.updated.append(name)
        return False

    # -- files ------------------------------------------------------------------------------

    def _create_files(self, name: str, p: str, kind: str, spec: list) -> None:
        cols = ", ".join(f"{q(c)} {SQLTYPE[t]}" for c, t in spec)
        runs = q(table_name(p, "runs"))
        self.db.execute(f"CREATE TABLE {q(name)} ({_doc(name, p, kind)}content_id TEXT PRIMARY KEY, "
                        f"variant TEXT, rel_path TEXT, run_key TEXT REFERENCES {runs}(run_key), "
                        "exposure_key TEXT, has_headers INTEGER, content_present INTEGER"
                        + (", " + cols if cols else "") + ")")
        self.db.execute(f"CREATE INDEX {q(name + '_run')} ON {q(name)}(run_key, exposure_key)")

    def _fill_files(self, name, p, kind, concept, spec, ids) -> None:
        # file-level values from condition (per content), run-level ones from run_condition
        # (per run and variant); a concept is stored in one or the other
        piv = "".join(f", MAX(CASE WHEN concept=? THEN {_value(t)} END) AS v{i}"
                      for i, (_, t) in enumerate(spec))
        sel = "".join(f",\n COALESCE(a.v{i}, b.v{i})" for i in range(len(spec)))
        names = [c for c, _ in spec]
        fwhere, rwhere, where, args_f, args_r, args = "profile=?", "profile=?", "r.profile=?", \
            [p], [p], [p]
        if ids is not None:
            marks = ",".join("?" * len(ids))
            fwhere += f" AND content_id IN ({marks})"
            rwhere += (f" AND run_key IN (SELECT run_key FROM resolution WHERE profile=? "
                       f"AND content_id IN ({marks}))")
            where += f" AND r.content_id IN ({marks})"
            args_f, args_r, args = args_f + ids, args_r + [p] + ids, args + ids
        self.db.execute(
            f"INSERT INTO {q(name)} SELECT r.content_id, r.variant, r.rel_path, r.run_key, "
            f"r.exposure_key, COALESCE(r.headers, 1), r.present{sel}\nFROM resolution r "
            f"LEFT JOIN (SELECT content_id{piv} FROM condition WHERE {fwhere} AND qualifier='' "
            "AND hdu_index=-1 GROUP BY content_id) a ON a.content_id=r.content_id "
            f"LEFT JOIN (SELECT run_key, variant{piv} FROM run_condition WHERE {rwhere} "
            "AND qualifier='' GROUP BY run_key, variant) b ON b.run_key=r.run_key "
            f"AND b.variant=COALESCE(r.variant, '') WHERE {where}",
            names + args_f + names + args_r + args)

    # -- pivots of qualified concepts -------------------------------------------------------

    def _create_pivot(self, name: str, p: str, kind: str, spec: dict) -> None:
        typ = SQLTYPE[spec["type"]]
        cols = ", ".join(f"{q(col)} {typ}" for _, col in spec["columns"])
        files = q(table_name(p, "files"))
        self.db.execute(f"CREATE TABLE {q(name)} ({_doc(name, p, kind)}content_id TEXT PRIMARY KEY "
                        f"REFERENCES {files}(content_id), {cols})")

    def _fill_pivot(self, name, p, kind, concept, spec, ids) -> None:
        v = _value(spec["type"])
        sel = "".join(f", MAX(CASE WHEN qualifier=? THEN {v} END)" for _ in spec["columns"])
        args = [qual for qual, _ in spec["columns"]] + [p, concept]
        where = "profile=? AND concept=?"
        if ids is not None:
            where += f" AND content_id IN ({','.join('?' * len(ids))})"
            args += ids
        self.db.execute(f"INSERT INTO {q(name)} SELECT content_id{sel} FROM condition_all "
                        f"WHERE {where} GROUP BY content_id", args)

    # -- aggregates -------------------------------------------------------------------------

    def _create_agg(self, name: str, p: str, kind: str, spec: list) -> None:
        cols = "".join(f", {q(c)} {typ}" for c, typ, _ in spec)
        if kind == "exposures":
            runs = q(table_name(p, "runs"))
            head = (f"run_key TEXT NOT NULL REFERENCES {runs}(run_key), "
                    "exposure_key TEXT NOT NULL, variant TEXT, n_files INTEGER, "
                    "n_with_headers INTEGER, n_present INTEGER")
            pk = ", PRIMARY KEY (run_key, exposure_key)"
        else:
            head = ("run_key TEXT PRIMARY KEY, variant TEXT, n_files INTEGER, "
                    "n_with_headers INTEGER, n_present INTEGER, n_exposures INTEGER")
            pk = ""
        self.db.execute(f"CREATE TABLE {q(name)} ({_doc(name, p, kind)}{head}{cols}{pk})")

    def _fill_agg(self, name, p, kind, concept, spec, runs) -> None:
        files = table_name(p, "files")
        sel = "".join(f", {expr}" for _, _, expr in spec)
        where, args = "", []
        if runs is not None:
            where, args = f" WHERE run_key IN ({','.join('?' * len(runs))})", list(runs)
        if kind == "exposures":
            head = ("run_key, exposure_key, MIN(variant), COUNT(*), SUM(has_headers), "
                    "SUM(content_present)")
            group = "run_key, exposure_key"
        else:
            head = ("run_key, MIN(variant), COUNT(*), SUM(has_headers), SUM(content_present), "
                    "COUNT(DISTINCT exposure_key)")
            group = "run_key"
        self.db.execute(f"INSERT INTO {q(name)} SELECT {head}{sel} FROM {q(files)}{where} "
                        f"GROUP BY {group}", args)


def _doc(name: str, p: str, kind: str) -> str:
    """A comment opening the CREATE statement: SQLite keeps it in sqlite_master, so a tool that
    reads only the schema (e.g. an MCP schema tool) is pointed at the documentation."""
    what = {"files": "one row per file", "exposures": "one row per exposure",
            "runs": "one row per test run", "pivot": "one column per qualifier"}.get(kind, kind)
    return (f"\n    -- {kind} table of profile {p}: {what}. Columns, meanings and units:\n"
            f"    -- SELECT * FROM catalog_guide WHERE table_name = '{name}'\n    ")


def _columns(qualifiers: list[str]) -> list[list[str]]:
    """[qualifier, column name] pairs. SQLite column names ignore case, so qualifiers differing
    only in case (or naming content_id) get a numeric suffix."""
    used, out = {"content_id"}, []
    for qual in qualifiers:
        col, n = qual or "_", 2
        while col.lower() in used:
            col, n = f"{qual}_{n}", n + 1
        used.add(col.lower())
        out.append([qual, col])
    return out


def _aggregates(plain: list[tuple[str, str]], st: TableStats, p: str) -> list[list[str]]:
    """[column, SQL type, aggregate expression] per aggregate column of the files columns."""
    out, used = [], {"run_key", "exposure_key", "variant", "n_files", "n_with_headers",
                     "n_present", "n_exposures"}
    for c, t in plain:
        if t == "str":
            cols = [(c, "TEXT", f"CASE WHEN COUNT(DISTINCT {q(c)})=1 THEN MIN({q(c)}) END"),
                    (c + "_n", "INTEGER", f"COUNT(DISTINCT {q(c)})")]
        else:
            cols = [(c + "_min", SQLTYPE[t], f"MIN({q(c)})"),
                    (c + "_max", SQLTYPE[t], f"MAX({q(c)})")]
        for col, typ, expr in cols:
            if col.lower() in used:
                st.warnings.append(f"{p}: aggregate column {col!r} clashes with another; "
                                   "left out of the exposure and run tables")
                continue
            used.add(col.lower())
            out.append([col, typ, expr])
    return out
