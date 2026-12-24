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

def _is_annex_repo(path: Path) -> bool:
    """A git repo using git-annex: it has .git/annex (git-annex ran here), or a git-annex branch,
    local or remote-tracking (a fresh clone where git-annex never ran, or a machine without it:
    its symlinks still carry the keys)."""
    git = path / ".git"
    if not git.is_dir():
        return False
    if (git / "annex").is_dir() or (git / "refs" / "heads" / "git-annex").exists():
        return True
    remotes = git / "refs" / "remotes"
    if remotes.is_dir() and any(remotes.glob("*/git-annex")):
        return True
    packed = git / "packed-refs"
    try:
        return any(line.rstrip().endswith("/git-annex")
                   for line in packed.read_text(errors="replace").splitlines())
    except OSError:
        return False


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
        in_annex = any(_is_annex_repo(p) for p in (root, *root.parents))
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


def _group_dirness(rx: re.Pattern) -> dict[str, bool]:
    """{group name: True if the group sits before a literal `/` at the pattern's top level},
    i.e. it always matches inside a directory name, never the filename."""
    try:
        import re._parser as sre
    except ImportError:          # Python < 3.11
        import sre_parse as sre  # type: ignore[no-redef]
    names = {i: n for n, i in rx.groupindex.items()}
    items = list(sre.parse(rx.pattern).data)

    def groups(item) -> set[int]:
        op, av = item
        out = set()
        if op is sre.SUBPATTERN:
            out.add(av[0])
            for sub in av[3]:
                out |= groups(sub)
        elif isinstance(av, (list, tuple)):
            for a in av:
                if isinstance(a, sre.SubPattern):
                    for sub in a.data:
                        out |= groups(sub)
                elif isinstance(a, list):
                    for b in a:
                        if isinstance(b, sre.SubPattern):
                            for sub in b.data:
                                out |= groups(sub)
        return out

    slash = [i for i, (op, av) in enumerate(items) if op is sre.LITERAL and av == ord("/")]
    out: dict[str, bool] = {}
    for i, item in enumerate(items):
        before = bool(slash) and slash[-1] > i
        for g in groups(item):
            if g in names:
                out[names[g]] = out.get(names[g], True) and before
    return out


def _patterns(entries: list[dict] | None) -> list[FilenamePattern]:
    return [FilenamePattern(f.get("name", str(i)), re.compile(f["regex"]))
            for i, f in enumerate(entries or [])]


