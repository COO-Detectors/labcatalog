"""Accumulators for discovery: per keyword (KeywordStats) and per HDU scope (ScopeStats).

A scope is where a keyword lives: the primary HDU, or one extension identified by kind and
EXTNAME. Scopes with the same family and keyword set are merged later (one per amplifier ->
'AMPE|AMPF'). Each accumulator renders its own registry entry with `report()`.
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from ..model import FileRecord, Hdu
from .values import DATETIME, classify, guess_unit, infer_type, is_structural, norm, tidy_number

MAX_DISTINCT = 10_000  # stop tracking distinct values beyond this (reported as a lower bound)
FAMILY = {"compimage": "image"}  # same pixels whether or not tile-compressed


class KeywordStats:
    __slots__ = ("classes", "values", "comments", "present", "dup", "conflict", "conflict_ex",
                 "per_file", "per_run", "by_file", "nums", "dt", "overflow")

    def __init__(self):
        self.classes = Counter(); self.values = Counter(); self.comments = Counter()
        self.present = self.dup = self.conflict = 0
        self.conflict_ex = None
        self.per_file = defaultdict(set)   # content_id -> normalised values across HDUs
        self.per_run = defaultdict(set)
        self.by_file = {}                  # content_id -> first normalised value (first HDU)
        self.nums: list[float] = []
        self.dt: list[str] = []
        self.overflow = False

    def add(self, obs: list[tuple], f: FileRecord) -> None:
        """One HDU's occurrences of this keyword: [(vtype, value, comment), ...] (>1 = duplicated)."""
        vtype, value, comment = obs[0]
        self.present += 1
        self.classes[classify(vtype, value)] += 1
        self.comments[comment] += 1
        if len(obs) > 1:
            self.dup += 1
            if len({json.dumps(o[1]) for o in obs}) > 1:
                self.conflict += 1
                self.conflict_ex = self.conflict_ex or [o[1] for o in obs]
        n = norm(value)
        key = json.dumps(value)
        if key in self.values or len(self.values) < MAX_DISTINCT:
            self.values[key] += 1
        else:
            self.overflow = True
        self.per_file[f.content_id].add(n)
        self.per_run[f.run].add(n)
        self.by_file.setdefault(f.content_id, n)
        if isinstance(n, float) and not isinstance(value, bool) and math.isfinite(n):
            self.nums.append(n)
        if isinstance(value, str) and DATETIME.match(value.strip()):
            self.dt.append(value.strip())

    @classmethod
    def merged(cls, parts: list[KeywordStats]) -> KeywordStats:
        if len(parts) == 1:
            return parts[0]
        t = cls()
        for s in parts:
            t.classes += s.classes; t.values += s.values; t.comments += s.comments
            t.present += s.present; t.dup += s.dup; t.conflict += s.conflict
            t.conflict_ex = t.conflict_ex or s.conflict_ex
            for cid, v in s.per_file.items():
                t.per_file[cid] |= v
            for r, v in s.per_run.items():
                t.per_run[r] |= v
            for cid, v in s.by_file.items():
                t.by_file.setdefault(cid, v)
            t.nums += s.nums; t.dt += s.dt; t.overflow |= s.overflow
        return t

    @property
    def varies(self) -> str:
        if len(self.values) == 1:
            return "constant"
        if any(len(v) > 1 for v in self.per_file.values()):
            return "per_hdu"
        if any(len(v) > 1 for v in self.per_run.values()):
            return "per_file"
        return "per_run"

    def relations(self, files: list[FileRecord], field_names: list[str]) -> dict[str, str]:
        """Functional dependencies between this (file-level) keyword and each filename field."""
        rel = {}
        for fn in field_names:
            pairs = [(norm(f.fields[fn]), self.by_file[f.content_id]) for f in files
                     if fn in f.fields and f.content_id in self.by_file]
            if len(pairs) < 2:
                continue
            fvals = {p[0] for p in pairs}; avals = {p[1] for p in pairs}
            # A field that (nearly) identifies the file determines everything: uninformative.
            if len(fvals) < 2 or len(fvals) > 0.5 * len(pairs):
                continue
            if len(avals) == 1:  # keyword varies overall, but not while this field varies
                rel[fn] = "constant_across"
                continue
            f2a, a2f = defaultdict(set), defaultdict(set)
            for fv, av in pairs:
                f2a[fv].add(av); a2f[av].add(fv)
            fd = all(len(v) == 1 for v in f2a.values())
            rd = all(len(v) == 1 for v in a2f.values())
            if fd and all(fv == av for fv, av in pairs):
                rel[fn] = "equals"
            elif fd and rd:
                rel[fn] = "one_to_one"
            elif fd:
                rel[fn] = "determined_by"
            elif rd:
                rel[fn] = "determines"
        return rel

    def fingerprint(self, files: list[FileRecord]) -> str:
        """Per-file value vector; keywords with equal fingerprints carry the same information."""
        return json.dumps([sorted(map(str, self.per_file.get(f.content_id, ()))) for f in files])

    def report(self, kw: str, n_hdus: int, files: list[FileRecord],
               field_names: list[str]) -> dict:
        typ, coerce = infer_type(self.classes)
        varies = self.varies
        e: dict = {"type": typ}
        if coerce:
            e["stored_as"] = "str" if all(c.startswith("str") for c in self.classes) else "mixed"
        unit = guess_unit(kw, self.comments) if typ in ("int", "float") else None
        if unit:
            e["unit_guess"] = unit
        e["presence"] = round(self.present / n_hdus, 4) if n_hdus else 0
        e["cardinality"] = f">{MAX_DISTINCT}" if self.overflow else len(self.values)
        e["varies"] = varies
        if typ in ("int", "float") and self.nums:
            e["min"], e["max"] = tidy_number(min(self.nums)), tidy_number(max(self.nums))
        elif typ == "datetime" and self.dt:
            e["min"], e["max"] = min(self.dt), max(self.dt)
        e["examples"] = [[json.loads(k), n] for k, n in self.values.most_common(5)]
        top_comment = next((c for c, _ in self.comments.most_common() if c), None)
        if top_comment:
            e["comment"] = top_comment
        if self.dup:
            d = {"hdus": self.dup, "conflicting": self.conflict}
            if self.conflict_ex:
                d["example"] = self.conflict_ex[:4]
            e["duplicates"] = d
        if varies in ("per_file", "per_run"):
            rel = self.relations(files, field_names)
            if rel:
                e["filename_relations"] = rel
        return e


