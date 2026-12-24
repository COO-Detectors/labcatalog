"""Per-run overrides: concept values a profile sets for named runs, for what the instrument never
recorded or recorded wrongly (a run whose directory says superflat but that projected a test
pattern; a frame series whose header flags contradict what a person saw in the images).

    overrides:
      - runs: [Oxford/CCD/E2V-CCD250-034/sflat_550/1/20201118-163730]
        set: {illumination_pattern: mtf}
        why: "notes 'gate width USAF': USAF target through the projection system (frames
              checked by eye 2026-12-24)"

`runs` are run keys (repo-relative run directories, as in the `run_key` columns); `*` and `?`
are glob wildcards (`*` also crosses `/`). `set` gives values in the concept's own unit, for
vocabulary concepts or concepts the profile defines; `null` clears the value. Only unqualified
concepts can be overridden. `why` is required: it is shown next to the value (catalog table
`run_override`, Datasette run pages), so a reader can tell a recorded value from a corrected one.
Later entries win over earlier ones. An entry that matches no run is reported as a warning.

Overrides are instrument knowledge like any mapping; they live in the profile, are versioned
with it, and a file's stored hash covers the overrides that match its run, so editing one entry
re-resolves only the runs it names.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from .expr import Missing
from .sources import BadValue, MappingError, _typed
from .vocabulary import Vocabulary

KEYS = {"runs", "set", "why"}


@dataclass(frozen=True)
class Override:
    runs: tuple[str, ...]
    values: tuple[tuple[str, Any], ...]   # (concept, typed value, or None = clear)
    why: str

    def matches(self, run_key: str) -> bool:
        return any(fnmatchcase(run_key, p) for p in self.runs)

    def key(self) -> list:
        """What identifies the entry in hashes and warnings."""
        return [list(self.runs), [[c, v] for c, v in self.values], self.why]


def compile_overrides(where: str, spec: Any, vocab: Vocabulary) -> tuple[Override, ...]:
    """Check a profile's `overrides:` against its concepts (errors before any file is read)."""
    if spec is None:
        return ()
    if not isinstance(spec, list):
        raise MappingError(f"{where}: `overrides` must be a list of entries")
    out = []
    for i, e in enumerate(spec):
        at = f"{where}: overrides[{i}]"
        if not isinstance(e, Mapping):
            raise MappingError(f"{at}: an entry must be a mapping (runs, set, why)")
        unknown = set(e) - KEYS
        if unknown:
            raise MappingError(f"{at}: unknown key(s) {sorted(unknown)}")
        runs = e.get("runs")
        if isinstance(runs, str):
            runs = [runs]
        if not runs or not isinstance(runs, list) or not all(isinstance(r, str) and r
                                                             for r in runs):
            raise MappingError(f"{at}: `runs` must be a run key or a list of them")
        why = e.get("why")
        if not isinstance(why, str) or not why.strip():
            raise MappingError(f"{at}: `why` is required (it is shown next to the value)")
        values = e.get("set")
        if not isinstance(values, Mapping) or not values:
            raise MappingError(f"{at}: `set` must map concepts to values")
        typed = []
        for name, v in values.items():
            c = vocab.get(name)
            if c is None:
                raise MappingError(f"{at}: unknown concept {name!r}")
            if c.qualified:
                raise MappingError(f"{at}: {name} is qualified; only unqualified concepts can "
                                   "be overridden")
            if v is not None:
                try:
                    v = _typed(c, v)
                except (BadValue, Missing) as err:
                    raise MappingError(f"{at}: {err}") from None
            typed.append((name, v))
        out.append(Override(tuple(runs), tuple(typed), " ".join(why.split())))
    return tuple(out)


def merged(overrides: tuple[Override, ...]) -> dict[str, tuple[Any, str]]:
    """concept -> (value, why) of the given (matching) entries; later entries win."""
    out: dict[str, tuple[Any, str]] = {}
    for o in overrides:
        for c, v in o.values:
            out[c] = (v, o.why)
    return out
