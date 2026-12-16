"""Profile loading (with `extends` composition) and filename field extraction."""
from __future__ import annotations

import re
from pathlib import Path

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


def load_profiles(directory: Path) -> dict[str, dict]:
    raw = {}
    for p in sorted(Path(directory).glob("*.yml")):
        d = yaml.safe_load(p.read_text())
        raw[d["profile"]] = d

    resolved: dict[str, dict] = {}

    def resolve(name: str, stack=()) -> dict:
        if name in resolved:
            return resolved[name]
        if name in stack:
            raise ValueError(f"profile extends cycle: {' -> '.join(stack + (name,))}")
        d = raw[name]
        base = resolve(d["extends"], stack + (name,)) if d.get("extends") else {}
        resolved[name] = _merge(base, d)
        return resolved[name]

    for n in raw:
        resolve(n)
    for prof in resolved.values():  # compile regexes once
        if "match" in prof and "rel_path_regex" in prof["match"]:
            prof["_match_re"] = re.compile(prof["match"]["rel_path_regex"])
        prof["_filename_res"] = [
            (f.get("name", str(i)), re.compile(f["regex"]))
            for i, f in enumerate(prof.get("filename", []))
        ]
    return resolved


def matching_profiles(profiles: dict[str, dict], rel_path: str, only: list[str] | None = None):
    names = only or list(profiles)
    return [n for n in names if (r := profiles[n].get("_match_re")) and r.search(rel_path)]


def parse_filename(profile: dict, rel_path: str) -> dict | None:
    base = rel_path.rsplit("/", 1)[-1]
    types = profile.get("field_types", {})
    for name, rx in profile.get("_filename_res", []):
        m = rx.match(base)
        if m:
            fields = {k: _CASTS[types.get(k, "str")](v) for k, v in m.groupdict().items()}
            fields["_pattern"] = name
            return fields
    return None
