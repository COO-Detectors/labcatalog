"""The discovered attribute registry for one profile, and its renderings: terminal summary,
registry YAML, and a commented draft profile for a human to review.

Scope reports (`scopes[name]`) are plain dicts: they are the registry's serialised form and are
written to YAML and the `attribute` table as they are."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .values import field_name

MIN_ALIAS_FILES = 20  # below this, identical value vectors are often coincidence: annotate only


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
        d = {"profile": self.profile}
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

    def draft(self, extends: str | None = None) -> ProfileDraft:
        return ProfileDraft(self, extends)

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
    """A reviewable draft profile (YAML with comments) from a registry. Proposals only: never
    loaded as a profile."""

    def __init__(self, registry: Registry, extends: str | None = None):
        self.reg, self.extends = registry, extends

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
        lines += self._canonical()
        lines += self._fields()
        lines += self._constants()
        return "\n".join(lines) + "\n"

    def _candidates(self, pred, limit: int = 6) -> str:
        c = [f"{kw}" + (f" ({sc})" if sc != "primary" else "")
             for sc, kw, e in self.reg.keywords() if pred(e)]
        return ", ".join(c[:limit]) + (" ..." if len(c) > limit else "") if c else "none found"

    @staticmethod
    def _related(e: dict, kinds: set[str]) -> bool:
        return any(v in kinds for v in e.get("filename_relations", {}).values())

    def _canonical(self) -> list[str]:
        cands, rel, n = self._candidates, self._related, self.reg.files
        return [
            "",
            "# Canonical core: pick one source per item (keyword or filename field). Candidates are",
            "# generic hints from types, units and filename relations; they are not decisions.",
            "canonical:",
            f"  device: null          # one_to_one with a filename field: "
            f"{cands(lambda e: e['type'] == 'str' and rel(e, {'one_to_one', 'equals'}))}",
            f"  image_type: null      # str/bool related to a filename field: "
            f"{cands(lambda e: e['type'] in ('str', 'bool') and rel(e, {'one_to_one', 'equals', 'determined_by'}))}",
            f"  exposure_time: null   # time unit: "
            f"{cands(lambda e: e.get('unit_guess') in ('s', 'ms', 'us', 'ns') and e['varies'] != 'constant')}",
            f"  timestamp: null       # datetime-typed: {cands(lambda e: e['type'] == 'datetime')}",
            f"  detector_temp: null   # continuous float telemetry: "
            f"{cands(lambda e: e['type'] == 'float' and e['varies'] in ('per_file', 'per_hdu') and isinstance(e['cardinality'], int) and e['cardinality'] > 0.2 * n)}",
            "  test_run: directory   # default grouping used by discovery",
        ]

    def _fields(self) -> list[str]:
        reg = self.reg
        lines = [
            "",
            "# Varying keywords -> typed columns. level: run|file|hdu says where the value lives.",
            f"# Keywords identical to an earlier one are commented out (only with >= {MIN_ALIAS_FILES} files).",
            "fields:",
        ]
        varying = [(sc, kw, e) for sc, kw, e in reg.keywords() if e["varies"] != "constant"]
        taken: set[str] = set()
        names: dict[tuple, str] = {}
        for sc, kw, e in varying:
            n = field_name(kw)
            if n in taken:
                n = f"{field_name(sc)}_{n}"
            taken.add(n); names[(sc, kw)] = n
        emitted: set[tuple] = set()
        for sc, kw, e in varying:
            alias_of = next((a for a in e.get("same_values_as", []) if (sc, a) in emitted), None)
            entry = {"scope": sc, "keyword": kw, "type": e["type"]}
            if e.get("stored_as"):
                entry["coerce"] = True
            if e.get("unit_guess"):
                entry["unit"] = e["unit_guess"]
            entry["level"] = {"per_run": "run", "per_file": "file", "per_hdu": "hdu"}[e["varies"]]
            notes = [f"card={e['cardinality']}"]
            if "min" in e:
                notes.append(f"range {e['min']}..{e['max']}")
            if e.get("filename_relations"):
                notes.append(" ".join(f"{r} {f}" for f, r in e["filename_relations"].items()))
            if e.get("duplicates", {}).get("conflicting"):
                notes.append(f"CONFLICTING duplicates in {e['duplicates']['conflicting']} HDUs")
            if e["presence"] < 1:
                notes.append(f"presence {e['presence']}")
            prefix = "  "
            n_alias = reg.sample_files or reg.files
            if alias_of and n_alias >= MIN_ALIAS_FILES:
                prefix = "  # "
                notes.insert(0, f"same values as {alias_of}")
            else:
                if alias_of:
                    notes.insert(0, f"same values as {alias_of} in {n_alias} files (weak)")
                emitted.add((sc, kw))
            lines.append(f"{prefix}{names[(sc, kw)]}: {_flow(entry)}  # {'; '.join(notes)}")
        if not varying:
            lines.append("  {}")
        return lines

    def _constants(self) -> list[str]:
        lines = ["", "# Identical in every file seen. Run-level metadata, not columns (yet).",
                 "constants:"]
        for sc, sr in self.reg.scopes.items():
            consts = {kw: e["examples"][0][0] for kw, e in sr["keywords"].items()
                      if e["varies"] == "constant" and e["examples"]}
            if consts:
                lines.append(f"  {_flow([sc])[1:-1]}:")
                for kw, v in consts.items():
                    lines.append(f"    {_flow({kw: v})[1:-1]}")
        return lines
