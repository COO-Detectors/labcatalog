"""Configuration: sources (where files live) and profiles (how to interpret them).

Both are loaded from YAML into typed objects. Profiles compose via `extends`; a Profile keeps the
fully merged mapping in `config` so sections the core does not model yet (sidecars, stable_keys,
...) stay available.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_CASTS = {"int": int, "float": float, "str": str}


def _merge(base: dict, child: dict) -> dict:
    out = dict(base)
    for k, v in child.items():
        if k == "extends":
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------------------------
# sources

@dataclass
class SourceConfig:
    """One storage location: `type` selects the backend (posix, annex, or a plugin's)."""
    id: str
    type: str
    root: Path
    identity: dict[str, Any] = field(default_factory=dict)
    profiles: list[str] | None = None      # restrict matching to these profiles
    extra: dict[str, Any] = field(default_factory=dict)  # backend-specific settings

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> SourceConfig:
        known = {"id", "type", "root", "identity", "profiles"}
        return cls(id=d["id"], type=d["type"], root=Path(d["root"]),
                   identity=dict(d.get("identity") or {}), profiles=d.get("profiles"),
                   extra={k: v for k, v in d.items() if k not in known})

    @classmethod
    def zero_config(cls, root: Path | str, id: str | None = None) -> SourceConfig:
        """An ad-hoc source for a directory: annex if inside a git-annex repo, else posix."""
        root = Path(root).resolve()
        in_annex = any((p / ".git" / "annex").is_dir() for p in (root, *root.parents))
        return cls(id=id or root.name, type="annex" if in_annex else "posix", root=root,
                   identity={"pending_ok": True, "on_other_backend": "compute"})

    @staticmethod
    def load_file(path: Path | str, only: str | None = None) -> list[SourceConfig]:
        cfg = yaml.safe_load(Path(path).read_text())
        return [SourceConfig.from_dict(s) for s in cfg["sources"] if not only or s["id"] == only]


# ---------------------------------------------------------------------------------------------
# profiles

@dataclass(frozen=True)
class FilenamePattern:
    name: str
    regex: re.Pattern


@dataclass
class Profile:
    """How to interpret one kind of file. Built from a profile YAML merged with its `extends`."""
    name: str
    config: dict[str, Any]
    extends: str | None = None
    match_re: re.Pattern | None = None
    patterns: list[FilenamePattern] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any], extends: str | None = None) -> Profile:
        rx = (d.get("match") or {}).get("rel_path_regex")
        pats = [FilenamePattern(f.get("name", str(i)), re.compile(f["regex"]))
                for i, f in enumerate(d.get("filename", []))]
        return cls(name=d["profile"], config=d, extends=extends,
                   match_re=re.compile(rx) if rx else None, patterns=pats)

    def get(self, key: str, default: Any = None) -> Any:
        return self.config.get(key, default)

    @property
    def field_types(self) -> dict[str, str]:
        return self.config.get("field_types", {})

    @property
    def grouping(self) -> dict[str, Any]:
        return self.config.get("grouping") or {}

    @property
    def complete_by(self) -> str | None:
        """Filename field whose values should all have the same file count (e.g. detector slot)."""
        return self.grouping.get("complete_by")

    def matches(self, rel_path: str) -> bool:
        return bool(self.match_re and self.match_re.search(rel_path))

    def parse_filename(self, rel_path: str) -> dict[str, Any] | None:
        """Typed filename fields, plus `_pattern` naming the pattern that matched."""
        base = rel_path.rsplit("/", 1)[-1]
        for pat in self.patterns:
            m = pat.regex.match(base)
            if m:
                fields = {k: _CASTS[self.field_types.get(k, "str")](v)
                          for k, v in m.groupdict().items()}
                fields["_pattern"] = pat.name
                return fields
        return None


class ProfileSet(Mapping[str, Profile]):
    """All profiles of a deployment, `extends` resolved. Read-only mapping name -> Profile."""

    def __init__(self, profiles: Mapping[str, Profile] | None = None):
        self._profiles = dict(profiles or {})

    @classmethod
    def load(cls, directory: Path | str | None) -> ProfileSet:
        if directory is None:
            return cls()
        raw = {}
        for p in sorted(Path(directory).glob("*.yml")):
            d = yaml.safe_load(p.read_text())
            raw[d["profile"]] = d
        merged: dict[str, dict] = {}

        def resolve(name: str, stack: tuple = ()) -> dict:
            if name in merged:
                return merged[name]
            if name in stack:
                raise ValueError(f"profile extends cycle: {' -> '.join(stack + (name,))}")
            d = raw[name]
            base = resolve(d["extends"], stack + (name,)) if d.get("extends") else {}
            merged[name] = _merge(base, d)
            return merged[name]

        for n in raw:
            resolve(n)
        return cls({n: Profile.from_dict(merged[n], raw[n].get("extends")) for n in raw})

    def __getitem__(self, name: str) -> Profile:
        return self._profiles[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._profiles)

    def __len__(self) -> int:
        return len(self._profiles)

    def matching(self, rel_path: str, only: list[str] | None = None) -> list[str]:
        """Every profile matching a path. More than one is an overlap: report it, never pick."""
        return [n for n in (only or list(self._profiles)) if self._profiles[n].matches(rel_path)]
