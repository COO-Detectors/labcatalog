"""The `resolve` stage: fill concepts for every profiled file from its raw headers, declared
tables, path fields and sidecars, as its profile's `concepts:` (variant merged) says.

A file whose content was not extracted (annex content not fetched, or not read yet) is resolved
too, from what needs no headers: path fields and sidecars (found by location, e.g. the run's
metadata file). Its header concepts stay empty, it is marked `headers = 0`, and it is resolved
again once extracted. Files without a content_id (not hashed yet) are left out: rows are keyed
by content_id.

Results go to the catalog's `condition` long table; `file_concepts` is regenerated as a wide view
of the core concepts, and the per-profile tables (concepts/tables.py) are brought up to date. A
file is re-resolved only when its mapping hash changes (profile mapping, vocabulary entries used,
plugin versions), when a sidecar it reads changes (content or parser version), or with force.
Resolutions whose content no path binds to the profile any more (gone from every source, or now
under another profile), whose profile is gone, or whose variant maps no concepts are removed, with
their rows in the generated tables; its grouping keys (run, exposure) are recomputed every run from
its path fields, so a changed `grouping:` regroups files without re-reading them.
"""
from __future__ import annotations

import hashlib
import json
import warnings
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from ..config import Profile, ProfileSet
from ..model import UNPROFILED, FileRecord
from ..plugins import PluginRegistry
from ..sidecars import SidecarSpec, sidecar_specs
from ..sidecars import lookup as sidecar_lookup
from ..store import Catalog, RawHeaderStore
from .overrides import Override, compile_overrides, merged
from .sources import FILE_LEVEL, ConceptMapping, FileView, MappingError
from .tables import ConceptTables, TableStats
from .vocabulary import Concept, Vocabulary

VERSION = "resolve-1"
BATCH = 200


class ResolveWatcher:
    """Told what the resolver does, for progress displays; this one shows nothing."""

    def step(self, what: str) -> None:
        """A part of the work begins, e.g. "building dtu_v0__files"."""

    def files(self, n: int, total: int) -> None:
        """n of the total files to resolve are done (told after every batch, and at 0)."""


@dataclass
class ResolveStats:
    files: int = 0
    resolved: int = 0
    skipped_done: int = 0
    values: int = 0
    missing: Counter = field(default_factory=Counter)   # concept -> files without a value
    bad: Counter = field(default_factory=Counter)       # concept -> files with an unusable value
    bad_examples: dict[str, str] = field(default_factory=dict)
    headerless: int = 0                                  # files resolved without headers
    regrouped: int = 0                                   # files whose run/exposure key changed
    removed: int = 0                                     # stale resolutions deleted
    presence_changed: int = 0                            # files fetched or dropped since
    warnings: list[str] = field(default_factory=list)
    tables: TableStats = field(default_factory=TableStats)

    def as_dict(self) -> dict[str, int]:
        return {"files": self.files, "resolved": self.resolved,
                "skipped_done": self.skipped_done, "headerless": self.headerless,
                "regrouped": self.regrouped,
                "removed": self.removed, "presence_changed": self.presence_changed,
                "values": self.values}


@dataclass
class Plan:
    """A profile variant's compiled concept mappings, in dependency order."""
    profile: str
    variant: str | None
    vocabulary: Vocabulary
    mappings: dict[str, ConceptMapping]
    hash: str
    plugins: dict[str, str]
    sidecars: frozenset[str] = frozenset()   # sidecar names the mappings read
    presence: dict[str, SidecarSpec] = field(default_factory=dict)  # `present:` sidecars
    overrides: tuple[Override, ...] = ()
    values: dict[str, dict[str, str | None]] = field(default_factory=dict)  # profile's extra
    run_level: frozenset[str] = frozenset()  # concepts stored once per run (run_condition)
    _by_run: dict[str, tuple[Override, ...]] = field(default_factory=dict, repr=False)

    def overrides_for(self, run_key: str) -> tuple[Override, ...]:
        if run_key not in self._by_run:
            self._by_run[run_key] = tuple(o for o in self.overrides if o.matches(run_key))
        return self._by_run[run_key]

    @property
    def concepts(self) -> list[str]:
        """Concepts this plan gives values for: mapped, then set only by overrides."""
        extra = [c for o in self.overrides for c, _ in o.values if c not in self.mappings]
        return list(self.mappings) + list(dict.fromkeys(extra))

    def file_hash(self, links: Mapping[str, tuple[str, str, str]],
                  present: Mapping[str, bool] | None = None,
                  overrides: tuple[Override, ...] = ()) -> str:
        """The mapping hash, plus the content, form and parser tag of each sidecar read, the
        presence of each sidecar a `present:` source asks about, and the overrides matching the
        file's run (if any)."""
        if not self.sidecars and not present and not overrides:
            return self.hash
        used = sorted((n, *links[n]) for n in self.sidecars if n in links)
        extra = [sorted((present or {}).items()), [o.key() for o in overrides]]
        if extra == [[], []]:
            return hashlib.sha1(json.dumps([self.hash, used]).encode()).hexdigest()[:16]
        return hashlib.sha1(json.dumps([self.hash, used, *extra], default=str)
                            .encode()).hexdigest()[:16]


