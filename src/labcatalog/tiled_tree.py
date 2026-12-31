"""Tiled tree over a labcatalog catalog (spike; optional extra `tiled`).

Datasette is for browsing metadata; this serves pixels to remote scripts. Tiled walks a tree
of adapters; here every node is computed from catalog rows with SQL on demand, so nothing is
listed up front (Tiled's MapAdapter lists all keys at init, which does not scale to millions
of files):

    /<profile>/<dir>/.../<run>/<file name>/<HDU>   runs nested by their directories, below
                                                    the directories all the profile's runs share
    /<profile>/<run key with "/" as "~">/...        the same run by its whole key
    /by_content/<content_id>/<HDU>                  any file by its content_id
    /_unprofiled/<source>/<dir>/.../<file name>/<HDU>   files whose headers were read but that no
                                                    resolve covers (no profile matches them, or
                                                    there is none); only when there are any

Metadata: a run node carries its `<profile>__runs` row, a file node its `<profile>__files`
row (+ rel_path, content_id), an HDU node its header cards (from the raw DB). Image HDUs
(primary, image, tile-compressed) are arrays whose shape and dtype come from the stored cards,
so structure is known for files whose content is not present; reading pixels needs the content
(ContentLocator) and fails with a clear error otherwise. Tables and header-only HDUs are
containers with their header as metadata (table data not served yet).
HDF5 files show their own groups below the file (`<file name>/arrays/Image_0000`), with the root's
attributes at `PRIMARY`; numeric datasets are arrays, others only show their attributes.

Search: on a profile, Eq / Comparison / In over `<profile>__runs` columns gives a flat list of
matching runs (keys = run key below the shared prefix, "/" written as "~"); on a run, over
`<profile>__files` columns, gives its matching files.

Files under `_unprofiled` have no typed values, so there is nothing to search on there; their
headers are on their HDU nodes.

Instrument-free: profile names, columns and run keys all come from the catalog.
"""
from __future__ import annotations

import posixpath
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import numpy as np
from tiled.iterviews import ItemsView, KeysView, ValuesView
from tiled.ndslice import NDSlice
from tiled.queries import Comparison, Eq, In, QueryValueError
from tiled.structures.array import ArrayStructure, BuiltinDtype
from tiled.structures.core import StructureFamily

from .backends.base import Backend
from .locate import ContentLocator, ContentNotAvailable
from .model import UNPROFILED

SEP = "~"            # stands for "/" in flat run keys (search results)
CHUNK_BYTES = 16 << 20
# Files with stored headers that no resolve covers (p: file_path, f: file_content): their profile
# (or none) has no tables. The profile test comes first (CROSS JOIN keeps that order), so files
# with a resolved profile, usually nearly all, cost no look-up in another table.
_BARE = ("FROM file_path p CROSS JOIN file_content f ON f.content_id = p.content_id "
         "WHERE (p.profile IS NULL OR p.profile NOT IN "
         "(SELECT profile FROM generated_table WHERE kind='runs')) "
         "AND f.extracted_at IS NOT NULL AND NOT EXISTS "
         "(SELECT 1 FROM resolution r WHERE r.content_id = f.content_id)")
_DIR = "rtrim(p.rel_path, replace(p.rel_path, '/', ''))"    # "a/b/c.fits" -> "a/b/"
_OPS = {"gt": ">", "ge": ">=", "lt": "<", "le": "<="}


class _DB:
    """One read-only connection shared by the tree's nodes (Tiled calls from threads)."""

    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()

    def rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()):
        r = self.rows(sql, args)
        return r[0] if r else None

    def note_present(self, sources: Iterable[str]) -> None:
        """Fill temp table `here`: the contents one of the sources had at its last scan."""
        ids = tuple(sources)
        with self.lock, self.conn:      # commits: an open transaction would hide later changes
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS here"
                              "(content_id TEXT PRIMARY KEY) WITHOUT ROWID")
            self.conn.execute("DELETE FROM temp.here")
            self.conn.execute(
                "INSERT OR IGNORE INTO temp.here SELECT content_id FROM file_path WHERE present = 1 "
                f"AND content_id IS NOT NULL AND source_id IN ({','.join('?' * len(ids))})", ids)

    def columns(self, table: str) -> list[str]:
        return [r["name"] for r in self.rows(f'PRAGMA table_info("{table}")')]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _clean(row: Mapping | None) -> dict:
    return {k: row[k] for k in row.keys() if row[k] is not None} if row else {}


