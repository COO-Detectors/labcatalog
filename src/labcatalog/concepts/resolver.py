"""The `resolve` stage: fill concepts for every extracted, profiled file from its raw headers,
declared tables and path fields, as its profile's `concepts:` (variant merged) says.

Results go to the catalog's `condition` long table; `file_concepts` is regenerated as a wide view
of the core concepts. A file is re-resolved only when its mapping hash changes (profile mapping,
vocabulary entries used, plugin versions) or with force.
"""
from __future__ import annotations

import hashlib
import json
import warnings
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..config import Profile, ProfileSet
from ..model import UNPROFILED, FileRecord
from ..plugins import PluginRegistry
from ..store import Catalog, RawHeaderStore
from .sources import ConceptMapping, FileView, MappingError
from .vocabulary import Concept, Vocabulary

VERSION = "resolve-1"
BATCH = 200


@dataclass
class ResolveStats:
    files: int = 0
    resolved: int = 0
    skipped_done: int = 0
    values: int = 0
    missing: Counter = field(default_factory=Counter)   # concept -> files without a value
    bad: Counter = field(default_factory=Counter)       # concept -> files with an unusable value
    bad_examples: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, int]:
        return {"files": self.files, "resolved": self.resolved,
                "skipped_done": self.skipped_done, "values": self.values}


@dataclass
class Plan:
    """A profile variant's compiled concept mappings, in dependency order."""
    profile: str
    variant: str | None
    vocabulary: Vocabulary
    mappings: dict[str, ConceptMapping]
    hash: str
    plugins: dict[str, str]


