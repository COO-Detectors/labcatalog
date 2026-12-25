"""`labcatalog check`: measure each concept mapping against the values `resolve` stored.

Per profile variant and mapped concept: how many files have a value (and examples of files
that do not), the range or distinct values, values outside the vocabulary's plausible `range`
(usually a wrong unit or keyword), and how the concept relates to the filename fields (equal,
or one-to-one). Nothing here knows an instrument: it compares numbers the profile produced with
generic expectations, and a person reads the report.

Reads the catalog DB only, so it reflects the last `resolve`.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

from ..config import ProfileSet
from ..store import Catalog
from .vocabulary import Vocabulary

SAMPLE = 5000       # files compared with filename fields, per variant (ordered by content_id)
EXAMPLES = 3
REL_TOL = 1e-6


@dataclass
class ConceptReport:
    concept: str
    type: str
    unit: str | None
    mapping: Any
    files: int                         # files of the variant
    with_value: int
    missing_examples: list[str] = field(default_factory=list)
    values: int = 0                    # stored values (several per file when qualified)
    qualifiers: int = 0
    min: Any = None
    max: Any = None
    distinct: int = 0
    examples: list[Any] = field(default_factory=list)   # text: a few distinct values
    range: list[float] | None = None
    out_of_range: int = 0
    out_of_range_examples: list[list[Any]] = field(default_factory=list)  # [rel_path, value]
    # filename field -> {"relation": equals|one_to_one, "files": files that have the field}
    relations: dict[str, dict[str, Any]] = field(default_factory=dict)
    relations_from: int = 0            # files compared (a sample above SAMPLE)
    empty: int = 0                     # files a rule decided have no value (stored empty)
    known_values: int = 0              # text: values the vocabulary and profile declare
    unknown_values: list[list[Any]] = field(default_factory=list)   # [value, files]

    @property
    def problems(self) -> list[str]:
        out = []
        if self.with_value < self.files:
            out.append(f"no value in {self.files - self.with_value} of {self.files} files, "
                       f"e.g. {', '.join(self.missing_examples)}")
        if self.out_of_range and self.range:
            r = f"[{_fmt(self.range[0])}, {_fmt(self.range[1])}]" + (f" {self.unit}" if self.unit else "")
            eg = ", ".join(f"{p}: {_fmt(v)}" for p, v in self.out_of_range_examples)
            out.append(f"{self.out_of_range} values outside the plausible {r}, e.g. {eg}")
        if self.unknown_values:
            eg = ", ".join(f"{v!r} ({_n(k, 'file')})" for v, k in self.unknown_values[:EXAMPLES])
            more = len(self.unknown_values) - EXAMPLES
            out.append(f"values neither the vocabulary nor the profile's `values:` lists: {eg}"
                       + (f" and {more} more" if more > 0 else ""))
        return out

    def summary(self) -> str:
        unit = f" {self.unit}" if self.unit else ""
        bits = [f"{self.with_value}/{self.files} files"
                + (f" ({self.empty} empty by rule)" if self.empty else "")]
        if self.qualifiers > 1:
            bits.append(_n(self.qualifiers, "qualifier"))
        if self.with_value > self.empty:
            if self.type in ("float", "int"):
                rng = (f"{_fmt(self.min)}{unit}" if self.min == self.max
                       else f"{_fmt(self.min)} .. {_fmt(self.max)}{unit}")
                bits.append(rng)
                bits.append("constant" if self.distinct == 1 else _n(self.distinct, "value"))
            elif self.type == "datetime":
                bits.append(f"{self.min} .. {self.max}")
            else:
                shown = ", ".join(map(str, self.examples))
                bits.append(f"{_n(self.distinct, 'value')}: {shown}"
                            + (" ..." if self.distinct > len(self.examples) else ""))
        if self.relations:
            bits.append(", ".join(
                f"{r['relation'].replace('_', '-')} field {f}"
                + (f" (in the {r['files']} of {self.relations_from} files with it)"
                   if r["files"] < self.relations_from else "")
                for f, r in sorted(self.relations.items())))
        return "; ".join(bits)


@dataclass
class VariantReport:
    profile: str
    variant: str | None
    files: int
    concepts: list[ConceptReport] = field(default_factory=list)
    without_headers: int = 0    # resolved from paths and sidecars only: not checked

    @property
    def name(self) -> str:
        return f"{self.profile}[{self.variant}]" if self.variant else self.profile

    def lines(self) -> list[str]:
        out = [f"== {self.name}: {self.files} files"
               + (f" ({self.without_headers} more without headers, not checked)"
                  if self.without_headers else "")]
        width = max((len(c.concept) for c in self.concepts), default=0)
        for c in self.concepts:
            out.append(f"   {c.concept:<{width}}  {c.summary()}")
            out += [f"   {'':<{width}}  ! {p}" for p in c.problems]
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"profile": self.profile, "variant": self.variant, "files": self.files,
                "without_headers": self.without_headers,
                "concepts": {c.concept: {k: v for k, v in asdict(c).items() if k != "concept"}
                             | {"problems": c.problems} for c in self.concepts}}


class MappingCheck:
    def __init__(self, catalog: Catalog, profiles: ProfileSet, vocabulary: Vocabulary):
        self.catalog, self.db = catalog, catalog.db
        self.profiles, self.vocabulary = profiles, vocabulary

    def run(self, profile: str | None = None) -> list[VariantReport]:
        out = []
        names = [profile] if profile else sorted(self.profiles)
        for p in names:
            if p not in self.profiles:
                raise ValueError(f"no profile {p!r}")
            prof = self.profiles[p]
            by = (prof.get("variants") or {}).get("by")
            # files resolved without headers (content not extracted) cannot test mappings
            for variant, n, bare in self.db.execute(
                    "SELECT variant, count(*) - count(CASE WHEN headers=0 THEN 1 END), "
                    "count(CASE WHEN headers=0 THEN 1 END) FROM resolution WHERE profile=? "
                    "GROUP BY variant ORDER BY variant", (p,)).fetchall():
                if not n:
                    continue
                eff = prof.effective({by: variant} if by and variant is not None else None)
                spec = {k: v for k, v in (eff.get("concepts") or {}).items() if v is not None}
                vocab = self.vocabulary.with_profile(p, spec)
                rep = VariantReport(p, variant, n, without_headers=bare)
                for c in spec:
                    rep.concepts.append(self._concept(p, variant, n, vocab[c], spec[c]))
                out.append(rep)
        return out

    # -- one concept ------------------------------------------------------------------------

    def _concept(self, p: str, variant: str | None, n: int, c, mapping) -> ConceptReport:
        rep = ConceptReport(c.name, c.type, c.unit, mapping, n, 0,
                            range=list(c.range) if c.range else None)
        # `IS ?` matches NULL variants too
        res = "FROM resolution r WHERE r.profile=? AND r.variant IS ? AND r.headers IS NOT 0"
        joined = ("FROM condition_all c JOIN resolution r ON r.content_id=c.content_id "
                  "AND r.profile=c.profile WHERE c.profile=? AND r.variant IS ? AND c.concept=? "
                  "AND r.headers IS NOT 0")
        args = (p, variant, c.name)
        numeric = c.type in ("float", "int", "bool")
        col = "c.value_num" if numeric else "c.value_text"
        (rep.with_value, rep.values, rep.qualifiers, rep.min, rep.max, rep.distinct) = \
            self.db.execute(f"SELECT count(DISTINCT c.content_id), count(*), "
                            f"count(DISTINCT c.qualifier), min({col}), max({col}), "
                            f"count(DISTINCT {col}) {joined}", args).fetchone()
        rep.empty = self.db.execute(
            f"SELECT count(DISTINCT c.content_id) {joined} AND c.value_num IS NULL "
            "AND c.value_text IS NULL", args).fetchone()[0]
        if rep.with_value < n:
            rep.missing_examples = [r for (r,) in self.db.execute(
                f"SELECT r.rel_path {res} AND NOT EXISTS (SELECT 1 FROM condition_all c "
                "WHERE c.content_id=r.content_id AND c.profile=r.profile AND c.concept=?) "
                f"ORDER BY r.rel_path LIMIT {EXAMPLES}", (p, variant, c.name))]
        if not numeric and c.type != "datetime":
            rep.examples = [v for (v,) in self.db.execute(
                f"SELECT DISTINCT c.value_text {joined} AND c.value_text IS NOT NULL "
                "ORDER BY c.value_text LIMIT 5", args)]
        if c.range and numeric:
            lo, hi = c.range
            cond = f"{joined} AND (c.value_num < ? OR c.value_num > ?)"
            rep.out_of_range = self.db.execute(f"SELECT count(*) {cond}",
                                               (*args, lo, hi)).fetchone()[0]
            if rep.out_of_range:
                rep.out_of_range_examples = [[r, v] for r, v in self.db.execute(
                    f"SELECT r.rel_path, c.value_num {cond} ORDER BY r.rel_path "
                    f"LIMIT {EXAMPLES}", (*args, lo, hi))]
        known = {v for v, _ in c.values}
        if isinstance(mapping, dict) and isinstance(mapping.get("values"), dict):
            known |= set(mapping["values"])
        if known and c.type == "str":
            rep.known_values = len(known)
            # every resolved file, with headers or not: path values can be unknown too
            marks = ",".join("?" * len(known))
            rep.unknown_values = [[v, k] for v, k in self.db.execute(
                "SELECT c.value_text, count(DISTINCT c.content_id) FROM condition_all c "
                "JOIN resolution r ON r.content_id=c.content_id AND r.profile=c.profile "
                f"WHERE c.profile=? AND r.variant IS ? AND c.concept=? AND c.value_text "
                f"NOT IN ({marks}) GROUP BY c.value_text ORDER BY 2 DESC, 1",
                (*args, *sorted(known)))]
        if not c.qualified and rep.with_value:
            rep.relations, rep.relations_from = self._relations(p, variant, c.name, numeric)
        return rep

    def _relations(self, p: str, variant: str | None, concept: str, numeric: bool):
        """Filename fields the concept equals, or maps one-to-one onto, in a sample of files.
        Compared over the files that have the field (e.g. `level` on flats only). `equals` needs
        2 distinct field values, `one_to_one` 3: with fewer, any two fields look related."""
        col = "c.value_num" if numeric else "c.value_text"
        rows = self.db.execute(
            f"SELECT {col}, (SELECT fp.fields_json FROM file_path fp WHERE "
            "fp.content_id=c.content_id AND fp.profile=c.profile LIMIT 1) "
            "FROM condition_all c JOIN resolution r ON r.content_id=c.content_id "
            "AND r.profile=c.profile WHERE c.profile=? AND r.variant IS ? AND c.concept=? "
            f"AND c.qualifier='' AND r.headers IS NOT 0 AND {col} IS NOT NULL "
            f"ORDER BY c.content_id LIMIT {SAMPLE}",
            (p, variant, concept)).fetchall()
        pairs: dict[str, list[tuple[Any, Any]]] = {}
        for v, fj in rows:
            if v is None or not fj:
                continue
            for f, fv in json.loads(fj).items():
                if f.startswith("_") or fv is None:
                    continue
                pairs.setdefault(f, []).append((v, fv))
        out: dict[str, dict[str, Any]] = {}
        for f, ps in pairs.items():
            n_field = len({json.dumps(fv) for _, fv in ps})
            if n_field >= 2 and all(_same(v, fv, numeric) for v, fv in ps):
                out[f] = {"relation": "equals", "files": len(ps)}
            elif n_field >= 3 and _one_to_one(ps):
                out[f] = {"relation": "one_to_one", "files": len(ps)}
        return out, len(rows)


def check_report(reports: list[VariantReport]) -> list[str]:
    out = []
    for r in reports:
        out += r.lines()
    n = sum(len(c.problems) for r in reports for c in r.concepts)
    out.append(f"{n} problem(s)" if n else "no problems found")
    return out


def _same(v: Any, fv: Any, numeric: bool) -> bool:
    if numeric:
        if isinstance(fv, bool) or not isinstance(fv, (int, float)):
            return False
        return math.isclose(float(v), float(fv), rel_tol=REL_TOL, abs_tol=REL_TOL)
    return str(v) == str(fv)


def _one_to_one(ps: list[tuple[Any, Any]]) -> bool:
    fwd: dict[Any, str] = {}
    back: dict[str, Any] = {}
    for v, fv in ps:
        fv = json.dumps(fv)
        if fwd.setdefault(v, fv) != fv or back.setdefault(fv, v) != v:
            return False
    return len(fwd) >= 2


def _n(k: int, word: str) -> str:
    return f"{k} {word}" + ("" if k == 1 else "s")


def _fmt(x: Any) -> str:
    if isinstance(x, float):
        return f"{x:.6g}"
    return str(x)