class _Container(Mapping):
    """Lazy container: subclasses give _count(), _keys(offset, limit), _get(key)."""

    structure_family = StructureFamily.container
    specs: list = []
    sorting = [("_", 1)]

    def metadata(self) -> dict:
        return {}

    def structure(self):
        return None

    def _count(self) -> int:
        raise NotImplementedError

    def _keys(self, offset: int, limit: int) -> list[str]:
        raise NotImplementedError

    def _get(self, key: str) -> Any:
        raise NotImplementedError

    # Mapping protocol, over the lazy methods
    def __len__(self) -> int:
        return self._count()

    def __iter__(self):
        offset = 0
        while True:
            page = self._keys(offset, 500)
            yield from page
            if len(page) < 500:
                return
            offset += 500

    def __getitem__(self, key: str):
        node = self._get(key)
        if node is None:
            raise KeyError(key)
        return node

    def _slice(self, start, stop, direction):
        n = self._count()
        stop = n if stop is None else min(stop, n)
        if direction < 0:  # Tiled asks for the last items as (0, k, -1)
            start, stop = n - stop, n - start
            return list(reversed(self._keys(start, max(stop - start, 0))))
        return self._keys(start, max(stop - start, 0))

    def _keys_slice(self, start, stop, direction, page_size=None):
        return iter(self._slice(start, stop, direction))

    def _items_slice(self, start, stop, direction, page_size=None):
        return ((k, self[k]) for k in self._slice(start, stop, direction))

    def keys(self):
        return KeysView(lambda: len(self), self._keys_slice)

    def values(self):
        return ValuesView(lambda: len(self), self._items_slice)

    def items(self):
        return ItemsView(lambda: len(self), self._items_slice)

    def search(self, query):
        raise QueryValueError(f"{type(query).__name__} search is not supported here")

    def sort(self, sorting):
        """Only the given order (key "_", Tiled's default) is offered."""
        for item in sorting:
            key = item[0] if isinstance(item, (tuple, list)) else item.key
            if key != "_":
                raise NotImplementedError("only the default order is supported")
        return self


def _where(query, columns: list[str]) -> tuple[str, tuple]:
    """SQL condition for a Tiled query on a generated table's columns."""
    key = query.key
    if key not in columns:
        raise QueryValueError(f"unknown column {key!r}")
    if isinstance(query, Eq):
        return f"{_q(key)} = ?", (query.value,)
    if isinstance(query, Comparison):
        return f"{_q(key)} {_OPS[query.operator]} ?", (query.value,)
    if isinstance(query, In):
        vals = tuple(query.value)
        return f"{_q(key)} IN ({','.join('?' * len(vals))})", vals
    raise QueryValueError(f"{type(query).__name__} search is not supported")


# -- root and profiles ------------------------------------------------------------------------