class Resolver:
    def __init__(self, catalog: Catalog, raw: RawHeaderStore, profiles: ProfileSet,
                 plugins: PluginRegistry, vocabulary: Vocabulary):
        self.catalog, self.raw, self.profiles = catalog, raw, profiles
        self.plugins, self.vocabulary = plugins, vocabulary
        self._plans: dict[tuple[str, str | None], Plan | None] = {}
        self._warned: set[str] = set()
        self._sidecar_cache: dict[tuple[str, str], Any] = {}

    # -- planning ---------------------------------------------------------------------------

    def plan(self, prof: Profile, fields: Mapping[str, Any] | None) -> Plan | None:
        """None when the profile (variant) maps no concepts."""
        variant = prof.variant(fields)
        k = (prof.name, variant)
        if k not in self._plans:
            self._plans[k] = self._compile(prof, variant, fields,
                                           prof.effective(fields).get("concepts"))
        return self._plans[k]

    def _compile(self, prof: Profile, variant: str | None, fields: Mapping[str, Any] | None,
                 spec: Mapping | None) -> Plan | None:
        spec = {n: m for n, m in (spec or {}).items() if m is not None}  # null unmaps (variants)
        where = f"profile {prof.name}" + (f"[{variant}]" if variant else "")
        ov_spec = prof.effective(fields).get("overrides")
        if not spec:
            if ov_spec:
                self._warn(f"{where}: `overrides` ignored: the profile maps no concepts")
            return None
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
        try:
            declared = {sc.name: sc for sc in sidecar_specs(prof, fields)}
        except ValueError as e:
            raise MappingError(str(e)) from None
        plugins, sidecars, presence = {}, set(), {}
        for top in mappings.values():
            for cm in top.sources():
                if cm.kind == "plugin":
                    if cm.fn is None:
                        self._warn(f"{where}: no plugin provides {cm.arg!r}; "
                                   f"{cm.concept.name} is left unset")
                    else:
                        owner, version = self.plugins.function_version(cm.arg)
                        plugins[owner] = version
                elif cm.kind == "sidecar":
                    if str(cm.arg) not in declared:
                        raise MappingError(f"{where}: {cm.concept.name} reads sidecar "
                                           f"{cm.arg!r}, which the profile does not declare "
                                           f"(`sidecars:`)")
                    if declared[str(cm.arg)].dropped(cm.path):
                        raise MappingError(f"{where}: {cm.concept.name} reads "
                                           f"{'.'.join(cm.path)} of sidecar {cm.arg!r}, which "
                                           "its `drop:` does not keep")
                    sidecars.add(str(cm.arg))
                elif cm.kind == "present":
                    if str(cm.arg) not in declared:
                        raise MappingError(f"{where}: {cm.concept.name} asks whether sidecar "
                                           f"{cm.arg!r} is present, which the profile does not "
                                           "declare (`sidecars:`)")
                    presence[str(cm.arg)] = declared[str(cm.arg)]
        overrides = compile_overrides(where, ov_spec, vocab)
        # stored once per run: mappings reading only run-scope inputs (run sidecars, directory
        # fields), in dependency order, and concepts set only by overrides
        run_sc = {n for n, sc in declared.items() if sc.scope == "run"}
        run_level: set[str] = set()
        for n in order:
            if mappings[n].run_level(run_sc, run_level, prof.directory_fields):
                run_level.add(n)
        run_level |= {c for o in overrides for c, _ in o.values if c not in mappings}
        # `values:` documents values; it does not change any (left out of the hash)
        hashed = {n: {k: v for k, v in m.items() if k != "values"} for n, m in spec.items()}
        h = hashlib.sha1(json.dumps({
            "resolver": VERSION, "mappings": hashed, "plugins": plugins,
            "concepts": {n: vocab[n].as_dict() for n in mappings},
            "run_level": sorted(run_level),
        }, sort_keys=True, default=str).encode()).hexdigest()[:16]
        values = {n: m.known_values for n, m in mappings.items() if m.known_values}
        return Plan(prof.name, variant, vocab, {n: mappings[n] for n in order}, h, plugins,
                    frozenset(sidecars), presence, overrides, values=values,
                    run_level=frozenset(run_level))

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
            force: bool = False, watcher: ResolveWatcher | None = None) -> ResolveStats:
        st, watch = ResolveStats(), watcher or ResolveWatcher()
        watch.step("finding files whose rules or inputs changed")
        generated = ConceptTables(self.catalog)
        rebuild = generated.begin(profile) & set(self.profiles)
        if force:
            rebuild |= set(self.profiles)
        prev = self.catalog.resolutions()
        links = self.catalog.sidecar_links()
        extracted = self.raw.extracted()
        files = [f for f in self.catalog.files(profile, source_id)
                 if f.profile != UNPROFILED and f.profile in self.profiles]
        todo: list[tuple[FileRecord, Plan, tuple[str, str, str], dict[str, tuple[str, str, str]],
                         str, bool, dict[str, bool]]] = []
        touched: dict[str, set[str]] = defaultdict(set)   # profile -> content_ids
        runs: dict[str, set[str]] = defaultdict(set)      # profile -> run_keys
        scope: set[str] = set()
        unmapped: set[tuple[str, str]] = set()            # files whose variant maps nothing
        paths: set[str] | None = None                     # every scanned rel_path, if needed
        applied: dict[str, dict[tuple[str, str], tuple[Any, str]]] = defaultdict(dict)
        matched: dict[str, set[str]] = defaultdict(set)   # profile -> override run keys used
        seen_runs: dict[str, set[str]] = defaultdict(set)  # profile -> run keys of the files
        moved: set[tuple[str, str, str, str]] = set()      # run-level rows to copy to a new run
        for f in files:
            prof = self.profiles[f.profile]
            plan = self.plan(prof, f.fields)
            if plan is None:
                unmapped.add((f.content_id, f.profile))
                continue
            st.files += 1
            has = f.content_id in extracted
            st.headerless += not has
            scope.add(f.profile)
            keys = (f.rel_path, *prof.group_keys(f.fields, f.rel_path))
            sc = {**links.get((f.profile, keys[1]), {}), **links.get((f.profile, f.content_id), {})}
            present: dict[str, bool] = {}
            if plan.presence:
                if paths is None:
                    paths = self.catalog.rel_paths()
                for n, spec in plan.presence.items():
                    target = spec.target_path(f.fields, f.rel_path, keys[1])
                    present[n] = target is not None and target in paths
            seen_runs[f.profile].add(keys[1])
            ovs = plan.overrides_for(keys[1])
            for o in ovs:
                matched[f.profile].update(p for p in o.runs if fnmatchcase(keys[1], p))
            for c, vw in merged(ovs).items():
                applied[f.profile][(keys[1], c)] = vw
            fhash = plan.file_hash(sc, present, ovs) + ("" if has else "~paths")
            old_hash, old_keys = prev.get((f.content_id, f.profile), (None, (None, None, None)))
            if old_keys != keys:
                if old_keys[1] is not None:
                    runs[f.profile].add(old_keys[1])
                runs[f.profile].add(keys[1])
                touched[f.profile].add(f.content_id)
            if not force and old_hash == fhash:
                st.skipped_done += 1
                if old_keys != keys:
                    self.catalog.set_group_keys(f.content_id, f.profile, keys)
                    st.regrouped += 1
                    if plan.run_level and old_keys[1] is not None and old_keys[1] != keys[1]:
                        # same inputs (same hash): the run-level values move with the file
                        moved.add((f.profile, old_keys[1], keys[1], plan.variant or ""))
                continue
            touched[f.profile].add(f.content_id)
            runs[f.profile].add(keys[1])
            todo.append((f, plan, keys, sc, fhash, has, present))
        self.catalog.copy_run_conditions(moved)
        live = self.catalog.profiled_contents()
        stale = [k for k in prev if k not in live or k[1] not in self.profiles or k in unmapped]
        if stale:
            self.catalog.delete_resolutions(stale)
            st.removed = len(stale)
            for cid, p in stale:
                if p in self.profiles:
                    scope.add(p)
                    touched[p].add(cid)
                    if prev[(cid, p)][1][1] is not None:
                        runs[p].add(prev[(cid, p)][1][1])
        if not force:
            scope |= rebuild
        for p in sorted(scope):
            self._store_profile_concepts(self.profiles[p])
        watch.files(0, len(todo))
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            cids = sorted({t[0].content_id for t in batch if t[5]})
            hdus, tables = defaultdict(list), defaultdict(list)
            for cid, h in self.raw.hdus(cids):
                hdus[cid].append(h)
            for cid, t in self.raw.tables(cids):
                tables[cid].append(t)
            quals: set[tuple[str, str, str]] = set()   # (profile, concept, qualifier)
            run_rows: dict[tuple[str, str, str], list] = {}
            for f, plan, keys, sc, fhash, has, present in batch:
                data = {n: self._sidecar(*sc[n][:2]) for n in plan.sidecars if n in sc}
                vals = self.resolve_file(plan, FileView(f.fields, hdus[f.content_id],
                                                        tables[f.content_id], data, present),
                                         st, headers=has,
                                         overrides=plan.overrides_for(keys[1]))
                per_run = plan.run_level if keys[1] is not None else frozenset()
                if per_run:
                    run_rows[(f.profile, keys[1], plan.variant or "")] = \
                        [v for v in vals if v[0] in per_run]
                self.catalog.store_conditions(f.content_id, f.profile, plan.variant, fhash,
                                              plan.plugins, [v for v in vals if v[0] not in per_run],
                                              keys, headers=has, n_values=len(vals))
                quals.update((f.profile, c, qual) for c, qual, _, _ in vals if qual)
                st.resolved += 1
                st.values += len(vals)
            self.catalog.store_run_conditions(run_rows)
            self.catalog.add_qualifiers(quals)
            self.catalog.commit()
            watch.files(min(i + BATCH, len(todo)), len(todo))
        watch.step("comparing which files are here")
        # presence (annex get/drop + rescan) changes no values, only the generated tables; after
        # storing, so new resolution rows (present NULL) get theirs too
        now_present, was_present = self.catalog.presence(), self.catalog.resolved_presence()
        changed = []
        for (cid, p), was in was_present.items():
            if p not in self.profiles or (profile and p != profile):
                continue
            now = now_present.get(cid)
            if now != was:
                changed.append((now, cid, p))
        if changed:
            self.catalog.set_presence(changed)
            for _now, cid, p in changed:
                scope.add(p)
                touched[p].add(cid)
                run = prev.get((cid, p), (None, (None, None, None)))[1][1]
                if run is not None:
                    runs[p].add(run)
            st.presence_changed = len(changed)
        self.catalog.prune_run_conditions()   # runs (or run variants) no file resolves into
        self._store_vocabulary()
        self.catalog.build_concept_view()
        for p in sorted(scope):
            self._update_run_pages(self.profiles[p])
            # one source only: the other sources' runs were not looked at
            self.catalog.set_run_overrides(p, [(rk, c, v, why) for (rk, c), (v, why)
                                               in sorted(applied[p].items())],
                                           None if source_id is None else seen_runs[p])
            if source_id is None:
                self._warn_unmatched(self.profiles[p], matched[p])
        st.tables = generated.update(
            scope, touched, runs, full=rebuild, tell=watch.step,
            indexes={p: (self.profiles[p].get("browse") or {}).get("indexes") for p in scope})
        for p in sorted(self.catalog.generated_profiles() - set(self.profiles)):
            st.tables.dropped += generated.drop_profile(p)  # the profile is gone
        generated.end()
        self.catalog.commit()
        st.warnings = sorted(self._warned) + st.tables.warnings
        return st

    def _update_run_pages(self, prof: Profile) -> None:
        """Copy the run-level sidecar excerpts the profile shows on run pages (`browse.run_page.
        sidecars: [{sidecar: NAME, path: a.b}]`, path optional) into `run_sidecar`, for every run
        that has the sidecar. Unchanged sidecars (same content and form) are not re-read."""
        wanted = ((prof.get("browse") or {}).get("run_page") or {}).get("sidecars") or []
        specs: dict[str, SidecarSpec] = {}
        for fields in prof.variant_fields():
            for spec in sidecar_specs(prof, fields):
                specs.setdefault(spec.name, spec)
        items = []
        for w in wanted:
            name, path = str(w.get("sidecar", "")), str(w.get("path") or "")
            sc = specs.get(name)
            if sc is None or sc.scope != "run":
                self._warn(f"profile {prof.name}: browse.run_page: {name!r} is not a declared "
                           "run-scope sidecar")
            elif sc.dropped(path) if path else sc.drop_all:
                self._warn(f"profile {prof.name}: browse.run_page: {name} {path or '(whole)'} "
                           "is dropped (`drop:`)")
            else:
                items.append((name, path))
        have = self.catalog.run_sidecars(prof.name)
        links = self.catalog.run_links(prof.name)
        keep = set()
        for (run_key, name), (cid, form) in links.items():
            for n, path in items:
                if n != name:
                    continue
                k = (run_key, name, path)
                keep.add(k)
                if have.get(k) == (cid, form):
                    continue
                data = self._sidecar(cid, form)
                try:
                    value = sidecar_lookup(data, path) if path else data
                except KeyError:
                    value = None
                self.catalog.set_run_sidecar(prof.name, run_key, name, path, cid, form,
                                             None if value is None else
                                             json.dumps(value, default=str))
        for k in set(have) - keep:
            self.catalog.set_run_sidecar(prof.name, *k, None, None, None)

    def _sidecar(self, content_id: str, parser: str) -> Any:
        """Parsed sidecar data, cached: a run's files share one sidecar."""
        k = (content_id, parser)
        if k not in self._sidecar_cache:
            if len(self._sidecar_cache) >= 32:
                self._sidecar_cache.clear()
            self._sidecar_cache[k] = self.raw.sidecar_data(content_id, parser)
        return self._sidecar_cache[k]

    def _store_profile_concepts(self, prof: Profile) -> None:
        """Record every concept the profile maps in any variant (the generated tables' columns):
        vocabulary concepts in vocabulary order, then the profile's own in order of mention."""
        found: dict[str, Concept] = {}
        for fields in prof.variant_fields():
            plan = self.plan(prof, fields)
            if plan is not None:
                for n in plan.concepts:
                    found.setdefault(n, plan.vocabulary[n])
        order = {n: i for i, n in enumerate(self.vocabulary)}
        mention = list(found)
        self.catalog.store_profile_concepts(prof.name, sorted(
            found.values(), key=lambda c: (order.get(c.name, len(order)), mention.index(c.name))))

    def resolve_file(self, plan: Plan, view: FileView, st: ResolveStats | None = None,
                     headers: bool = True, overrides: tuple[Override, ...] = ()
                     ) -> list[tuple[str, str, int, Any]]:
        """(concept, qualifier, hdu_index, value) for one file. headers=False: the file's
        headers were not read, so a concept without a value is not counted as missing.
        overrides: the entries matching the file's run; their values replace the mappings'
        (null clears), before any concept.X that uses them is computed."""
        got: dict[str, list] = {}
        ov = merged(overrides)

        def concept(name: str) -> list:
            return got.get(name, [])

        view.concept = concept
        out: list[tuple[str, str, int, Any]] = []
        for name in [c for c in ov if c not in plan.mappings]:
            got[name] = [("", FILE_LEVEL, ov[name][0])]   # None = cleared: decided empty
            out.extend((name, q, idx, x) for q, idx, x in got[name])
        for name, cm in plan.mappings.items():  # dependency order: concept.X is ready
            if name in ov:
                got[name] = [("", FILE_LEVEL, ov[name][0])]
                out.extend((name, q, idx, x) for q, idx, x in got[name])
                continue
            errors: list[str] = []
            vals = cm.values(view, errors)
            if st is not None:
                if errors:
                    st.bad[name] += 1
                    st.bad_examples.setdefault(name, errors[0])
                elif not vals and cm.available and headers:
                    st.missing[name] += 1
            got[name] = vals
            out.extend((name, q, idx, v) for q, idx, v in vals)
        return out

    def _warn_unmatched(self, prof: Profile, matched: set[str]) -> None:
        """Warn about override run keys that matched no run of the profile (a typo, or a run
        not scanned yet)."""
        for fields in prof.variant_fields():
            plan = self.plan(prof, fields)
            for o in plan.overrides if plan is not None else ():
                for p in o.runs:
                    if p not in matched:
                        self._warn(f"profile {prof.name}: override run key {p!r} matches no "
                                   "run")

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
        rows = {(c.name, v, c.origin): d for c in allc.values() for v, d in c.values}
        for plan in self._plans.values():
            if plan is None:
                continue
            for n, vals in plan.values.items():
                for v, d in vals.items():
                    rows.setdefault((n, v, plan.profile), d)
        self.catalog.store_concept_values([(*k, d) for k, d in sorted(rows.items())])
