"""Accumulators for discovery: per keyword (KeywordStats) and per HDU scope (ScopeStats).

A scope is where a keyword lives: the primary HDU, or one extension identified by kind and
EXTNAME. Scopes with the same family and keyword set are merged later (one per amplifier ->
'AMP1|AMP2'). Each accumulator renders its own registry entry with `report()`.
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..model import FileRecord, Hdu
from .values import DATETIME, classify, guess_unit, infer_type, is_structural, norm, tidy_number

MAX_DISTINCT = 1_000   # stop tracking distinct values beyond this (reported as a lower bound)
MAX_COMMENTS = 20      # distinct card comments kept per keyword
FAMILY = {"compimage": "image"}  # same pixels whether or not tile-compressed


class KeywordStats:
    """Streaming statistics for one keyword in one scope. Memory is bounded per keyword, not per
    file: distinct values and comments are capped, min/max are running, and "does the value vary
    within a file / within a run" is detected from the first value of the current file and run
    (the stream arrives grouped by run, then file). Per-file values are kept only for the files in
    the sample, which feed filename relations and alias fingerprints."""
    __slots__ = ("classes", "values", "comments", "present", "dup", "conflict", "conflict_ex",
                 "overflow", "nmin", "nmax", "dtmin", "dtmax", "per_hdu", "per_file",
                 "cur_file", "file_val", "cur_run", "run_val", "sample_first", "sample_vals")

    def __init__(self) -> None:
        self.classes: Counter[str] = Counter()
        self.values: Counter[str] = Counter()     # JSON text of the value
        self.comments: Counter[str | None] = Counter()
        self.present = self.dup = self.conflict = 0
        self.conflict_ex: list[Any] | None = None
        self.overflow = False
        self.nmin: float | None = None     # running numeric range
        self.nmax: float | None = None
        self.dtmin: str | None = None      # running datetime range (ISO strings)
        self.dtmax: str | None = None
        self.per_hdu = False               # some file has two values across its HDUs
        self.per_file = False              # some run has two values across its files
        self.cur_file: str | None = None
        self.cur_run: str | None = None
        self.file_val: Any = None
        self.run_val: Any = None
        self.sample_first: dict = {}       # sampled content_id -> first value (first HDU)
        self.sample_vals: dict = {}        # sampled content_id -> set of values, only when >1

    def add(self, obs: list[tuple], f: FileRecord, sampled: bool = True):
        """One HDU's occurrences of this keyword: [(vtype, value, comment), ...] (>1 = duplicated).
        Returns the normalised value."""
        vtype, value, comment = obs[0]
        self.present += 1
        self.classes[classify(vtype, value)] += 1
        if comment in self.comments or len(self.comments) < MAX_COMMENTS:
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
        cid = f.content_id
        if cid != self.cur_file:
            self.cur_file, self.file_val = cid, n
        elif n != self.file_val:
            self.per_hdu = True
        run = f.run
        if run != self.cur_run:
            self.cur_run, self.run_val = run, n
        elif n != self.run_val:
            self.per_file = True
        if sampled:
            first = self.sample_first.setdefault(cid, n)
            if n != first:
                self.sample_vals.setdefault(cid, {first}).add(n)
        if isinstance(n, float) and not isinstance(value, bool) and math.isfinite(n):
            if self.nmin is None or n < self.nmin:
                self.nmin = n
            if self.nmax is None or n > self.nmax:
                self.nmax = n
        if isinstance(value, str) and DATETIME.match(value.strip()):
            v = value.strip()
            if self.dtmin is None or v < self.dtmin:
                self.dtmin = v
            if self.dtmax is None or v > self.dtmax:
                self.dtmax = v
        return n

    @classmethod
    def merged(cls, parts: list[KeywordStats]) -> KeywordStats:
        """Union of one keyword over merged scopes. Variation *across* the parts within one file
        or run is not visible here; the Discoverer adds it (see Discoverer._cross)."""
        if len(parts) == 1:
            return parts[0]
        t = cls()
        for s in parts:
            t.classes += s.classes
            t.present += s.present
            t.dup += s.dup
            t.conflict += s.conflict
            t.conflict_ex = t.conflict_ex or s.conflict_ex
            for k, v in s.values.items():
                if k in t.values or len(t.values) < MAX_DISTINCT:
                    t.values[k] += v
                else:
                    t.overflow = True
            for text, v in s.comments.items():
                if text in t.comments or len(t.comments) < MAX_COMMENTS:
                    t.comments[text] += v
            t.overflow |= s.overflow
            t.per_hdu |= s.per_hdu
            t.per_file |= s.per_file
            for a, b in (("nmin", "nmax"), ("dtmin", "dtmax")):
                lo, hi = getattr(s, a), getattr(s, b)
                if lo is not None:
                    cur = getattr(t, a)
                    setattr(t, a, lo if cur is None else min(cur, lo))
                    cur = getattr(t, b)
                    setattr(t, b, hi if cur is None else max(cur, hi))
            for cid, v in s.sample_first.items():
                first = t.sample_first.setdefault(cid, v)
                vals = s.sample_vals.get(cid, {v})
                if vals != {first}:
                    t.sample_vals.setdefault(cid, {first}).update(vals)
        return t

    @property
    def varies(self) -> str:
        if len(self.values) == 1 and not self.overflow:
            return "constant"
        if self.per_hdu:
            return "per_hdu"
        if self.per_file:
            return "per_file"
        return "per_run"

    def relations(self, files: list[FileRecord], field_names: list[str]) -> dict[str, str]:
        """Functional dependencies between this (file-level) keyword and each filename field,
        over the sampled files."""
        rel = {}
        for fn in field_names:
            pairs = [(norm(f.fields[fn]), self.sample_first[f.content_id]) for f in files
                     if fn in f.fields and f.content_id in self.sample_first]
            if len(pairs) < 2:
                continue
            fvals = {p[0] for p in pairs}
            avals = {p[1] for p in pairs}
            # A field that (nearly) identifies the file determines everything: uninformative.
            if len(fvals) < 2 or len(fvals) > 0.5 * len(pairs):
                continue
            if len(avals) == 1:  # keyword varies overall, but not while this field varies
                rel[fn] = "constant_across"
                continue
            f2a, a2f = defaultdict(set), defaultdict(set)
            for fv, av in pairs:
                f2a[fv].add(av)
                a2f[av].add(fv)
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
        """Per-file value vector over the sampled files; keywords with equal fingerprints carry
        the same information."""
        return json.dumps([sorted(map(str, self._vals(f.content_id))) for f in files])

    def _vals(self, cid: str):
        if cid in self.sample_vals:
            return self.sample_vals[cid]
        return (self.sample_first[cid],) if cid in self.sample_first else ()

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
        if typ in ("int", "float") and self.nmin is not None and self.nmax is not None:
            e["min"], e["max"] = tidy_number(self.nmin), tidy_number(self.nmax)
        elif typ == "datetime" and self.dtmin is not None:
            e["min"], e["max"] = self.dtmin, self.dtmax
        e["examples"] = [[json.loads(k), n] for k, n in self.values.most_common(5)]
        top_comment = next((c for c, _ in self.comments.most_common() if c), None)
        if top_comment:
            e["comment"] = top_comment
        if self.dup:
            d: dict[str, Any] = {"hdus": self.dup, "conflicting": self.conflict}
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
    n_files: int = 0                                     # set by the Discoverer
    sample: list = field(default_factory=list)           # sampled FileRecords with this scope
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

    def add(self, hdu: Hdu, f: FileRecord, sampled: bool = True) -> dict:
        """Returns {keyword: normalised first value} for this HDU."""
        self.members[hdu.extname or f"#{hdu.index}"] += 1
        self.hdus += 1
        occ: dict[str, list] = defaultdict(list)
        hdr: dict[str, Any] = {}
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
            # by name: the same columns in another order are the same table (seen between frame types)
            self.columns[tuple(sorted(names, key=str.lower))] += 1
            self.column_orders[tuple(names)] += 1
        return {kw: self.keywords[kw].add(obs, f, sampled) for kw, obs in occ.items()}

    @classmethod
    def merged(cls, parts: list[ScopeStats]) -> ScopeStats:
        out = cls(kind="+".join(sorted({p.kind for p in parts})))
        names = {kw for p in parts for kw in p.keywords}
        out.keywords = {kw: KeywordStats.merged([p.keywords[kw] for p in parts
                                                 if kw in p.keywords]) for kw in names}
        for p in parts:
            out.members += p.members
            out.hdus += p.hdus
            out.shapes += p.shapes
            out.columns += p.columns
            out.column_orders += p.column_orders
            out.commentary += p.commentary
        return out

    def report(self, field_names: list[str], n_files: int) -> dict:
        in_scope = self.sample
        rep = {
            "kind": self.kind,
            "members": dict(self.members),
            "hdus": self.hdus,
            "files": self.n_files,
            "presence": round(self.n_files / n_files, 4) if n_files else 0,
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
