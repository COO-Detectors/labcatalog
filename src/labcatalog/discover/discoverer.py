"""Discovery: build the attribute registry per profile from extracted raw headers. Discovery
proposes; nothing here is used until a person copies it into a real profile."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone

from ..model import FileRecord, Hdu
from ..store import Catalog, RawHeaderStore
from .registry import Registry
from .stats import ScopeStats
from .values import natural_key


class Discoverer:
    def __init__(self, catalog: Catalog, raw: RawHeaderStore, extractor: str):
        self.catalog, self.raw, self.extractor = catalog, raw, extractor

    def run(self, profile: str | None = None, source_id: str | None = None) -> dict[str, Registry]:
        """Registry per profile name. profile=None: every profile present (and _unprofiled)."""
        files = self.catalog.files(profile, source_id, only=self.raw.extracted())
        by_prof: dict[str, list[FileRecord]] = defaultdict(list)
        for f in files:
            by_prof[f.profile].append(f)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return {prof: self.analyse(prof, pf, self.raw.hdus([f.content_id for f in pf]), now)
                for prof, pf in sorted(by_prof.items())}

    def analyse(self, profile: str, files: list[FileRecord],
                hdus: Iterable[tuple[str, Hdu]], generated: str) -> Registry:
        by_cid = {f.content_id: f for f in files}
        scopes: dict[tuple[str, str], ScopeStats] = {}
        for cid, hdu in hdus:
            f = by_cid.get(cid)
            if f is None:
                continue
            key = ScopeStats.key(hdu)
            if key not in scopes:
                scopes[key] = ScopeStats(kind=hdu.kind)
            scopes[key].add(hdu, f)

        field_names = sorted({k for f in files for k in f.fields})
        reports = {name: ScopeStats.merged(parts) if len(parts) > 1 else parts[0]
                   for name, parts in self._merge_scopes(scopes).items()}
        return Registry(
            profile=profile, generated=generated, extractor=self.extractor, files=len(files),
            runs=len({f.run for f in files}), filename_fields=field_names,
            scopes={name: st.report(files, field_names, len(files))
                    for name, st in sorted(reports.items(),
                                           key=lambda kv: (kv[0] != "primary", kv[0]))})

    @staticmethod
    def _merge_scopes(scopes: dict[tuple[str, str], ScopeStats]) -> dict[str, list[ScopeStats]]:
        """Merge extension scopes of the same family that carry exactly the same keyword set
        (one image HDU per amplifier; tile-compressed and plain images of the same amplifier).
        Merged name: member labels joined by '|', qualified by kind only if names collide."""
        groups: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
        for key, st in scopes.items():
            groups[("primary",) if key[0] == "primary" else st.merge_key()].append(key)
        merged: dict[str, list[ScopeStats]] = {}
        for keys in groups.values():
            if keys == [("primary", "primary")]:
                merged["primary"] = [scopes[keys[0]]]
                continue
            name = "|".join(sorted({label for _, label in keys}, key=natural_key))
            if name in merged:
                name = f"{name} [{'+'.join(sorted({kind for kind, _ in keys}))}]"
            while name in merged:
                name += "'"
            merged[name] = [scopes[k] for k in keys]
        return merged