class CatalogTree(_Container):
    def __init__(self, db_path: Path | str, raw_path: Path | str | None = None,
                 backends: Iterable[Backend] = (), present_only: bool = False):
        """backends: the sources whose content can be read here, tried in this order (none:
        metadata and structure only). present_only: list only the files these sources had at
        their last scan, and the runs and directories holding them; a direct link to another
        file (by_content) or run (whole run key) still answers."""
        self.db = _DB(db_path)
        self.raw = _DB(raw_path) if raw_path else None
        backends = list(backends)
        self.locator = ContentLocator(self.db.rows, backends) if backends else None
        self.present_only = present_only
        if present_only and not backends:
            raise ValueError("listing only present files needs the sources to look in")
        if present_only and "present" not in self.db.columns("file_path"):
            raise ValueError("this catalog does not record which files are present "
                             "(packaged with --no-presence)")
        self._version = None
        self._nodes: dict[str, ProfileNode] = {}
        self._refresh()

    def _refresh(self) -> None:
        """Reload profiles (and drop cached run keys) when another connection, e.g. a
        resolve, has changed the catalog since the last request."""
        v = self.db.one("PRAGMA data_version")[0]
        if v != self._version:
            self._version, self._nodes = v, {}
            self.profiles = [r["profile"] for r in self.db.rows(
                "SELECT profile FROM generated_table WHERE kind='runs' ORDER BY profile")]
            self._bare: dict[str, list[str]] | None = None
            self.n_contents: int | None = None      # see ContentIndex
            if self.present_only and self.locator:
                self.db.note_present(self.locator.backends)

    def listed(self, column: str = "content_id") -> str:
        """SQL condition for the contents to list."""
        return f"{column} IN (SELECT content_id FROM temp.here)" if self.present_only else "1"

    def _node(self, profile: str) -> ProfileNode:
        if profile not in self._nodes:
            self._nodes[profile] = ProfileNode(self, profile)
        return self._nodes[profile]

    def _names(self) -> list[str]:
        self._refresh()
        profiles = [p for p in self.profiles if not self.present_only or self._node(p).run_keys]
        return profiles + ["by_content"] + [UNPROFILED] * bool(self.bare)

    @property
    def bare(self) -> dict[str, list[str]]:
        """Source -> the directories holding files no resolve covers. Looked up when first
        needed after a change, as it passes over every file."""
        if self._bare is None:
            out: dict[str, list[str]] = {}
            for r in self.db.rows(
                    f"SELECT DISTINCT p.source_id AS s, {_DIR} AS d {_BARE} "
                    f"AND {self.listed('p.content_id')} ORDER BY 1, 2"):
                out.setdefault(r["s"], []).append(r["d"])
            self._bare = out
        return self._bare

    def metadata(self):
        return {"catalog": "labcatalog", "profiles": self.profiles}

    def _count(self):
        return len(self._names())

    def _keys(self, offset, limit):
        return self._names()[offset:offset + limit]

    def _get(self, key):
        self._refresh()
        if key == "by_content":
            return ContentIndex(self)
        if key == UNPROFILED and self.bare:
            return BareSources(self)
        if key in self.profiles:
            return self._node(key)
        return None

    # used by file nodes
    def file_row(self, profile: str, where: str, args: tuple):
        return self.db.one(f"SELECT * FROM {_q(profile + '__files')} WHERE {where}", args)


class ProfileNode(_Container):
    def __init__(self, tree: CatalogTree, profile: str):
        self.tree, self.profile = tree, profile
        self.runs_table, self.files_table = profile + "__runs", profile + "__files"
        keys = [r["run_key"] for r in tree.db.rows(
            f"SELECT run_key FROM {_q(self.runs_table)} ORDER BY run_key")]
        self.run_set = set(keys)
        self.prefix = _common_dir(keys)            # of all runs: paths do not depend on presence
        if tree.present_only:
            here = {r[0] for r in tree.db.rows(f"SELECT DISTINCT run_key FROM {_q(self.files_table)} "
                                               f"WHERE {tree.listed()}")}
            keys = [k for k in keys if k in here]
        self.run_keys = keys                       # the runs to list
        self._children: dict[str, list[str]] = {}  # directory -> next segments

    def children(self, prefix: str) -> list[str]:
        if prefix not in self._children:
            n = len(prefix)
            seen: dict[str, None] = {}   # an ordered set
            for k in self.run_keys:
                if k.startswith(prefix) and len(k) > n:
                    seen.setdefault(k[n:].split("/", 1)[0], None)
            self._children[prefix] = list(seen)
        return self._children[prefix]

    def metadata(self):
        return {"profile": self.profile, "run_prefix": self.prefix, "n_runs": len(self.run_keys)}

    def _dir(self) -> DirNode:
        return DirNode(self, self.prefix)

    def _count(self):
        return self._dir()._count()

    def _keys(self, offset, limit):
        return self._dir()._keys(offset, limit)

    def _get(self, key):
        if SEP in key:  # a run key, "/" as "~": below the prefix (search results) or whole
            rel = key.replace(SEP, "/")  # (links from elsewhere, e.g. Datasette)
            for full in (self.prefix + rel, rel):
                if full in self.run_set:
                    return RunNode(self, full)
            return None
        return self._dir()._get(key)

    def search(self, query):
        where, args = _where(query, self.tree.db.columns(self.runs_table))
        if self.tree.present_only:
            where += (f" AND run_key IN (SELECT run_key FROM {_q(self.files_table)} "
                      f"WHERE {self.tree.listed()})")
        return RunSearch(self, [where], list(args))

    def run_node(self, run_key: str) -> RunNode:
        return RunNode(self, run_key)


def _common_dir(keys: list[str]) -> str:
    """Directories every key shares ("" or ending in "/"); each run keeps its own name."""
    if not keys:
        return ""
    lo, hi = min(keys), max(keys)
    i = 0
    while i < min(len(lo), len(hi)) and lo[i] == hi[i]:
        i += 1
    common = lo[:i]
    cut = common.rfind("/") + 1
    if len(keys) == 1:  # a lone run keeps its own directory name
        cut = keys[0].rstrip("/").rfind("/") + 1
    return common[:cut]


