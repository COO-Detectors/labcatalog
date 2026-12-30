"""Sidecars: files next to the data that describe it (run plans, logs, configs). Which files they
are, their format and what their keys mean are instrument knowledge: a profile declares them,

    sidecars:
      - {name: run_plan, rel_path: run_plan.yml, parser: yaml, scope: run}
      - {name: frame_log, rel_path: "{stem}.json", parser: json, scope: file}

and maps values out of them with the `sidecar:` concept source. Everything a parser returns is
kept by default; `drop: [key.path, ...]` (dotted, `*` = any key or index at that level) removes
expensive parts (e.g. a file manifest the scan already has), and `drop: all` keeps no data: the
sidecar is still hashed, catalogued and linked. The core only offers:

- scopes (joins): `run` = `rel_path` relative to the file's test run directory (profile
  grouping), shared by every file of the run; `file` = `rel_path` is a template over the file's
  fields plus `{stem}` and `{name}` (its filename without / with extension), relative to the
  file's directory. Time-window joins (time series, e.g. monochromator logs) are not built.
- parsers, from the plugin registry: the core registers `yaml`, `json` and `text` (a list of
  lines); a plugin adds instrument formats with `registry.add_parser(name, fn)`, where
  fn(data: bytes, rel_path: str) returns plain JSON-able data.

`extract` reads each declared sidecar once per content (hashed; stored parsed in the raw DB keyed
by content and form = parser plus drop list) and links it to its targets (run_key or file
content_id) in the catalog. Parsed data no link refers to any more is pruned.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import warnings
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import yaml

from .backends.base import Backend, Entry
from .identity import is_provisional, make_id

if TYPE_CHECKING:
    from .config import Profile, ProfileSet
    from .model import PathRow
    from .plugins import PluginRegistry
    from .store import Catalog, RawHeaderStore

SCOPES = ("run", "file")
Parser = Callable[[bytes, str], Any]


# -- core parsers ---------------------------------------------------------------------------

class _PlainLoader(yaml.SafeLoader):
    """SafeLoader that reads any tag it does not know (e.g. `!!python/tuple` from yaml.dump) as
    the plain data under it: sequence -> list, mapping -> dict, scalar -> str. Never constructs
    objects."""


def _plain(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    assert isinstance(node, yaml.ScalarNode)   # the only other kind of node
    return loader.construct_scalar(node)


_PlainLoader.add_multi_constructor("", _plain)


def parse_yaml(data: bytes, rel_path: str) -> Any:
    return yaml.load(data.decode("utf-8"), Loader=_PlainLoader)  # noqa: S506 (safe subclass)


def parse_json(data: bytes, rel_path: str) -> Any:
    return json.loads(data.decode("utf-8"))


def parse_text(data: bytes, rel_path: str) -> Any:
    return data.decode("utf-8", errors="replace").splitlines()


CORE_PARSERS: dict[str, Parser] = {"yaml": parse_yaml, "json": parse_json, "text": parse_text}


# -- declarations ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SidecarSpec:
    name: str
    rel_path: str
    parser: str
    scope: str
    drop: tuple[str, ...] = ()        # dotted key paths removed after parsing
    drop_all: bool = False            # keep no data, only the link

    @property
    def form(self) -> str:
        """How the parsed data is stored: the parser, plus the drop list if any. Two declarations
        of one file with the same form share the stored data; a changed drop list re-parses."""
        if self.drop_all:
            return f"{self.parser}~all"
        if not self.drop:
            return self.parser
        h = hashlib.sha1(json.dumps(sorted(self.drop)).encode()).hexdigest()[:8]
        return f"{self.parser}~{h}"

    def dropped(self, path: str | Iterable[str]) -> bool:
        """True if the data at a key path is not kept (under a dropped path)."""
        if self.drop_all:
            return True
        parts = path.split(".") if isinstance(path, str) else list(path)
        return any(len(d) <= len(parts) and all(x in ("*", y) for x, y in zip(d, parts, strict=False))
                   for d in (dp.split(".") for dp in self.drop))

    @classmethod
    def from_dict(cls, profile: str, d: Mapping[str, Any]) -> SidecarSpec:
        where = f"profile {profile}: sidecar {d.get('name')!r}"
        needed = ("name", "rel_path") if d.get("drop") == "all" else ("name", "rel_path", "parser")
        missing = [k for k in needed if not d.get(k)]
        if missing:
            raise ValueError(f"{where}: needs {', '.join(missing)}")
        scope = d.get("scope", "run")
        if scope not in SCOPES:
            raise ValueError(f"{where}: scope must be one of {SCOPES}, not {scope!r}")
        unknown = set(d) - {"name", "rel_path", "parser", "scope", "drop"}
        if unknown:
            raise ValueError(f"{where}: unknown option(s) {sorted(unknown)}")
        drop = d.get("drop") or ()
        if drop == "all":
            return cls(str(d["name"]), str(d["rel_path"]), str(d.get("parser") or "none"), scope,
                       (), True)          # nothing is parsed, so no parser is needed
        if isinstance(drop, str) or not all(isinstance(x, str) and x and "" not in x.split(".")
                                            for x in drop):
            raise ValueError(f"{where}: drop must be `all` or a list of dotted key paths")
        return cls(str(d["name"]), str(d["rel_path"]), str(d["parser"]), scope,
                   tuple(dict.fromkeys(drop)))

    def target_path(self, fields: Mapping[str, Any] | None, rel_path: str,
                    run_key: str) -> str | None:
        """Repo-relative path of this sidecar for a file; None if a template field is missing."""
        if self.scope == "run":
            return self.rel_path if run_key == "." else f"{run_key}/{self.rel_path}"
        directory, _, name = rel_path.rpartition("/")
        try:
            rel = self.rel_path.format(**{**(fields or {}), "name": name,
                                          "stem": name.rsplit(".", 1)[0]})
        except (KeyError, IndexError):
            return None
        return posixpath.join(directory, rel) if directory else rel


def sidecar_specs(prof: Profile, fields: Mapping[str, Any] | None) -> list[SidecarSpec]:
    """The sidecars a profile (variant) declares; names must be unique."""
    specs = [SidecarSpec.from_dict(prof.name, d)
             for d in (prof.effective(dict(fields) if fields else None).get("sidecars") or [])]
    names = [s.name for s in specs]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"profile {prof.name}: sidecar name(s) declared twice: {dup}")
    return specs


# -- the extract pass -----------------------------------------------------------------------

@dataclass
class SidecarStats:
    declared: int = 0      # distinct (sidecar file, form) the profiled files call for
    parsed: int = 0        # (re)stored this pass (drop: all counts, with no data)
    skipped_done: int = 0
    absent: int = 0        # declared but not in the source (or content not present)
    errors: int = 0        # parser failed; recorded in the raw DB
    linked: int = 0        # (profile, sidecar, target) links written
    unlinked: int = 0      # links of this source not written again (run or file gone), deleted
    stored_bytes: int = 0  # parsed JSON written this pass, after drops
    pruned: int = 0        # stored forms no link refers to any more, deleted

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


class SidecarReader:
    def __init__(self, catalog: Catalog, raw: RawHeaderStore, profiles: ProfileSet,
                 plugins: PluginRegistry):
        self.catalog, self.raw, self.profiles, self.plugins = catalog, raw, profiles, plugins
        self._warned: set[str] = set()

    def _warn(self, msg: str) -> None:
        if msg not in self._warned:
            self._warned.add(msg)
            warnings.warn(msg, stacklevel=3)

    def run(self, backend: Backend, force: bool = False) -> SidecarStats:
        st = SidecarStats()
        rows = self.catalog.paths(backend.id)
        by_path: dict[str, PathRow] = {r.rel_path: r for r in rows}
        # sidecar path -> form -> (spec, [(profile, name, scope, target)])
        wanted: dict[str, dict[str, tuple[SidecarSpec, list[tuple[str, str, str, str]]]]] = {}
        specs_of: dict[tuple[str, str | None], list[SidecarSpec]] = {}
        for r in rows:
            if not r.profile or r.profile not in self.profiles:
                continue
            prof = self.profiles[r.profile]
            k = (r.profile, prof.variant(r.fields))
            if k not in specs_of:
                specs_of[k] = sidecar_specs(prof, r.fields)
            if not specs_of[k]:
                continue
            run_key, _ = prof.group_keys(r.fields, r.rel_path)
            for s in specs_of[k]:
                if s.scope == "file" and r.content_id is None:
                    continue  # not hashed yet: linked on a later extract
                path = s.target_path(r.fields, r.rel_path, run_key)
                if path is None:
                    continue
                target = r.content_id if s.scope == "file" and r.content_id else run_key
                entry = wanted.setdefault(path, {}).setdefault(s.form, (s, []))
                entry[1].append((r.profile, s.name, s.scope, target))
        out = []
        for path in sorted(wanted):
            content = _Content(backend, by_path.get(path), path, self.catalog)
            for form, (spec, links) in wanted[path].items():
                st.declared += 1
                cid, tag = self._read(content, spec, force, st)
                if cid is not None and tag is not None:
                    out += [(p, name, scope, target, path, cid, form, tag)
                            for p, name, scope, target in dict.fromkeys(links)]
        st.linked = len(out)
        st.unlinked = self.catalog.set_sidecar_links(backend.id, out)
        st.pruned = self.raw.prune_sidecars(self.catalog.sidecar_forms())
        self.raw.commit()
        self.catalog.commit()
        return st

    def _read(self, content: _Content, spec: SidecarSpec, force: bool,
              st: SidecarStats) -> tuple[str | None, str | None]:
        """(content_id, parser tag) of the stored sidecar form, or (None, None) if absent, no
        parser or a parse error. A form already stored for the content (same parser version) is
        not re-read."""
        path, form = content.path, spec.form
        if spec.drop_all:
            tag = "none"      # nothing parsed: no parser needed
        else:
            if spec.parser not in self.plugins.parsers:
                self._warn(f"no plugin provides sidecar parser {spec.parser!r}; {path} skipped")
                return None, None
            tag = "{}:{}".format(*self.plugins.parser_version(spec.parser))
        if content.row is None:
            st.absent += 1
            return None, None
        known = content.row.content_id
        if not force and known and self.raw.sidecar_tag(known, form) == tag:
            st.skipped_done += 1
            return known, tag
        content.load()
        cid, data = content.cid, content.data
        if cid is None or data is None:
            st.absent += 1
            return None, None
        if not force and self.raw.sidecar_tag(cid, form) == tag:
            st.skipped_done += 1
            return cid, tag
        dj = err = None
        if not spec.drop_all:
            try:
                parsed = self.plugins.parsers[spec.parser](data, path)
                for d in spec.drop:
                    drop_path(parsed, d)
                dj = json.dumps(parsed, default=str, separators=(",", ":"))
            except Exception as e:  # recorded; never stops the pass
                err = f"{type(e).__name__}: {e}"
                st.errors += 1
        self.raw.store_sidecar(cid, form, tag, dj, err)
        st.parsed += err is None
        st.stored_bytes += len(dj or "")
        return (cid, tag) if err is None else (None, None)


class _Content:
    """A sidecar file's bytes and content_id, read at most once for all forms declared on it."""

    def __init__(self, backend: Backend, row: PathRow | None, path: str, catalog: Catalog):
        self.backend, self.row, self.path, self.catalog = backend, row, path, catalog
        self.data: bytes | None = None
        self.cid: str | None = None
        self._tried = False

    def load(self) -> bool:
        row = self.row
        if row is None:
            return False
        if not self._tried:
            self._tried = True
            try:
                with self.backend.open(self.path) as f:
                    self.data = f.read()
            except OSError:  # FileNotFoundError: annex content not present; others: unreadable
                return False
            entry = Entry(self.path, row.size, row.mtime)
            cid = self.backend.content_id(entry)
            self.cid = cid if cid and not is_provisional(cid) \
                else make_id(hashlib.sha256(self.data).hexdigest())
            if self.cid != row.content_id:
                self.catalog.record_content(self.backend.id, self.path, self.cid,
                                            len(self.data), None, self.backend.key_id(entry))
        return self.data is not None


