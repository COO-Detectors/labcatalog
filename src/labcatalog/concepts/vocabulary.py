"""The concept vocabulary (concepts.yml shipped with labcatalog, optionally extended by a
deployment's own file) plus the concepts a profile defines for itself."""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .units import check

NAME = re.compile(r"[a-z][a-z0-9_]*")
TYPES = ("str", "int", "float", "bool", "datetime")
DEFAULT_FILE = Path(__file__).with_name("concepts.yml")


@dataclass(frozen=True)
class Concept:
    name: str
    type: str
    unit: str | None = None
    core: bool = False
    qualified: bool = False
    description: str | None = None
    obs_info: str | None = None
    origin: str = "vocabulary"        # 'vocabulary' or the profile that defined it
    range: tuple[float, float] | None = None   # plausible [low, high], for `labcatalog check`
    values: tuple[tuple[str, str | None], ...] = ()  # known text values and their meanings

    @classmethod
    def from_dict(cls, name: str, d: Mapping[str, Any], origin: str = "vocabulary") -> Concept:
        if not NAME.fullmatch(name):
            raise ValueError(f"concept name {name!r}: use lower_case letters, digits, _")
        t = d.get("type")
        if t not in TYPES:
            raise ValueError(f"concept {name!r}: type must be one of {TYPES}, not {t!r}")
        unit = d.get("unit")
        if unit is not None and t not in ("float", "int"):
            raise ValueError(f"concept {name!r}: only numeric concepts have a unit")
        rng = d.get("range")
        if rng is not None:
            if t not in ("float", "int") or not (
                    isinstance(rng, list) and len(rng) == 2
                    and all(isinstance(x, (int, float)) for x in rng) and rng[0] < rng[1]):
                raise ValueError(f"concept {name!r}: range must be [low, high] of a numeric concept")
            rng = (float(rng[0]), float(rng[1]))
        return cls(name, t, unit, bool(d.get("core")), bool(d.get("qualified")),
                   d.get("description"), d.get("obs_info"), origin, rng,
                   known_values(name, t, d.get("values")))

    def as_dict(self) -> dict[str, Any]:
        """What defines the concept's values (it goes into mapping hashes). `range` and
        `values` are left out: they only feed `labcatalog check` and documentation, so editing
        them re-resolves nothing."""
        return {k: v for k, v in self.__dict__.items()
                if v not in (None, False, ()) and k not in ("range", "values")}


def known_values(concept: str, type_: str, spec: Any) -> tuple[tuple[str, str | None], ...]:
    """A `values:` mapping (value -> what it means) of a text concept, checked. Known values
    are open: other values are allowed, and `labcatalog check` reports them."""
    if spec is None:
        return ()
    if type_ != "str":
        raise ValueError(f"concept {concept!r}: only text concepts list known `values`")
    if not isinstance(spec, Mapping) or not all(
            isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in spec.items()):
        raise ValueError(f"concept {concept!r}: `values` maps each value to its meaning "
                         "(text)")
    return tuple((k, v) for k, v in spec.items())


class Vocabulary(Mapping[str, Concept]):
    def __init__(self, concepts: Mapping[str, Concept]):
        self._c = dict(concepts)

    @classmethod
    def load(cls, *extra: Path | str | None) -> Vocabulary:
        """The shipped vocabulary, then each extra file (which may add concepts, not redefine)."""
        out: dict[str, Concept] = {}
        for p in (DEFAULT_FILE, *(e for e in extra if e)):
            d = yaml.safe_load(Path(p).read_text()) or {}
            for name, cd in (d.get("concepts") or {}).items():
                if name in out:
                    raise ValueError(f"{p}: concept {name!r} is already defined")
                out[name] = Concept.from_dict(name, cd)
        return cls(out)

    def with_profile(self, profile: str, mapping: Mapping[str, Any]) -> Vocabulary:
        """This vocabulary plus the concepts a profile defines (a mapping that gives `type`).
        A profile may not redefine a vocabulary concept, only map it."""
        out = dict(self._c)
        for name, m in mapping.items():
            if not isinstance(m, Mapping) or "type" not in m:
                continue
            if name in self._c:
                raise ValueError(f"profile {profile}: concept {name!r} is in the vocabulary; "
                                 "map it without `type`")
            out[name] = Concept.from_dict(name, m, origin=profile)
        return Vocabulary(out)

    def check_unit(self, name: str, unit: str | None) -> None:
        check(unit, self._c[name].unit)

    def __getitem__(self, k: str) -> Concept:
        return self._c[k]

    def __iter__(self) -> Iterator[str]:
        return iter(self._c)

    def __len__(self) -> int:
        return len(self._c)