class DirNode(_Container):
    """Runs below a directory prefix: next path segments, each a run or a deeper directory."""

    def __init__(self, prof: ProfileNode, prefix: str):
        self.prof, self.prefix = prof, prefix

    def metadata(self):
        return {"directory": self.prefix}

    def _children(self) -> list[str]:
        return self.prof.children(self.prefix)

    def _count(self):
        return len(self._children())

    def _keys(self, offset, limit):
        return self._children()[offset:offset + limit]

    def _get(self, key):
        if "/" in key or key not in self._children():
            return None
        full = self.prefix + key
        if full in self.prof.run_set:
            return RunNode(self.prof, full)
        return DirNode(self.prof, full + "/")


class RunSearch(_Container):
    """Runs of a profile matching search conditions; keys are run keys below the prefix."""

    def __init__(self, prof: ProfileNode, where: list[str], args: list):
        self.prof, self.where, self.args = prof, where, args

    def _sql(self, what: str, tail: str = "") -> tuple[str, tuple]:
        return (f"SELECT {what} FROM {_q(self.prof.runs_table)} WHERE "
                + " AND ".join(self.where) + tail, tuple(self.args))

    def _count(self):
        return self.prof.tree.db.one(*self._sql("COUNT(*)"))[0]

    def _keys(self, offset, limit):
        sql, args = self._sql("run_key", " ORDER BY run_key LIMIT ? OFFSET ?")
        n = len(self.prof.prefix)
        return [r["run_key"][n:].replace("/", SEP)
                for r in self.prof.tree.db.rows(sql, args + (limit, offset))]

    def _get(self, key):
        full = self.prof.prefix + key.replace(SEP, "/")
        sql, args = self._sql("1", " AND run_key = ?")
        if self.prof.tree.db.one(sql, args + (full,)) is None:
            return None
        return RunNode(self.prof, full)

    def search(self, query):
        where, args = _where(query, self.prof.tree.db.columns(self.prof.runs_table))
        return RunSearch(self.prof, self.where + [where], self.args + list(args))


class RunNode(_Container):
    """Files of one run, keyed by file name (a run is one directory)."""

    def __init__(self, prof: ProfileNode, run_key: str, where=(), args=()):
        self.prof, self.run_key = prof, run_key
        self.where, self.args = list(where), list(args)

    def metadata(self):
        row = self.prof.tree.db.one(
            f"SELECT * FROM {_q(self.prof.runs_table)} WHERE run_key = ?", (self.run_key,))
        return _clean(row)

    def _sql(self, what: str, tail: str = "") -> tuple[str, tuple]:
        cond = " AND ".join(["run_key = ?"] + self.where)
        return (f"SELECT {what} FROM {_q(self.prof.files_table)} WHERE {cond}{tail}",
                (self.run_key, *self.args))

    def _count(self):
        return self.prof.tree.db.one(*self._sql("COUNT(*)", f" AND {self.prof.tree.listed()}"))[0]

    def _keys(self, offset, limit):
        sql, args = self._sql("rel_path", f" AND {self.prof.tree.listed()} "
                                          "ORDER BY rel_path LIMIT ? OFFSET ?")
        return [posixpath.basename(r["rel_path"])
                for r in self.prof.tree.db.rows(sql, args + (limit, offset))]

    def _get(self, key):
        rel = posixpath.join(self.run_key, key)
        sql, args = self._sql("*", " AND rel_path = ?")
        row = self.prof.tree.db.one(sql, args + (rel,))
        return FileNode(self.prof.tree, row) if row else None

    def search(self, query):
        where, args = _where(query, self.prof.tree.db.columns(self.prof.files_table))
        return RunNode(self.prof, self.run_key, self.where + [where], self.args + list(args))


class BareSources(_Container):
    """The sources with files no resolve covers."""

    def __init__(self, tree: CatalogTree):
        self.tree = tree

    def metadata(self):
        return {"description": "files without a profile, by source and directory"}

    def _count(self):
        return len(self.tree.bare)

    def _keys(self, offset, limit):
        return list(self.tree.bare)[offset:offset + limit]

    def _get(self, key):
        return BareDir(self.tree, key, "") if key in self.tree.bare else None