def drop_path(data: Any, path: str) -> None:
    """Remove the value(s) at a dotted key path in place (`*` = every key or index at that level;
    integer keys match their string form). Paths that are not there are ignored."""
    def go(node: Any, parts: list[str]) -> None:
        head, rest = parts[0], parts[1:]
        if isinstance(node, dict):
            keys = list(node) if head == "*" else [k for k in node if str(k) == head]
            for k in keys:
                if rest:
                    go(node[k], rest)
                else:
                    del node[k]
        elif isinstance(node, list):
            if head == "*":
                idx = list(range(len(node)))
            elif head.lstrip("-").isdigit() and -len(node) <= int(head) < len(node):
                idx = [int(head) % len(node)]
            else:
                idx = []
            for i in sorted(idx, reverse=True):
                if rest:
                    go(node[i], rest)
                else:
                    del node[i]
    go(data, path.split("."))


def lookup(data: Any, path: str | Iterable[str]) -> Any:
    """Value at a dotted key path in parsed sidecar data (`a.b.0`: an integer indexes a list).
    Raises KeyError when a step is missing."""
    parts = path.split(".") if isinstance(path, str) else list(path)
    for p in parts:
        if isinstance(data, Mapping):
            if p in data:
                data = data[p]
            elif p.lstrip("-").isdigit() and int(p) in data:  # YAML integer keys
                data = data[int(p)]
            else:
                raise KeyError(p)
        elif isinstance(data, list) and p.lstrip("-").isdigit():
            try:
                data = data[int(p)]
            except IndexError:
                raise KeyError(p) from None
        else:
            raise KeyError(p)
    return data
