"""Discovery: build the attribute registry per profile from extracted raw headers. Discovery
proposes; nothing here is used until a person copies it into a real profile."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from itertools import chain
from datetime import datetime, timezone

from ..config import ProfileSet
from ..model import Card, FileRecord, Hdu, TableData
from ..store import Catalog, RawHeaderStore
from .registry import Registry
from .stats import ScopeStats
from .values import natural_key


def _vtype(v) -> str:
    if v is None:
        return "undef"
    return {bool: "bool", int: "int", float: "float"}.get(type(v), "str")


def table_rows_hdu(t: TableData) -> Hdu:
    """A table's rows as a pseudo-HDU '<EXTNAME>.rows' so discovery treats each (row key, column)
    like a header card: keyword '<key>.<column>' (row '#<n>' when the key is empty), the row label
    as the card comment. A bias voltage then shows up as e.g. 'XVN1.Vset', per file."""
    cards = []
    for n, row in enumerate(t.rows):
        key, label, values = row[0], row[1], row[2:]
        name = str(key).strip() if key not in (None, "") else f"#{n}"
        for col, v in zip(t.columns, values):
            cards.append(Card(f"{name}.{col}", _vtype(v), v, label or None))
    return Hdu(t.hdu_index, "table_rows", f"{t.extname}.rows", None, cards)


class Discoverer:
    def __init__(self, catalog: Catalog, raw: RawHeaderStore, extractor: str,
                 profiles: ProfileSet | None = None):
        self.catalog, self.raw, self.extractor = catalog, raw, extractor
        self.profiles = profiles if profiles is not None else ProfileSet()

    def run(self, profile: str | None = None, source_id: str | None = None) -> dict[str, Registry]:
        """Registry per profile, and per variant for profiles with `variants:` (keyed
        'profile[variant]'): test types under one profile carry different cards, and one merged
        inventory would blur them. profile=None: every profile present (and _unprofiled)."""
        def group(f: FileRecord) -> tuple[str, str | None]:
            prof = self.profiles.get(f.profile)
            return f.profile, prof.variant(f.fields) if prof else None

        files = self.catalog.files(profile, source_id, only=self.raw.extracted(),
                                   key=lambda f: (*group(f), f.content_id))
        groups: dict[tuple[str, str | None], list[FileRecord]] = defaultdict(list)
        for f in files:
            groups[group(f)].append(f)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        regs = {}
        for (prof, variant), pf in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            cids = [f.content_id for f in pf]
            hdus = chain(self.raw.hdus(cids),
                         ((cid, table_rows_hdu(t)) for cid, t in self.raw.tables(cids)))
            reg = self.analyse(prof, pf, hdus, now)
            reg.variant = variant
            regs[reg.name] = reg
        return regs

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