class BareDir(_Container):
    """A directory of a source: its subdirectories, then its files, that no resolve covers."""

    def __init__(self, tree: CatalogTree, source: str, prefix: str):
        self.tree, self.source, self.prefix = tree, source, prefix     # "" or ending in "/"
        self._listed = f" AND {tree.listed('p.content_id')}"
        n = len(prefix)
        self.dirs = list(dict.fromkeys(d[n:].split("/", 1)[0] for d in tree.bare.get(source, [])
                                       if d.startswith(prefix) and len(d) > n))

    def metadata(self):
        return {"source": self.source, "directory": self.prefix}

    def _files(self, what: str, tail: str = "", args: tuple = ()) -> list[sqlite3.Row]:
        # the range uses the (source_id, rel_path) index; the directory test drops deeper files
        return self.tree.db.rows(
            f"SELECT {what} {_BARE} AND p.source_id = ? AND p.rel_path >= ? AND p.rel_path < ? "
            f"AND {_DIR} = ?{tail}",
            (self.source, self.prefix, self.prefix + "\U0010ffff", self.prefix, *args))

    def _count(self):
        return len(self.dirs) + self._files("COUNT(*)", self._listed)[0][0]

    def _keys(self, offset, limit):
        out = self.dirs[offset:offset + limit]
        if len(out) < limit:
            rows = self._files("p.rel_path", f"{self._listed} ORDER BY p.rel_path LIMIT ? OFFSET ?",
                               (limit - len(out), max(offset - len(self.dirs), 0)))
            out += [posixpath.basename(r["rel_path"]) for r in rows]
        return out

    def _get(self, key):
        if "/" in key:
            return None
        if key in self.dirs:
            return BareDir(self.tree, self.source, f"{self.prefix}{key}/")
        row = self._files("p.content_id, p.source_id, p.rel_path, p.size", " AND p.rel_path = ?",
                          (self.prefix + key,))
        return FileNode(self.tree, row[0]) if row else None


class ContentIndex(_Container):
    """Every file with a resolution or stored headers, by content_id (look-up by key; listing
    pages through them). Listed as `<file name>~<content_id>`, since a key is all that Tiled's web
    pages show of an entry; the content_id alone is a key too, and the one to use in links."""

    def __init__(self, tree: CatalogTree):
        self.tree = tree

    def metadata(self):
        return {"description": "files by content_id; listed as <file name>~<content_id>, "
                               "and the content_id alone works as a key"}

    def _ids(self) -> str:
        ids = f"SELECT content_id FROM resolution WHERE {self.tree.listed()}"
        if self.tree.bare:
            return f"{ids} UNION SELECT p.content_id {_BARE} AND {self.tree.listed('p.content_id')}"
        return ids.replace("SELECT", "SELECT DISTINCT", 1)

    def _count(self):
        """Exact, and kept until the catalog changes: Tiled asks whenever the node is opened, and
        ends its listing at the count (so not Tiled's quicker lbound_len, a lower bound)."""
        if self.tree.n_contents is None:
            self.tree.n_contents = self.tree.db.one(f"SELECT COUNT(*) FROM ({self._ids()})")[0]
        return self.tree.n_contents

    def _keys(self, offset, limit):
        return [posixpath.basename(r["path"] or "") + SEP + r["content_id"] for r in self.tree.db.rows(
            "SELECT content_id, (SELECT rel_path FROM file_path p WHERE p.content_id = i.content_id "
            "ORDER BY source_id, rel_path LIMIT 1) AS path FROM "
            f"({self._ids()} ORDER BY content_id LIMIT ? OFFSET ?) i", (limit, offset))]

    def _get(self, key):
        key = key.rsplit(SEP, 1)[-1]  # content_ids have no "~", file names may
        if key.startswith("annex:"):  # a provisional ID hashed since: its sha256 ID
            a = self.tree.db.one("SELECT content_id FROM content_alias WHERE alias = ?", (key,))
            key = a["content_id"] if a else key
        r = self.tree.db.one("SELECT profile FROM resolution WHERE content_id = ? "
                             "ORDER BY profile LIMIT 1", (key,))
        if r is None:
            row = self.tree.db.one("SELECT p.content_id, p.source_id, p.rel_path, p.size "
                                   f"{_BARE} AND p.content_id = ? ORDER BY 2, 3", (key,))
            return FileNode(self.tree, row) if row else None
        if r["profile"] not in self.tree.profiles:
            return None
        row = self.tree.file_row(r["profile"], "content_id = ?", (key,))
        return FileNode(self.tree, row) if row else None


