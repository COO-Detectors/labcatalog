"""Discovery: build the attribute registry per profile from extracted raw headers. Discovery
proposes; nothing here is used until a person copies it into a real profile."""
from __future__ import annotations

import zlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from ..config import ProfileSet
from ..model import Card, FileRecord, Hdu, TableData
from ..store import Catalog, RawHeaderStore
from .registry import Registry
from .stats import FAMILY, ScopeStats
from .values import natural_key

SAMPLE_FILES = 5_000  # files whose per-file values are kept (relations, aliases)
STREAM_BATCH = 500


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
        for col, v in zip(t.columns, values, strict=False):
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
        del files
        now = datetime.now(UTC).isoformat(timespec="seconds")
        regs = {}
        for (prof, variant), pf in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
            pf.sort(key=lambda f: (f.run, f.content_id))  # the stream must arrive run by run
            reg = self.analyse(prof, pf, self._stream(pf), now)
            reg.variant = variant
            regs[reg.name] = reg
        return regs

    def _stream(self, files: list[FileRecord]) -> Iterator[tuple[str, Hdu]]:
        """(content_id, Hdu) in the files' order: each file's HDUs, then its declared tables'
        rows (as `<EXTNAME>.rows` pseudo-HDUs), together."""
        for i in range(0, len(files), STREAM_BATCH):
            cids = [f.content_id for f in files[i:i + STREAM_BATCH]]
            by_cid: dict[str, list[Hdu]] = defaultdict(list)
            for cid, h in self.raw.hdus(cids):
                by_cid[cid].append(h)
            for cid, t in self.raw.tables(cids):
                by_cid[cid].append(table_rows_hdu(t))
            for cid in cids:
                for h in by_cid.pop(cid, ()):
                    yield cid, h

    def analyse(self, profile: str, files: list[FileRecord],
                hdus: Iterable[tuple[str, Hdu]], generated: str) -> Registry:
        """One pass over `hdus`, which must come grouped by file, with the files grouped by run
        (in `files` order). Per-keyword state is bounded; per-file detail is kept for a
        deterministic sample of at most SAMPLE_FILES files (filename relations, aliases)."""
        by_cid = {f.content_id: f for f in files}
        rate = min(1.0, SAMPLE_FILES / len(files)) if files else 1.0
        sampled = {f.content_id for f in files if in_sample(f.content_id, rate)}
        scopes: dict[tuple[str, str], ScopeStats] = {}
        combos: Counter = Counter()                  # frozenset of scope keys -> files
        sample_scopes: dict[str, frozenset] = {}     # sampled content_id -> its scope keys
        cross_file: dict[tuple, set] = defaultdict(set)  # (family, kw) -> scope pairs differing in a file
        cross_run: dict[tuple, set] = defaultdict(set)   # ... differing between files of one run
        run_first: dict[tuple, dict] = defaultdict(dict)  # (family, kw) -> {scope key: first value}
        done_file: dict[tuple, set] = defaultdict(set)
        done_run: dict[tuple, set] = defaultdict(set)
        state: dict[str, str | None] = {"cid": None, "run": None}
        file_first: dict[tuple, dict] = {}

        def end_file() -> None:
            cid = state["cid"]
            if cid is None:
                return
            keys = frozenset(file_first)
            combos[keys] += 1
            if cid in sampled:
                sample_scopes[cid] = keys
            per_fk: dict[tuple, dict] = defaultdict(dict)
            for key, firsts in file_first.items():
                fam = FAMILY.get(key[0], key[0])
                for kw, v in firsts.items():
                    per_fk[(fam, kw)][key] = v
                    run_first[(fam, kw)].setdefault(key, v)
            for fk, d in per_fk.items():
                if len(d) > 1:
                    _cross(d, cross_file[fk], done_file[fk])

        def end_run() -> None:
            for fk, d in run_first.items():
                if len(d) > 1:
                    _cross(d, cross_run[fk], done_run[fk])
            run_first.clear()

        for cid, hdu in hdus:
            f = by_cid.get(cid)
            if f is None:
                continue
            if cid != state["cid"]:
                end_file()
                if f.run != state["run"]:
                    end_run()
                    state["run"] = f.run
                state["cid"] = cid
                file_first.clear()
            key = ScopeStats.key(hdu)
            if key not in scopes:
                scopes[key] = ScopeStats(kind=hdu.kind)
            firsts = scopes[key].add(hdu, f, cid in sampled)
            seen = file_first.setdefault(key, {})
            for kw, v in firsts.items():
                seen.setdefault(kw, v)
        end_file()
        end_run()

        sample_files = [f for f in files if f.content_id in sample_scopes]
        reports = {}
        for name, keys in self._merge_scopes(scopes).items():
            parts = [scopes[k] for k in keys]
            st = ScopeStats.merged(parts) if len(parts) > 1 else parts[0]
            members = set(keys)
            if len(keys) > 1:  # variation between merged members within one file or one run
                fam = parts[0].family
                for kw, ks in st.keywords.items():
                    if any(a in members and b in members for a, b in cross_file.get((fam, kw), ())):
                        ks.per_hdu = True
                    if any(a in members and b in members for a, b in cross_run.get((fam, kw), ())):
                        ks.per_file = True
            st.n_files = sum(n for ks, n in combos.items() if ks & members)
            st.sample = [f for f in sample_files if sample_scopes[f.content_id] & members]
            reports[name] = st

        field_names = sorted({k for f in files for k in f.fields})
        # the reader versions this profile's files were actually read with
        used = (self.raw.extractors(f.content_id for f in files if f.content_id)
                if self.raw is not None else set())
        return Registry(
            profile=profile, generated=generated,
            extractor="+".join(sorted(used)) or self.extractor, files=len(files),
            runs=len({f.run for f in files}), filename_fields=field_names,
            sample_files=len(sample_files) if len(sample_files) < len(files) else None,
            scopes={name: st.report(field_names, len(files))
                    for name, st in sorted(reports.items(),
                                           key=lambda kv: (kv[0] != "primary", kv[0]))})

    @staticmethod
    def _merge_scopes(scopes: dict[tuple[str, str], ScopeStats]) -> dict[str, list[tuple[str, str]]]:
        """Merge extension scopes of the same family that carry exactly the same keyword set
        (one image HDU per amplifier; tile-compressed and plain images of the same amplifier).
        Merged name: member labels joined by '|', qualified by kind only if names collide."""
        groups: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
        for key, st in scopes.items():
            groups[("primary",) if key[0] == "primary" else st.merge_key()].append(key)
        merged: dict[str, list[tuple[str, str]]] = {}
        for keys in groups.values():
            if keys == [("primary", "primary")]:
                merged["primary"] = keys
                continue
            name = "|".join(sorted({label for _, label in keys}, key=natural_key))
            if name in merged:
                name = f"{name} [{'+'.join(sorted({kind for kind, _ in keys}))}]"
            while name in merged:
                name += "'"
            merged[name] = keys
        return merged


def in_sample(content_id: str, rate: float) -> bool:
    """Deterministic: the same files are sampled in every scope and on every run."""
    return rate >= 1.0 or zlib.crc32(content_id.encode()) / 2**32 < rate


def _cross(firsts: dict, pairs: set, done: set) -> None:
    """Record every pair of scopes whose values differ (firsts: scope key -> value). `done` holds
    scope sets already seen all-different, so per-amplifier keywords (a different value in every
    amp of every file) cost one set lookup per file after the first."""
    members = frozenset(firsts)
    if members in done:
        return
    groups: dict = defaultdict(list)
    for key, v in firsts.items():
        groups[v].append(key)
    if len(groups) < 2:
        return
    gs = list(groups.values())
    if len(gs) == len(firsts):
        done.add(members)
    for i, a in enumerate(gs):
        for b in gs[i + 1:]:
            for x in a:
                for y in b:
                    pairs.add((x, y) if x < y else (y, x))
