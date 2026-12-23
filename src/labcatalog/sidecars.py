"""Sidecars: files next to the data that describe it (run plans, logs, configs). Which files they
are, their format and what their keys mean are instrument knowledge: a profile declares them,

    sidecars:
      - {name: run_metadata, rel_path: metadata.yml, parser: yaml, scope: run}
      - {name: frame_log, rel_path: "{stem}.json", parser: json, scope: file}

and maps values out of them with the `sidecar:` concept source. The core only offers:

- scopes (joins): `run` = `rel_path` relative to the file's test run directory (profile
  grouping), shared by every file of the run; `file` = `rel_path` is a template over the file's
  fields plus `{stem}` and `{name}` (its filename without / with extension), relative to the
  file's directory. Time-window joins (time series, e.g. monochromator logs) are not built.
- parsers, from the plugin registry: the core registers `yaml`, `json` and `text` (a list of
  lines); a plugin adds instrument formats with `registry.add_parser(name, fn)`, where
  fn(data: bytes, rel_path: str) returns plain JSON-able data.

`extract` reads each declared sidecar once per content (hashed; stored parsed in the raw DB keyed
by content and parser) and links it to its targets (run_key or file content_id) in the catalog.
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
from .identity import make_id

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

    @classmethod
    def from_dict(cls, profile: str, d: Mapping[str, Any]) -> SidecarSpec:
        where = f"profile {profile}: sidecar {d.get('name')!r}"
        missing = [k for k in ("name", "rel_path", "parser") if not d.get(k)]
        if missing:
            raise ValueError(f"{where}: needs {', '.join(missing)}")
        scope = d.get("scope", "run")
        if scope not in SCOPES:
            raise ValueError(f"{where}: scope must be one of {SCOPES}, not {scope!r}")
        unknown = set(d) - {"name", "rel_path", "parser", "scope"}
        if unknown:
            raise ValueError(f"{where}: unknown option(s) {sorted(unknown)}")
        return cls(str(d["name"]), str(d["rel_path"]), str(d["parser"]), scope)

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
    declared: int = 0      # distinct (sidecar file, parser) the profiled files call for
    parsed: int = 0
    skipped_done: int = 0
    absent: int = 0        # declared but not in the source (or content not present)
    errors: int = 0        # parser failed; recorded in the raw DB
    linked: int = 0        # (profile, sidecar, target) links written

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
        # sidecar path -> parser -> [(profile, name, scope, target)]
        wanted: dict[str, dict[str, list[tuple[str, str, str, str]]]] = {}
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
                target = run_key if s.scope == "run" else r.content_id
                wanted.setdefault(path, {}).setdefault(s.parser, []).append(
                    (r.profile, s.name, s.scope, target))
        for path in sorted(wanted):
            for parser_name, links in wanted[path].items():
                st.declared += 1
                cid, version = self._read(backend, by_path.get(path), path, parser_name, force, st)
                for prof_name, name, scope, target in dict.fromkeys(links):
                    self.catalog.set_sidecar_link(prof_name, name, scope, target, path, cid,
                                                  parser_name, version)
                    st.linked += cid is not None
        self.raw.commit()
        self.catalog.commit()
        return st

    def _read(self, backend: Backend, row: PathRow | None, path: str, parser_name: str,
              force: bool, st: SidecarStats) -> tuple[str | None, str | None]:
        """(content_id, parser version) of the parsed sidecar, or (None, None) if absent or no
        parser. Already parsed content (known content_id, same parser version) is not re-read."""
        fn = self.plugins.parsers.get(parser_name)
        if fn is None:
            self._warn(f"no plugin provides sidecar parser {parser_name!r}; {path} skipped")
            return None, None
        owner, version = self.plugins.parser_version(parser_name)
        tag = f"{owner}:{version}"
        if row is None:
            st.absent += 1
            return None, None
        if not force and row.content_id and self.raw.sidecar_tag(row.content_id, parser_name) == tag:
            st.skipped_done += 1
            return row.content_id, tag
        try:
            with backend.open(path) as f:
                data = f.read()
        except OSError:  # FileNotFoundError: annex content not present; others: unreadable
            st.absent += 1
            return None, None
        cid = backend.content_id(Entry(path, row.size, row.mtime)) \
            or make_id(hashlib.sha256(data).hexdigest())
        if cid != row.content_id:
            self.catalog.record_content(backend.id, path, cid, len(data), None)
        if not force and self.raw.sidecar_tag(cid, parser_name) == tag:
            st.skipped_done += 1
            return cid, tag
        try:
            parsed, err = fn(data, path), None
            dj = json.dumps(parsed, default=str, separators=(",", ":"))
        except Exception as e:  # recorded; never stops the pass
            dj, err = None, f"{type(e).__name__}: {e}"
            st.errors += 1
        self.raw.store_sidecar(cid, parser_name, tag, dj, err)
        st.parsed += err is None
        return (cid, tag) if err is None else (None, None)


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