class Resolver:
    def __init__(self, catalog: Catalog, raw: RawHeaderStore, profiles: ProfileSet,
                 plugins: PluginRegistry, vocabulary: Vocabulary):
        self.catalog, self.raw, self.profiles = catalog, raw, profiles
        self.plugins, self.vocabulary = plugins, vocabulary
        self._plans: dict[tuple[str, str | None], Plan | None] = {}
        self._warned: set[str] = set()

    # -- planning ---------------------------------------------------------------------------

    def plan(self, prof: Profile, fields: Mapping[str, Any] | None) -> Plan | None:
        """None when the profile (variant) maps no concepts."""
        variant = prof.variant(fields)
        k = (prof.name, variant)
        if k not in self._plans:
            self._plans[k] = self._compile(prof, variant, prof.effective(fields).get("concepts"))
        return self._plans[k]

    def _compile(self, prof: Profile, variant: str | None, spec: Mapping | None) -> Plan | None:
        spec = {n: m for n, m in (spec or {}).items() if m is not None}  # null unmaps (variants)
        if not spec:
            return None
        where = f"profile {prof.name}" + (f"[{variant}]" if variant else "")
        try:
            vocab = self.vocabulary.with_profile(prof.name, spec)
        except ValueError as e:
            raise MappingError(f"{where}: {e}") from None
        mappings: dict[str, ConceptMapping] = {}
        for name, m in spec.items():
            if name not in vocab:
                raise MappingError(f"{where}: unknown concept {name!r} (not in the vocabulary; "
                                   "give `type:` to define it in the profile)")
            if not isinstance(m, Mapping):
                raise MappingError(f"{where}: {name}: a mapping must be a dict")
            try:
                mappings[name] = ConceptMapping(vocab[name], m, self.plugins.functions)
            except MappingError as e:
                raise MappingError(f"{where}: {e}") from None
        order = self._order(where, mappings)
        plugins = {}
        for cm in mappings.values():
            if cm.kind == "plugin":
                if cm.fn is None:
                    self._warn(f"{where}: no plugin provides {cm.arg!r}; "
                               f"{cm.concept.name} is left unset")
                else:
                    owner, version = self.plugins.function_version(cm.arg)
                    plugins[owner] = version
            elif cm.kind == "sidecar":
                self._warn(f"{where}: sidecar sources are not built yet; "
                           f"{cm.concept.name} is left unset")
        h = hashlib.sha1(json.dumps({
            "resolver": VERSION, "mappings": spec, "plugins": plugins,
            "concepts": {n: vocab[n].as_dict() for n in mappings},
        }, sort_keys=True, default=str).encode()).hexdigest()[:16]
        return Plan(prof.name, variant, vocab, {n: mappings[n] for n in order}, h, plugins)

    @staticmethod
    def _order(where: str, mappings: dict[str, ConceptMapping]) -> list[str]:
        """Concepts in dependency order (expr concept.X first); cycles and unknowns are errors."""
        out: list[str] = []
        state: dict[str, int] = {}

        def visit(n: str, path: tuple) -> None:
            if state.get(n) == 2:
                return
            if state.get(n) == 1:
                raise MappingError(f"{where}: concept cycle {' -> '.join(path + (n,))}")
            if n not in mappings:
                raise MappingError(f"{where}: {path[-1]} uses concept.{n}, which is not mapped")
            state[n] = 1
            for d in sorted(mappings[n].needs):
                visit(d, path + (n,))
            state[n] = 2
            out.append(n)

        for n in mappings:
            visit(n, ())
        return out

    def _warn(self, msg: str) -> None:
        if msg not in self._warned:
            self._warned.add(msg)
            warnings.warn(msg, stacklevel=3)

    # -- running ----------------------------------------------------------------------------

    def run(self, profile: str | None = None, source_id: str | None = None,
            force: bool = False) -> ResolveStats:
        st = ResolveStats()
        done = {} if force else self.catalog.resolutions()
        files = [f for f in self.catalog.files(profile, source_id, only=self.raw.extracted())
                 if f.profile != UNPROFILED and f.profile in self.profiles]
        todo: list[tuple[FileRecord, Plan]] = []
        for f in files:
            plan = self.plan(self.profiles[f.profile], f.fields)
            if plan is None:
                continue
            st.files += 1
            if done.get((f.content_id, f.profile)) == plan.hash:
                st.skipped_done += 1
                continue
            todo.append((f, plan))
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            cids = sorted({f.content_id for f, _ in batch})
            hdus, tables = defaultdict(list), defaultdict(list)
            for cid, h in self.raw.hdus(cids):
                hdus[cid].append(h)
            for cid, t in self.raw.tables(cids):
                tables[cid].append(t)
            for f, plan in batch:
                vals = self.resolve_file(plan, FileView(f.fields, hdus[f.content_id],
                                                        tables[f.content_id]), st)
                self.catalog.store_conditions(f.content_id, f.profile, plan.variant, plan.hash,
                                              plan.plugins, vals)
                st.resolved += 1
                st.values += len(vals)
            self.catalog.commit()
        self._store_vocabulary()
        self.catalog.build_concept_view()
        self.catalog.commit()
        st.warnings = sorted(self._warned)
        return st

    def resolve_file(self, plan: Plan, view: FileView,
                     st: ResolveStats | None = None) -> list[tuple[str, str, int, Any]]:
        """(concept, qualifier, hdu_index, value) for one file."""
        got: dict[str, list] = {}

        def concept(name: str) -> list:
            return got.get(name, [])

        view.concept = concept
        out = []
        for name, cm in plan.mappings.items():  # dependency order: concept.X is ready
            errors: list[str] = []
            vals = cm.values(view, errors)
            if st is not None:
                if errors:
                    st.bad[name] += 1
                    st.bad_examples.setdefault(name, errors[0])
                elif not vals and cm.available:
                    st.missing[name] += 1
            got[name] = vals
            out.extend((name, q, idx, v) for q, idx, v in vals)
        return out

    def _store_vocabulary(self) -> None:
        """Vocabulary plus every concept a resolved profile defined; a name two profiles define
        differently is an error (one catalog DB per instrument keeps this rare)."""
        allc: dict[str, Concept] = dict(self.vocabulary)
        for plan in self._plans.values():
            if plan is None:
                continue
            for n, c in plan.vocabulary.items():
                prev = allc.get(n)
                if prev is not None and prev != c:
                    if prev.origin != "vocabulary" and c.origin != "vocabulary" \
                            and {**prev.as_dict(), "origin": None} == {**c.as_dict(), "origin": None}:
                        continue  # same definition in two profiles (e.g. via extends)
                    raise MappingError(f"concept {n!r} is defined differently by {prev.origin} "
                                       f"and {c.origin}")
                allc[n] = c
        self.catalog.store_vocabulary(allc.values())