# -- files and HDUs ---------------------------------------------------------------------------

class FileNode(_Container):
    """One file: its HDUs, keyed by EXTNAME (or hdu<index> when missing or repeated); of an HDF5
    file its top-level groups and datasets, and PRIMARY for the root's attributes."""

    def __init__(self, tree: CatalogTree, row: sqlite3.Row):
        self.tree, self.row = tree, row
        self.content_id = row["content_id"]
        self._hdus: dict[str, tuple] | None = None
        self.nested = False                     # HDF5: HDU names are paths; set by hdus()

    def metadata(self):
        md = _clean(self.row)
        if self.tree.locator is not None:
            md["content_present"] = self.tree.locator.available(self.content_id)
        return md

    def hdus(self) -> dict[str, tuple]:
        if self._hdus is None:
            rows = [] if self.tree.raw is None else self.tree.raw.rows(
                "SELECT hdu_index, kind, extname, cards_json FROM hdu WHERE content_id = ? "
                "ORDER BY hdu_index", (self.content_id,))
            names = [r["extname"] for r in rows]
            out: dict[str, tuple] = {}
            for r in rows:
                name = r["extname"] or ("PRIMARY" if r["hdu_index"] == 0 else None)
                if not name:
                    name = f"hdu{r['hdu_index']}"
                elif names.count(r["extname"]) > 1 or name in out:
                    name = f"{name}-{r['hdu_index']}"  # e.g. one table set per amplifier
                out[name] = (r["hdu_index"], r["kind"], r["cards_json"], r["extname"])
            self.nested = bool(rows) and rows[0]["kind"] == "group"
            self._hdus = out
        return self._hdus

    def members(self, prefix: str = "") -> list[str]:
        """Names directly below an HDF5 group ("" or a path ending in "/"), or all HDUs."""
        names = self.hdus()
        if not self.nested:
            return list(names)
        n = len(prefix)
        return list(dict.fromkeys(k[n:].split("/", 1)[0] for k in names if k.startswith(prefix)))

    def node(self, path: str):
        """The HDU of that name, or the HDF5 group or dataset at that path."""
        h = self.hdus().get(path)
        if h is None:                           # an HDF5 group without attributes has no row
            return H5Group(self, path, {}) if self.nested and self.members(path + "/") else None
        index, kind, cards_json, extname = h
        header = _header(cards_json)
        if kind == "group" and index:
            return H5Group(self, path, header)
        if kind == "dataset":
            struct = _dataset_structure(header)
            return H5Array(self, index, header, *struct, extname) if struct \
                else HeaderNode(header, kind)
        struct = _image_structure(kind, header)
        if struct is not None:
            return HduArray(self, index, header, *struct)
        return HeaderNode(header, kind)

    def _count(self):
        return len(self.members())

    def _keys(self, offset, limit):
        return self.members()[offset:offset + limit]

    def _get(self, key):
        return self.node(key) if key in self.members() else None


class H5Group(_Container):
    """A group inside an HDF5 file, with its attributes as header."""

    def __init__(self, file: FileNode, path: str, header: dict):
        self.file, self.path, self.header = file, path, header

    def metadata(self):
        return {"kind": "group", "header": self.header}

    def _count(self):
        return len(self.file.members(self.path + "/"))

    def _keys(self, offset, limit):
        return self.file.members(self.path + "/")[offset:offset + limit]

    def _get(self, key):
        if key not in self.file.members(self.path + "/"):
            return None
        return self.file.node(f"{self.path}/{key}")


def _header(cards_json: str) -> dict[str, Any]:
    import json
    out: dict[str, Any] = {}
    for kw, vtype, value, _comment in json.loads(cards_json):
        if vtype in ("commentary", "unparsed") or not kw:
            continue
        if vtype == "complex":
            value = str(value)
        out.setdefault(kw, value)  # first wins on duplicated cards
    return out