@dataclass
class Profile:
    """How to interpret one kind of file. Built from a profile YAML merged with its `extends`.

    Fields come from `path:` patterns (searched in the whole rel path, for directory parts such as
    the test type) and `filename:` patterns (matched against the basename); in each list the first
    pattern that matches wins. `derive:` then maps field values to other fields, and `variants:`
    picks config overrides by one field's value (see `effective`)."""
    name: str
    config: dict[str, Any]
    extends: str | None = None
    match_re: re.Pattern | None = None
    patterns: list[FilenamePattern] = field(default_factory=list)
    path_patterns: list[FilenamePattern] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: dict[str, Any], extends: str | None = None) -> Profile:
        rx = (d.get("match") or {}).get("rel_path_regex")
        return cls(name=d["profile"], config=d, extends=extends,
                   match_re=re.compile(rx) if rx else None,
                   patterns=_patterns(d.get("filename")), path_patterns=_patterns(d.get("path")))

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

    def _first(self, pats: list[FilenamePattern], text: str, search: bool):
        """(pattern name, typed fields) of the first pattern that matches and whose values cast to
        their field_types; None if none does. Optional groups that did not take part are left out."""
        for pat in pats:
            m = pat.regex.search(text) if search else pat.regex.match(text)
            if not m:
                continue
            try:
                fields = {k: _CASTS[self.field_types.get(k, "str")](v)
                          for k, v in m.groupdict().items() if v is not None}
            except ValueError:
                continue
            return pat.name, fields
        return None

    def parse_path(self, rel_path: str) -> dict[str, Any] | None:
        """Typed fields from the path and filename patterns, then `derive:`. `_path` and `_pattern`
        name the patterns that matched. None if a declared list of patterns has no match (or the
        profile declares no patterns at all): the file is matched but not understood."""
        if not self.patterns and not self.path_patterns:
            return None
        fields: dict[str, Any] = {}
        if self.path_patterns:
            hit = self._first(self.path_patterns, rel_path, search=True)
            if hit is None:
                return None
            fields.update(hit[1]); fields["_path"] = hit[0]
        if self.patterns:
            hit = self._first(self.patterns, rel_path.rsplit("/", 1)[-1], search=False)
            if hit is None:
                return None
            fields.update(hit[1]); fields["_pattern"] = hit[0]
        self._derive(fields)
        return fields

    def _derive(self, fields: dict[str, Any]) -> None:
        """`derive: {target: {from: field, map: {value: new}, default: value}}`, in order. A value
        not in `map` passes through; `default` applies when the source field is absent."""
        for target, rule in (self.config.get("derive") or {}).items():
            src = rule.get("from", target)
            if src in fields:
                v = fields[src]
                fields[target] = (rule.get("map") or {}).get(v, v)
            elif "default" in rule:
                fields[target] = rule["default"]

    @property
    def directory_fields(self) -> frozenset[str]:
        """Fields that come from the directory part of the path, so every file of a run (the
        directory) has the same value: named groups of `path:` patterns that a literal `/` follows
        in the pattern, in every path pattern naming them and in no filename pattern, plus
        `derive:` targets of such fields."""
        if "_dir_fields" not in self.__dict__:
            in_dir: dict[str, bool] = {}
            for pat in self.path_patterns:
                for name, ok in _group_dirness(pat.regex).items():
                    in_dir[name] = in_dir.get(name, True) and ok
            names = {n for pat in self.patterns for n in pat.regex.groupindex}
            out = {n for n, ok in in_dir.items() if ok and n not in names}
            for target, rule in (self.config.get("derive") or {}).items():
                if target in names or target in in_dir and target not in out:
                    continue
                if rule.get("from", target) in out:
                    out.add(target)
                else:
                    out.discard(target)
            self.__dict__["_dir_fields"] = frozenset(out)
        return self.__dict__["_dir_fields"]

    # -- variants ---------------------------------------------------------------------------

    def variant(self, fields: dict[str, Any] | None) -> str | None:
        """Value of the `variants.by` field for these fields (e.g. the test type), if any."""
        by = (self.config.get("variants") or {}).get("by")
        if not by or not fields or fields.get(by) is None:
            return None
        return str(fields[by])

    def effective(self, fields: dict[str, Any] | None) -> dict[str, Any]:
        """The profile config with `variants.cases.<variant>` merged over it (as `extends` merges).
        Variants without a case get the profile's defaults."""
        v = self.variant(fields)
        case = ((self.config.get("variants") or {}).get("cases") or {}).get(v) if v else None
        return _merge(self.config, case) if case else self.config

    def variant_fields(self) -> list[dict[str, Any] | None]:
        """Stand-in fields selecting each configuration the profile can take: the base (None)
        and one per `variants.cases` entry. Lets callers see every variant without files."""
        v = self.config.get("variants") or {}
        by = v.get("by")
        return [None] + ([{by: case} for case in (v.get("cases") or {})] if by else [])

    # -- grouping ---------------------------------------------------------------------------

    def group_keys(self, fields: dict[str, Any] | None, rel_path: str) -> tuple[str, str]:
        """(run_key, exposure_key) of a file, from the effective `grouping:`.

        run_key: `test_run.rule: one_directory` (the default and only rule) = the file's
        directory, repo-relative, so it is the same at every source holding the run.
        exposure_key: `exposure_key: [field, ...]` = `field=value` pairs of the fields the file
        has, joined by `,` (the run's files sharing it form one exposure); without exposure_key
        every file is its own exposure (key = the filename), as is a file with none of the
        fields."""
        g = self.effective(fields).get("grouping") or {}
        rule = (g.get("test_run") or {}).get("rule", "one_directory")
        if rule != "one_directory":
            raise ValueError(f"profile {self.name}: unknown grouping.test_run rule {rule!r}")
        directory, _, name = rel_path.rpartition("/")
        key = g.get("exposure_key")
        if not key:
            return directory or ".", name
        if isinstance(key, str):
            key = [key]
        f = fields or {}
        exp = ",".join(f"{k}={f[k]}" for k in key if f.get(k) is not None)
        return directory or ".", exp or name  # none of the fields: the file stands alone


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