@dataclass
class ScopeStats:
    kind: str
    members: Counter = field(default_factory=Counter)   # extname (or #index) -> HDU count
    hdus: int = 0
    files: set = field(default_factory=set)              # content_ids
    shapes: Counter = field(default_factory=Counter)
    columns: Counter = field(default_factory=Counter)        # sorted column names -> HDUs
    column_orders: Counter = field(default_factory=Counter)  # columns as stored -> HDUs
    commentary: int = 0
    keywords: dict[str, KeywordStats] = field(default_factory=lambda: defaultdict(KeywordStats))

    @staticmethod
    def key(hdu: Hdu) -> tuple[str, str]:
        """(kind, label) identifying an unmerged scope."""
        if hdu.index == 0:
            return "primary", "primary"
        return hdu.kind, hdu.extname or f"#{hdu.index}"

    @property
    def family(self) -> str:
        return FAMILY.get(self.kind, self.kind)

    def merge_key(self) -> tuple:
        return self.family, frozenset(self.keywords), frozenset(self.columns)

    def add(self, hdu: Hdu, f: FileRecord) -> None:
        self.members[hdu.extname or f"#{hdu.index}"] += 1
        self.hdus += 1
        self.files.add(f.content_id)
        occ: dict[str, list] = defaultdict(list)
        hdr = {}
        for kw, vtype, value, comment in hdu.cards:
            if vtype == "commentary":
                self.commentary += 1
                continue
            hdr.setdefault(kw, value)
            if is_structural(kw):
                continue
            occ[kw].append((vtype, value, comment))
        if hdu.kind in ("image", "compimage") and "NAXIS1" in hdr:
            self.shapes["x".join(str(hdr.get(f"NAXIS{i}")) for i in (1, 2)
                                 if f"NAXIS{i}" in hdr)] += 1
        if hdu.kind in ("bintable", "table"):
            n_cols = int(hdr.get("TFIELDS", 0) or 0)
            names = [str(hdr.get(f"TTYPE{i}")) for i in range(1, n_cols + 1)]
            # by name: the same columns in another order are the same table (DTU bias vs flat)
            self.columns[tuple(sorted(names, key=str.lower))] += 1
            self.column_orders[tuple(names)] += 1
        for kw, obs in occ.items():
            self.keywords[kw].add(obs, f)

    @classmethod
    def merged(cls, parts: list[ScopeStats]) -> ScopeStats:
        out = cls(kind="+".join(sorted({p.kind for p in parts})))
        names = {kw for p in parts for kw in p.keywords}
        out.keywords = {kw: KeywordStats.merged([p.keywords[kw] for p in parts
                                                 if kw in p.keywords]) for kw in names}
        for p in parts:
            out.members += p.members; out.hdus += p.hdus; out.files |= p.files
            out.shapes += p.shapes; out.columns += p.columns; out.column_orders += p.column_orders; out.commentary += p.commentary
        return out

    def report(self, files: list[FileRecord], field_names: list[str], n_files: int) -> dict:
        in_scope = [f for f in files if f.content_id in self.files]
        rep = {
            "kind": self.kind,
            "members": dict(self.members),
            "hdus": self.hdus,
            "files": len(self.files),
            "presence": round(len(self.files) / n_files, 4) if n_files else 0,
        }
        if self.shapes:
            rep["shapes"] = dict(self.shapes.most_common())
        if self.columns:
            rep["columns"] = [{"names": list(c), "hdus": n} for c, n in self.columns.most_common()]
            if len(self.column_orders) > len(self.columns):
                rep["column_orders"] = len(self.column_orders)  # same names, stored in other orders
        if self.commentary:
            rep["commentary_cards"] = self.commentary

        entries: dict[str, dict] = {}
        fingerprints: dict[str, list[str]] = defaultdict(list)
        for kw in sorted(self.keywords, key=str.lower):
            s = self.keywords[kw]
            e = s.report(kw, self.hdus, in_scope, field_names)
            if e["varies"] != "constant":
                fingerprints[s.fingerprint(in_scope)].append(kw)
            entries[kw] = e
        for group in fingerprints.values():
            if len(group) > 1:
                for kw in group:
                    entries[kw]["same_values_as"] = [k for k in group if k != kw]
        rep["keywords"] = entries
        return rep