def _image_structure(kind: str, h: dict) -> tuple[tuple[int, ...], np.dtype] | None:
    """(numpy shape, dtype as astropy returns the scaled data) from the header, or None when
    the HDU has no image data."""
    if kind == "compimage" and "ZNAXIS" in h:  # raw table header (extract stores the image one)
        naxis, bitpix, ax = h.get("ZNAXIS"), h.get("ZBITPIX"), "ZNAXIS"
    elif kind in ("primary", "image", "compimage"):
        naxis, bitpix, ax = h.get("NAXIS"), h.get("BITPIX"), "NAXIS"
    else:
        return None
    if not isinstance(naxis, int) or naxis == 0 or not isinstance(bitpix, int):
        return None
    shape = tuple(int(h.get(f"{ax}{i}", 0)) for i in range(naxis, 0, -1))
    if 0 in shape:
        return None
    bzero, bscale = h.get("BZERO", 0) or 0, h.get("BSCALE", 1) or 1
    unsigned = {16: 2 ** 15, 32: 2 ** 31, 64: 2 ** 63}
    if bitpix < 0:
        dt = np.dtype(f"float{-bitpix}")
    elif bscale == 1 and bzero == 0:
        dt = np.dtype("uint8" if bitpix == 8 else f"int{bitpix}")
    elif bscale == 1 and bitpix in unsigned and bzero == unsigned[bitpix]:
        dt = np.dtype(f"uint{bitpix}")
    elif bscale == 1 and bitpix == 8 and bzero == -128:
        dt = np.dtype("int8")
    else:
        dt = np.dtype("float32" if bitpix in (8, 16) else "float64")
    return shape, dt


def _dataset_structure(h: dict) -> tuple[tuple[int, ...], np.dtype] | None:
    """(shape, dtype) of an HDF5 dataset from the reader's pseudo-cards, or None when it is not
    a numeric array (text, compound, scalar, empty)."""
    try:
        shape = tuple(int(n) for n in str(h["_shape"]).split("x"))
        dt = np.dtype(h["_dtype"])
    except (KeyError, TypeError, ValueError, SyntaxError):
        return None
    return (shape, dt) if dt.kind in "biufc" and 0 not in shape else None


class HeaderNode(_Container):
    """An HDU without served data (header-only, or a table): header as metadata."""

    def __init__(self, header: dict, kind: str):
        self.header, self.kind = header, kind

    def metadata(self):
        return {"kind": self.kind, "header": self.header}

    def _count(self):
        return 0

    def _keys(self, offset, limit):
        return []

    def _get(self, key):
        return None


def _read_section(section, sl: tuple, shape):
    """section[sl], but a step along the last axis is applied after reading the pixels between:
    astropy reads an uncompressed image pixel by pixel for it (seconds instead of ms). Steps on
    the other axes stay: they skip whole rows."""
    last = sl[-1]
    whole = Ellipsis in sl or len(sl) == len(shape)         # else sl[-1] is not the last axis
    if not (whole and isinstance(last, slice) and last.step not in (None, 1)):
        return section[sl]
    wanted = range(*last.indices(shape[-1]))
    if not wanted:
        return section[(*sl[:-1], slice(0, 0))]
    if wanted.step > 0:                                     # to the row's end when it can: one read
        box = slice(wanted[0], min(shape[-1], wanted[-1] + wanted.step))
    else:
        box = slice(wanted[-1], wanted[0] + 1)
    return section[(*sl[:-1], box)][..., ::wanted.step]


def _read_dataset(dataset, sl: tuple):
    """dataset[sl] with backward steps, which h5py refuses: read forwards, then flipped."""
    if Ellipsis in sl:
        i = sl.index(Ellipsis)
        sl = (*sl[:i], *[slice(None)] * (dataset.ndim - len(sl) + 1), *sl[i + 1:])
    ask: list = []
    flip = []                                               # one per axis left in the result
    for s, n in zip(sl, dataset.shape, strict=False):
        back = isinstance(s, slice) and s.step is not None and s.step < 0
        if back:
            r = range(*s.indices(n))
            s = slice(r[-1], r[0] + 1, -r.step) if r else slice(0, 0)
        ask.append(s)
        if isinstance(s, slice):
            flip.append(slice(None, None, -1 if back else None))
    return dataset[tuple(ask)][tuple(flip)]


