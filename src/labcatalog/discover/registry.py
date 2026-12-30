"""The discovered attribute registry for one profile, and its renderings: terminal summary,
registry YAML, and a commented draft profile for a human to review.

Scope reports (`scopes[name]`) are plain dicts: they are the registry's serialised form and are
written to YAML and the `attribute` table as they are."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .values import field_name, natural_key


def _flow(d) -> str:
    return yaml.safe_dump(d, default_flow_style=True, width=10_000, sort_keys=False).strip()


@dataclass
class Registry:
    profile: str
    generated: str
    extractor: str
    files: int
    runs: int
    filename_fields: list[str]
    scopes: dict[str, dict] = field(default_factory=dict)
    variant: str | None = None  # value of the profile's `variants.by` field, e.g. a test type
    sample_files: int | None = None  # files behind relations/aliases when fewer than `files`

    @property
    def name(self) -> str:
        """'profile' or 'profile[variant]': the key in discover() results and the attribute table."""
        return f"{self.profile}[{self.variant}]" if self.variant else self.profile

    @property
    def file_stem(self) -> str:
        """'profile' or 'profile.variant', for the written YAML files."""
        return f"{self.profile}.{self.variant}" if self.variant else self.profile

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"profile": self.profile}
        if self.variant:
            d["variant"] = self.variant
        d |= {"generated": self.generated, "extractor": self.extractor, "files": self.files}
        if self.sample_files is not None:
            d["sample_files"] = self.sample_files
        return d | {"runs": self.runs, "filename_fields": self.filename_fields,
                    "scopes": self.scopes}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Registry:
        return cls(**{k: d[k] for k in ("profile", "generated", "extractor", "files", "runs",
                                        "filename_fields", "scopes")}, variant=d.get("variant"),
                   sample_files=d.get("sample_files"))

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True, width=120)

    @classmethod
    def load(cls, path: Path | str) -> Registry:
        return cls.from_dict(yaml.safe_load(Path(path).read_text()))

    def keywords(self):
        """(scope, keyword, entry) for every keyword in every scope."""
        for sc, sr in self.scopes.items():
            for kw, e in sr["keywords"].items():
                yield sc, kw, e

    def draft(self, extends: str | None = None, concepts: dict[str, Any] | None = None,
              vocabulary=None) -> ProfileDraft:
        """concepts: the profile's effective `concepts:` for this variant; vocabulary: the
        concept vocabulary (with the profile's own concepts)."""
        return ProfileDraft(self, extends, concepts, vocabulary)

    def summary(self) -> list[str]:
        """Human-readable inventory for the terminal."""
        sample = f" (relations from a sample of {self.sample_files})" if self.sample_files else ""
        out = [f"== {self.name}: {self.files} files{sample}, {self.runs} run(s); "
               f"filename fields: {', '.join(self.filename_fields) or '-'}"]
        for sc, sr in self.scopes.items():
            kws = sr["keywords"]
            by = Counter(e["varies"] for e in kws.values())
            out.append(f"-- scope {sc} [{sr['kind']}] hdus={sr['hdus']} files={sr['files']} "
                       f"presence={sr['presence']} keywords={len(kws)} "
                       + " ".join(f"{k}={by[k]}" for k in ("constant", "per_run", "per_file", "per_hdu")))
            if sr.get("shapes"):
                out.append(f"   shapes: {sr['shapes']}")
            for c in sr.get("columns", [])[:2]:
                out.append(f"   table columns ({c['hdus']} hdus): {', '.join(map(str, c['names']))}")
            for kw, e in kws.items():
                if e["varies"] == "constant":
                    continue
                bits = [f"{e['type']}" + ("(str)" if e.get("stored_as") else ""),
                        e["varies"], f"card={e['cardinality']}"]
                if e.get("unit_guess"):
                    bits.append(f"[{e['unit_guess']}]")
                if "min" in e:
                    bits.append(f"{e['min']}..{e['max']}")
                if e.get("filename_relations"):
                    bits.append(",".join(f"{r}:{f}" for f, r in e["filename_relations"].items()))
                if e.get("same_values_as"):
                    bits.append("=" + ",".join(e["same_values_as"]))
                if e.get("duplicates", {}).get("conflicting"):
                    bits.append(f"CONFLICT x{e['duplicates']['conflicting']}")
                out.append(f"   {kw:<28} " + "  ".join(bits))
            dups = [kw for kw, e in kws.items() if e.get("duplicates")]
            if dups:
                out.append(f"   duplicated keywords: {len(dups)} "
                           f"({sum(1 for k in dups if kws[k]['duplicates']['conflicting'])} conflicting)")
        return out


class ProfileDraft:
    """A reviewable draft profile (YAML with comments) from a registry, in profile syntax.
    Proposals only: never loaded as a profile, and no guesses at what a keyword means.

    `concepts:` lists, in order:
    - the concepts the profile already maps (for this variant), as mapped: copy-safe;
    - the vocabulary's other concepts as `null`, with keywords whose unit fits as a hint;
    - commented-out mappings for what no mapping reads yet: varying keywords, numbered keyword
      families (`V_OD1ST..V_OD16ST` -> one `pattern:` with the number as qualifier) and declared
      table columns (one value per row). Uncomment, rename, describe.
    """

    def __init__(self, registry: Registry, extends: str | None = None,
                 concepts: dict[str, Any] | None = None, vocabulary=None):
        self.reg, self.extends = registry, extends
        self.mapped = {k: v for k, v in (concepts or {}).items() if v is not None}
        self.vocabulary = vocabulary

    def __str__(self) -> str:
        return self.render()

    def render(self) -> str:
        reg = self.reg
        where = (f"profiles/{reg.profile}.yml (under variants.cases.{reg.variant} where it is "
                 f"specific to {reg.variant})" if reg.variant else f"profiles/{reg.profile}.yml")
        lines = [
            f"# DRAFT generated by `labcatalog discover` at {reg.generated}",
            f"# from {reg.files} files in {reg.runs} run(s)"
            + (f" of variant {reg.variant}" if reg.variant else "")
            + ". Discovery proposes; a human approves.",
            f"# Review, edit, and copy what you accept into {where}. Not loaded as a profile.",
            f"profile: {reg.profile}",
        ]
        if self.extends:
            lines.append(f"extends: {self.extends}")
        lines += self._concepts()
        lines += self._constants()
        return "\n".join(lines) + "\n"

    # -- concepts ---------------------------------------------------------------------------

    def _concepts(self) -> list[str]:
        used = self._used()
        lines = [
            "",
            "# Mapped concepts are the profile's current mappings for these files: check them",
            "# against the data with `labcatalog check`. Unmapped vocabulary concepts are null; a",
            "# comment names keywords whose unit fits, as a hint only.",
            "concepts:",
        ]
        vocab = list(self.vocabulary.values()) if self.vocabulary is not None else []
        names = [c.name for c in vocab if c.origin == "vocabulary"]
        for n in names + [n for n in self.mapped if n not in names]:
            if n in self.mapped:
                lines.append(f"  {n}: {_flow(self.mapped[n])}")
                continue
            c = self.vocabulary[n]
            desc = c.type + (f" {c.unit}" if c.unit else "") + (", per qualifier" if c.qualified else "")
            hint = self._fits(c, used)
            lines.append(f"  {n}: null  # {desc}" + (f"; unit fits: {hint}" if hint else ""))

        families, in_family = self._families(used)
        taken = set(self.mapped) | set(names)
        singles = []
        for sc, kw, e in self.reg.keywords():
            if (sc, kw) in used or (sc, kw) in in_family or sc.endswith(".rows") \
                    or e["varies"] == "constant":
                continue
            singles.append((sc, kw, e))
        if singles:
            lines += ["  # Varying keywords no mapping reads, as concepts of the profile's own:"]
            for sc, kw, e in singles:
                m = {"keyword": kw}
                if sc != "primary":
                    m["scope"] = _scope_regex(sc)
                m["type"] = _ctype(e)
                if e.get("unit_guess") and m["type"] in ("float", "int"):
                    m["unit"] = e["unit_guess"]
                if sc != "primary":
                    m["qualified"] = True   # one value per HDU of the scope
                name = _unique(field_name(kw), taken, sc)
                lines.append(f"  # {name}: {_flow(m)}  # {_notes(e)}")
        if families:
            lines += ["  # Numbered keyword families, one value per number:"]
            for (sc, rx), kws in families:
                es = [self.reg.scopes[sc]["keywords"][k] for k in kws]
                m = {"pattern": rx}
                if sc != "primary":
                    m["scope"] = _scope_regex(sc)
                m |= {"type": _ctype(es[0]), "qualified": True}
                unit = es[0].get("unit_guess")
                if unit and all(x.get("unit_guess") == unit for x in es):
                    m["unit"] = unit
                varies = sorted({x["varies"] for x in es})
                base = re.sub(r"\W+", "_", rx.replace("(?P<q>\\d+)", "n")).strip("_").lower()
                name = _unique(base or "family", taken, sc)
                lines.append(f"  # {name}: {_flow(m)}  # {len(kws)} keywords "
                             f"{kws[0]}..{kws[-1]}; {'/'.join(varies)}")
        tables = self._table_columns(used)
        if tables:
            lines += ["  # Declared table columns, one value per row (row key = qualifier):"]
            for ext, col, n_rows, ctype, varies in tables:
                m = {"table": ext, "column": col, "type": ctype, "qualified": True}
                name = _unique(field_name(f"{ext}_{col}"), taken, ext)
                lines.append(f"  # {name}: {_flow(m)}  # {n_rows} rows; {'/'.join(varies)}")
        return lines

    def _used(self) -> set[tuple[str, str]]:
        """(scope, keyword) pairs the profile's current mappings read (fallbacks included)."""
        from ..concepts.expr import ExprError, compile_expr
        used: set[tuple[str, str]] = set()

        def scopes_of(scope: str | None) -> list[str]:
            if not scope:
                return ["primary"]
            rx = re.compile(scope)
            return [sc for sc in self.reg.scopes if not sc.endswith(".rows") and sc != "primary"
                    and any(rx.fullmatch(part) for part in sc.split("|"))]

        def visit(m: Any) -> None:
            if not isinstance(m, dict):
                return
            if "keyword" in m:
                names_ = m["keyword"] if isinstance(m["keyword"], list) else [m["keyword"]]
                used.update((sc, n) for sc in scopes_of(m.get("scope")) for n in names_)
            if "expr" in m:
                try:
                    _, names = compile_expr(str(m["expr"]))
                except ExprError:
                    names = set()
                used.update(("primary", n) for ns, n in names if ns == "")
            for case in m.get("cases") or [] if isinstance(m.get("cases"), list) else []:
                if not isinstance(case, dict):
                    continue
                try:
                    _, names = compile_expr(str(case.get("when", "True")))
                except ExprError:
                    names = set()
                used.update(("primary", n) for ns, n in names if ns == "")
                visit(case.get("value"))
            if "pattern" in m:
                try:
                    rx = re.compile(m["pattern"])
                except re.error:
                    rx = None
                for sc in scopes_of(m.get("scope")):
                    for kw in self.reg.scopes.get(sc, {}).get("keywords", {}):
                        if rx and rx.fullmatch(kw):
                            used.add((sc, kw))
            if "table" in m and m.get("column"):
                sc = f"{m['table']}.rows"
                for kw in self.reg.scopes.get(sc, {}).get("keywords", {}):
                    if kw.rsplit(".", 1)[-1] == m["column"]:
                        used.add((sc, kw))
            visit(m.get("fallback"))

        for m in self.mapped.values():
            visit(m)
        return used

    def _fits(self, c, used: set[tuple[str, str]]) -> str:
        """Keywords whose guessed unit converts to the concept's (or datetimes for a datetime
        concept): a hint from units alone, not from names."""
        from ..concepts.units import UnitError, check
        hits = []
        for sc, kw, e in self.reg.keywords():
            if sc.endswith(".rows") or e["varies"] == "constant":
                continue
            if c.type == "datetime":
                ok = e["type"] == "datetime"
            elif c.unit and e.get("unit_guess") and e["type"] in ("int", "float"):
                try:
                    check(e["unit_guess"], c.unit)
                    ok = True
                except UnitError:
                    ok = False
            else:
                ok = False
            if ok:
                hits.append(kw + (f" ({sc})" if sc != "primary" else ""))
        return ", ".join(hits[:5]) + (" ..." if len(hits) > 5 else "")

    def _families(self, used: set[tuple[str, str]]):
        """Keywords of one scope that differ only in one number, >= 3 of them, all numeric.
        Returns ([((scope, regex), [keywords])], {(scope, keyword) in a family})."""
        groups: dict[tuple[str, str], list[str]] = {}
        for sc, kw, e in self.reg.keywords():
            if sc.endswith(".rows") or (sc, kw) in used or e["type"] not in ("int", "float"):
                continue
            for m in re.finditer(r"\d+", kw):
                rx = re.escape(kw[:m.start()]) + r"(?P<q>\d+)" + re.escape(kw[m.end():])
                groups.setdefault((sc, rx), []).append(kw)
        best: dict[tuple[str, str], tuple[str, str]] = {}
        for key, kws in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            if len(kws) < 3:
                continue
            for kw in kws:
                best.setdefault((key[0], kw), key)
        fams: dict[tuple[str, str], list[str]] = {}
        for (_sc, kw), key in best.items():
            fams.setdefault(key, []).append(kw)
        out = [(k, sorted(v, key=natural_key)) for k, v in fams.items() if len(v) >= 3]
        return out, {(k[0], kw) for k, v in out for kw in v}

    def _table_columns(self, used: set[tuple[str, str]]):
        out = []
        for sc, sr in self.reg.scopes.items():
            if not sc.endswith(".rows"):
                continue
            cols: dict[str, list[dict]] = {}
            for kw, e in sr["keywords"].items():
                if (sc, kw) in used or "." not in kw:
                    continue
                cols.setdefault(kw.rsplit(".", 1)[1], []).append(e)
            for col, es in cols.items():
                types = {_ctype(e) for e in es}
                ctype = types.pop() if len(types) == 1 else "str"
                out.append((sc[:-len(".rows")], col, len(es), ctype,
                            sorted({e["varies"] for e in es})))
        return out

    def _constants(self) -> list[str]:
        lines = ["", "# Identical in every file seen (not proposed above: a value that never varies",
                 "# here may still be worth a concept, e.g. a run's back bias). For reference only.",
                 "constants:"]
        for sc, sr in self.reg.scopes.items():
            consts = {kw: e["examples"][0][0] for kw, e in sr["keywords"].items()
                      if e["varies"] == "constant" and e["examples"]}
            if consts:
                lines.append(f"  {_flow([sc])[1:-1]}:")
                for kw, v in consts.items():
                    lines.append(f"    {_flow({kw: v})[1:-1]}")
        return lines


def _ctype(e: dict) -> str:
    """A concept type for a discovered keyword type."""
    return {"int": "int", "float": "float", "bool": "bool", "datetime": "datetime"}.get(
        e["type"], "str")


def _scope_regex(scope: str) -> str:
    """A `scope:` regex for a registry scope ('AMP1|AMP2' = the HDUs merged into it)."""
    return "|".join(re.escape(p) for p in scope.split("|"))


def _unique(name: str, taken: set[str], scope: str) -> str:
    if name in taken:
        name = f"{field_name(scope.split('|')[0])}_{name}"
    while name in taken:
        name += "_"
    taken.add(name)
    return name


def _notes(e: dict) -> str:
    notes = [e["varies"], f"card={e['cardinality']}"]
    if "min" in e:
        notes.append(f"range {e['min']}..{e['max']}")
    if e.get("filename_relations"):
        notes.append(" ".join(f"{r} {f}" for f, r in e["filename_relations"].items()))
    if e.get("same_values_as"):
        notes.append("same values as " + ", ".join(e["same_values_as"]))
    if e.get("duplicates", {}).get("conflicting"):
        notes.append(f"CONFLICTING duplicates in {e['duplicates']['conflicting']} HDUs")
    if e["presence"] < 1:
        notes.append(f"presence {e['presence']}")
    return "; ".join(notes)