class HduArray:
    """An image HDU read lazily from the file (astropy section: only the slice requested)."""

    structure_family = StructureFamily.array
    specs: list = []

    def __init__(self, file: FileNode, index: int, header: dict, shape, dtype):
        self.file, self.index, self.header = file, index, header
        rows = max(1, CHUNK_BYTES // max(1, dtype.itemsize * int(np.prod(shape[1:]) or 1)))
        chunks = [tuple(_split(shape[0], rows))] + [(n,) for n in shape[1:]]
        self._structure = ArrayStructure(data_type=BuiltinDtype.from_numpy_dtype(dtype),
                                         chunks=tuple(chunks), shape=tuple(shape))
        self.dtype = dtype

    def metadata(self):
        return {"hdu_index": self.index, "header": self.header}

    def structure(self):
        return self._structure

    def _path(self) -> Path:
        """The file to read; a 404 the client can act on (e.g. git annex get) otherwise."""
        from fastapi import HTTPException
        loc = self.file.tree.locator
        try:
            if loc is None:
                raise ContentNotAvailable(self.file.content_id, [])
            return loc.path(self.file.content_id)
        except ContentNotAvailable as e:
            where = f" (listed at {e.locations[0].source_id}:{e.locations[0].rel_path})" \
                if e.locations else " (this server reads no sources)"
            raise HTTPException(status_code=404,
                                detail=f"content not present on this server{where}") from e

    def read(self, slice: NDSlice = NDSlice(...)):
        sl = tuple(slice) if slice else (Ellipsis,)
        return np.asarray(self._pixels(self._path(), sl), dtype=self.dtype)

    def _pixels(self, path: Path, sl: tuple):
        from astropy.io import fits
        with fits.open(path, memmap=False, lazy_load_hdus=True) as hdul:
            return _read_section(hdul[self.index].section, sl, self._structure.shape)

    def read_block(self, block, slice: NDSlice = NDSlice(...)):
        bounds = block.slice_from_chunks(self._structure.chunks)
        arr = self.read(NDSlice(*bounds))
        return arr[tuple(slice)] if slice else arr


class H5Array(HduArray):
    """A numeric HDF5 dataset; h5py reads only the storage chunks the slice touches."""

    def __init__(self, file: FileNode, index: int, header: dict, shape, dtype, path: str):
        super().__init__(file, index, header, shape, dtype)
        self.path = path

    def _pixels(self, path: Path, sl: tuple):
        import h5py
        with h5py.File(path, "r", locking=False) as h5:     # read-only disks refuse locks
            return _read_dataset(h5[self.path], sl)


def from_config(db: str, raw_db: str | None = None, sources: str | None = None,
                source: str | None = None, root: str | None = None,
                present_only: bool = False) -> CatalogTree:
    """The tree for a Tiled config file, so any of Tiled's authentication set-ups (OIDC,
    LDAP, PAM, ... with per-user API keys) can serve it:

        trees:
          - path: /
            tree: labcatalog.tiled_tree:from_config
            args: {db: /data/opmd.db, raw_db: /data/opmd_raw.db, sources: /data/sources.yml}

    sources: a sources.yml (with source: only that id) or root: one directory, zero-config:
    the content readable on this machine. Neither: metadata and array structure only.
    present_only: list only files present here at the last scan (see CatalogTree)."""
    from .config import SourceConfig
    from .plugins import PluginRegistry

    if root:
        srcs = [SourceConfig.zero_config(Path(root), source)]
    elif sources:
        srcs = SourceConfig.load_file(sources, only=source)
    else:
        srcs = []
    reg = PluginRegistry.default()
    return CatalogTree(db, raw_db, [reg.backend(s) for s in srcs], present_only)


def serve(db_path, raw_path=None, backends=(), *, host="127.0.0.1", port=8000,
          public=False, api_key=None, present_only=False) -> None:
    """Run a Tiled server over the catalog. Without public, clients need the API key
    (given, else $TILED_SINGLE_USER_API_KEY, else one is generated and printed)."""
    import uvicorn
    from tiled.config import Authentication
    from tiled.server.app import build_app, print_server_info
    from tiled.server.settings import UVICORN_DEFAULTS, get_settings

    if not public and api_key is None:
        api_key = get_settings().single_user_api_key
    if api_key is not None and not api_key.isalnum():
        raise ValueError("the API key must be alphanumeric (e.g. openssl rand -hex 32)")
    app = build_app(CatalogTree(db_path, raw_path, backends, present_only),
                    Authentication(allow_anonymous_access=public, single_user_api_key=api_key))
    print_server_info(app, host=host, port=port, include_api_key=False)
    if not public:  # Tiled's banner shows its settings' key, not necessarily this one
        print(f"    API key: {api_key}\n    e.g. from tiled.client import from_uri; "
              f"c = from_uri('http://{host}:{port}', api_key='...')\n")
    uvicorn.run(app, host=host, port=port, **UVICORN_DEFAULTS)


def _split(n: int, size: int) -> list[int]:
    out = [size] * (n // size)
    if n % size:
        out.append(n % size)
    return out or [n]
