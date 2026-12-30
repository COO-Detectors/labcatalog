"""Concept mappings: how one profile fills one concept. A mapping is a dict with exactly one
source key; the others are options.

  keyword: NAME            header card (primary HDU, or `scope: <EXTNAME regex>`; for a
                           qualified concept, one value per matching HDU, qualifier = EXTNAME);
                           a list of names: the first one an HDU has
  field: NAME              a path/filename field (after `derive:`)
  expr: "a + b / 1000"     arithmetic over keywords, field.X, concept.X (see expr.py)
  pattern: REGEX           every card whose keyword matches (in `scope`); qualifier = the group
                           named `q` (or group 1, or the keyword)
  table: EXTNAME           rows of a profile-declared table (`tables:`): `column:` value,
                           qualifier = the row key; `rows:` regex filters row keys
  plugin: NAME             a function an instrument plugin registered: fn(view) -> value,
                           {qualifier: value} or None
  sidecar: NAME            a profile-declared sidecar (`sidecars:`): the value at `path:` (dotted
                           keys, integers index lists) in its parsed data; for a qualified
                           concept a mapping or list there gives one value per key / index
  present: NAME            whether a profile-declared sidecar's file exists for the file (true /
                           false; a bool concept). Found in the scan's file list, so it works
                           when the sidecar's content is not fetched, and a sidecar declared
                           with `drop: all` is enough
  cases: [...]             an ordered list of {when: CONDITION, value: V}; the first entry whose
                           condition holds gives the value (V = a literal in the concept's unit,
                           or another mapping); an entry without `when` (last only) is the
                           default; {when: C, undecided: true} gives no value (still missing,
                           unlike no entry matching, which is empty by rule). A condition that
                           cannot be decided (it needs a missing name,
                           see expr.py) stops the list: no value, rather than a later case's

Options: unit (the source's unit, converted to the concept's), regex (the part of a text value to
use: group 1, or the whole match; no match = no value), map ({raw value: value}),
values ({value: meaning}: values of a text concept this profile uses beyond the vocabulary's
known ones; documentation and `check` only),
occurrence (first|last, for duplicated cards), fallback (another mapping, used when this one
gives no value, e.g. a header card missing from some frames and the run's sidecar), and
type/description/qualified when the profile defines the concept itself.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..model import Hdu, TableData
from ..sidecars import lookup as sidecar_lookup
from .expr import UNKNOWN, ExprError, Missing, compile_condition, compile_expr
from .units import convert
from .vocabulary import Concept, known_values

SOURCE_KEYS = ("keyword", "field", "expr", "pattern", "table", "plugin", "sidecar", "present",
               "cases")
OPTION_KEYS = {"unit", "map", "regex", "occurrence", "scope", "column", "rows", "path", "fallback",
               "type", "description", "qualified", "core", "values", "epoch", "format", "tz"}
UNDECIDED = object()  # a `cases:` entry with `undecided: true`
EPOCH_SCALE = {"s": 1, "ms": 1e3, "us": 1e6, "ns": 1e9}  # Unix time units for `epoch:`
FILE_LEVEL = -1  # hdu_index of a value that belongs to the whole file


class MappingError(ValueError):
    """A profile's concept mapping is invalid (reported at load, before any file is read)."""


class Empty(Missing):
    """A rule decided the file has no value (a `cases:` entry with value null, or no entry
    matched): stored as an explicit empty value, unlike Missing (nothing to decide from), so it
    is not reported as missing and a fallback is not tried."""


class BadValue(ValueError):
    """A source value cannot be turned into the concept's type (counted per concept)."""


@dataclass
class FileView:
    """What a mapping can read for one file."""
    fields: dict[str, Any]
    hdus: list[Hdu]
    tables: list[TableData] = field(default_factory=list)
    sidecars: Mapping[str, Any] = field(default_factory=dict)  # name -> parsed data
    present: Mapping[str, bool] = field(default_factory=dict)  # sidecar name -> file exists
    concept: Callable[[str], list[tuple[str, int, Any]]] | None = None

    def card(self, hdu: Hdu, keyword: str, occurrence: str = "first") -> Any:
        vals = [c.value for c in hdu.cards if c.keyword == keyword and c.vtype != "commentary"]
        if not vals:
            raise Missing(keyword)
        return vals[0] if occurrence == "first" else vals[-1]

    def scoped(self, scope: re.Pattern | None) -> list[Hdu]:
        if scope is None:
            return self.hdus[:1]
        return [h for h in self.hdus if h.index and scope.fullmatch(h.extname or "")]


Value = tuple[str, int, Any]  # (qualifier, hdu_index, value)


def _typed(c: Concept, v: Any) -> Any:
    if v is None:
        raise Missing(c.name)
    try:
        if c.type == "float":
            if isinstance(v, str):
                v = v.strip()
            return float(v)
        if c.type == "int":
            f = float(v.strip() if isinstance(v, str) else v)
            if f != int(f):
                raise ValueError("not an integer")
            return int(f)
        if c.type == "bool":
            if isinstance(v, str):
                s = v.strip().lower()
                if s in ("true", "t", "1", "yes"):
                    return True
                if s in ("false", "f", "0", "no"):
                    return False
                raise ValueError("not a boolean")
            return bool(v)
        if c.type == "datetime":
            if not isinstance(v, str):
                raise ValueError("not an ISO 8601 string")
            s = v.strip()
            if len(s) == 14 and s.isdigit():   # compact YYYYMMDDhhmmss, common in filenames
                return datetime.strptime(s, "%Y%m%d%H%M%S").isoformat()
            return datetime.fromisoformat(s.replace("Z", "+00:00")).isoformat()
        return v.strip() if isinstance(v, str) else str(v)
    except (TypeError, ValueError) as e:
        raise BadValue(f"{c.name}: {v!r}: {e}") from None


def _from_epoch(v: Any, unit: str) -> str:
    """Unix time (seconds since 1970-01-01 UTC, in `unit`) as a naive UTC ISO 8601 string,
    the form FITS DATE-OBS values take, so timestamps from both sort together."""
    try:
        t = float(v) / EPOCH_SCALE[unit]
        return datetime.fromtimestamp(t, UTC).replace(tzinfo=None).isoformat()
    except (TypeError, ValueError, OverflowError, OSError) as e:
        raise BadValue(f"{v!r} is not Unix time in {unit}: {e}") from None


def _to_utc(iso: str, tz) -> str:
    """A naive ISO time read as local time in `tz`, as naive UTC (an aware time is converted
    from its own offset)."""
    t = datetime.fromisoformat(iso)
    if t.tzinfo is None:
        t = t.replace(tzinfo=tz)
    return t.astimezone(UTC).replace(tzinfo=None).isoformat()


class ConceptMapping:
    """A compiled mapping for one concept."""

    def __init__(self, concept: Concept, m: Mapping[str, Any], functions: Mapping[str, Any]):
        self.concept, self.spec = concept, dict(m)
        keys = [k for k in SOURCE_KEYS if k in m]
        if len(keys) != 1:
            raise MappingError(f"{concept.name}: give exactly one of {', '.join(SOURCE_KEYS)} "
                               f"(got {keys or 'none'})")
        unknown = set(m) - set(SOURCE_KEYS) - OPTION_KEYS
        if unknown:
            raise MappingError(f"{concept.name}: unknown option(s) {sorted(unknown)}")
        self.kind, self.arg = keys[0], m[keys[0]]
        self.unit = m.get("unit", concept.unit)
        if (self.unit is None) != (concept.unit is None):
            raise MappingError(f"{concept.name}: concept unit {concept.unit!r}, source unit "
                               f"{self.unit!r}")
        try:
            convert(0.0, self.unit, concept.unit)
        except ValueError as e:
            raise MappingError(f"{concept.name}: {e}") from None
        self.vmap = m.get("map")
        self.keywords: list[str] = []
        if self.kind == "keyword":
            self.keywords = self.arg if isinstance(self.arg, list) else [self.arg]
            if not self.keywords or not all(isinstance(k, str) for k in self.keywords):
                raise MappingError(f"{concept.name}: `keyword` must be a name or a list of names")
        self.part: re.Pattern | None = None
        if m.get("regex") is not None:
            if self.kind == "cases":
                raise MappingError(f"{concept.name}: give `regex` inside a case's mapping")
            try:
                self.part = re.compile(str(m["regex"]))
            except re.error as e:
                raise MappingError(f"{concept.name}: regex: {e}") from None
        self.epoch = m.get("epoch")
        if self.epoch is not None:
            if concept.type != "datetime":
                raise MappingError(f"{concept.name}: `epoch` applies to datetime concepts only")
            if self.epoch not in EPOCH_SCALE:
                raise MappingError(f"{concept.name}: `epoch` must be one of "
                                   f"{', '.join(EPOCH_SCALE)} (got {self.epoch!r})")
        self.dt_format, self.tz = m.get("format"), None
        if (self.dt_format is not None or m.get("tz") is not None) and concept.type != "datetime":
            raise MappingError(f"{concept.name}: `format` and `tz` apply to datetime concepts only")
        if m.get("tz") is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                self.tz = ZoneInfo(str(m["tz"]))
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise MappingError(f"{concept.name}: unknown time zone {m['tz']!r} ({e}); on "
                                   "Windows install the tzdata package") from None
        try:
            self.known_values = dict(known_values(concept.name, concept.type, m.get("values")))
        except ValueError as e:
            raise MappingError(str(e)) from None
        self.occurrence = m.get("occurrence", "first")
        scope = m.get("scope")
        self.scope = re.compile(scope) if scope else None
        self.needs: set[str] = set()        # other concepts used (expr concept.X)
        self.fn = None
        if self.kind == "expr":
            try:
                self.eval, names = compile_expr(str(self.arg))
            except ExprError as e:
                raise MappingError(f"{concept.name}: {e}") from None
            self.names = set(names)
            self.needs = {n for ns, n in names if ns == "concept"}
        elif self.kind == "pattern":
            self.rx = re.compile(self.arg)
            if not concept.qualified:
                raise MappingError(f"{concept.name}: a pattern source needs a qualified concept")
        elif self.kind == "table":
            if "column" not in m:
                raise MappingError(f"{concept.name}: a table source needs `column:`")
            if not concept.qualified:
                raise MappingError(f"{concept.name}: a table source needs a qualified concept")
            self.rows = re.compile(m["rows"]) if m.get("rows") else None
        elif self.kind == "plugin":
            self.fn = functions.get(self.arg)  # None: plugin missing, warned by the resolver
        elif self.kind == "sidecar":
            if not m.get("path"):
                raise MappingError(f"{concept.name}: a sidecar source needs `path:`")
            self.path = str(m["path"]).split(".")
        elif self.kind == "present":
            if concept.type != "bool" or concept.qualified:
                raise MappingError(f"{concept.name}: a present source needs an unqualified "
                                   "bool concept")
        elif self.kind == "cases":
            # `unit` with `type` defines a profile concept's unit (literals are in it); on a
            # vocabulary concept it would wrongly suggest the literals get converted
            if "unit" in m and "type" not in m:
                raise MappingError(f"{concept.name}: give `unit` inside a case's mapping; "
                                   "literal case values are in the concept's unit")
            self.cases = self._compile_cases(concept, self.arg, functions)
            self.needs = {n for cond, _, _ in self.cases if cond
                          for ns, n in cond[1] if ns == "concept"}
        if "path" in m and self.kind != "sidecar":
            raise MappingError(f"{concept.name}: `path` only applies to sidecar")
        self.fallback: ConceptMapping | None = None
        if m.get("fallback") is not None:
            fb = m["fallback"]
            if not isinstance(fb, Mapping):
                raise MappingError(f"{concept.name}: `fallback` must be a mapping")
            defining = sorted({"type", "description", "qualified", "core"} & set(fb))
            if defining:
                raise MappingError(f"{concept.name}: a fallback cannot define the concept "
                                   f"({', '.join(defining)})")
            self.fallback = ConceptMapping(concept, fb, functions)
        if self.kind not in ("keyword", "pattern") and self.scope is not None:
            raise MappingError(f"{concept.name}: `scope` only applies to keyword and pattern")

    @staticmethod
    def _compile_cases(concept: Concept, spec: Any, functions: Mapping[str, Any]) -> list:
        """[(condition or None, literal, mapping or None)], checked at load. An entry
        `{when: C, undecided: true}` gives no value (counted missing, never empty by rule): what
        a rule cannot decide yet, e.g. a light source the files do not record; its literal is
        the UNDECIDED sentinel."""
        if not isinstance(spec, list) or not spec:
            raise MappingError(f"{concept.name}: `cases` must be a non-empty list")
        out: list[tuple[Any, Any, ConceptMapping | None]] = []
        for i, e in enumerate(spec):
            at = f"{concept.name}: cases[{i}]"
            if (not isinstance(e, Mapping) or len({"value", "undecided"} & set(e)) != 1
                    or set(e) - {"when", "value", "undecided"}
                    or ("undecided" in e and e["undecided"] is not True)):
                raise MappingError(f"{at}: an entry is {{when: CONDITION, value: V}} or "
                                   "{when: CONDITION, undecided: true} (when optional on the last)")
            cond = None
            if "when" in e:
                try:
                    cond = compile_condition(str(e["when"]))
                except ExprError as err:
                    raise MappingError(f"{at}: {err}") from None
            elif i != len(spec) - 1:
                raise MappingError(f"{at}: only the last entry may leave out `when`")
            if "undecided" in e:
                out.append((cond, UNDECIDED, None))
                continue
            v, sub = e["value"], None
            if isinstance(v, Mapping):
                defining = sorted({"type", "description", "qualified", "core"} & set(v))
                if defining:
                    raise MappingError(f"{at}: a case's mapping cannot define the concept "
                                       f"({', '.join(defining)})")
                try:
                    sub = ConceptMapping(concept, v, functions)
                except MappingError as err:
                    raise MappingError(f"{at}: {err}") from None
                v = None
            elif v is not None:
                try:
                    v = _typed(concept, v)
                except (BadValue, Missing) as err:
                    raise MappingError(f"{at}: {err}") from None
            out.append((cond, v, sub))
        return out

    def _children(self) -> list[ConceptMapping]:
        """The case mappings and the fallback (what this mapping can hand over to)."""
        kids = [sub for _, _, sub in getattr(self, "cases", []) if sub is not None]
        return kids + ([self.fallback] if self.fallback else [])

    @property
    def needs(self) -> set[str]:
        return self._needs | {n for k in self._children() for n in k.needs}

    @needs.setter
    def needs(self, value: set[str]) -> None:
        self._needs = set(value)

    @property
    def available(self) -> bool:
        """False when no source here can give values (a plugin not installed)."""
        if self.kind == "cases":
            own = any(sub is None or sub.available for _, _, sub in self.cases)
        else:
            own = not (self.kind == "plugin" and self.fn is None)
        return own or (self.fallback is not None and self.fallback.available)

    @property
    def sidecars(self) -> set[str]:
        """Names of the sidecars this mapping (with its cases and fallbacks) reads."""
        own = {str(self.arg)} if self.kind == "sidecar" else set()
        return own.union(*(k.sidecars for k in self._children()))

    @property
    def presence(self) -> set[str]:
        """Names of the sidecars whose presence this mapping (with its cases and fallbacks)
        reads."""
        own = {str(self.arg)} if self.kind == "present" else set()
        return own.union(*(k.presence for k in self._children()))

    def run_level(self, run_sidecars: set[str], run_concepts: set[str],
                  run_fields: frozenset[str] = frozenset()) -> bool:
        """True when every source here (cases and fallbacks included) reads only run-scope
        sidecars (their data or presence), directory fields, literals and run-level concepts:
        then every file of a run gets the same values, and they are stored once per run."""
        def run_names(names) -> bool:
            return all((ns == "concept" and n in run_concepts)
                       or (ns == "field" and n in run_fields) for ns, n in names)
        if self.kind in ("sidecar", "present"):
            own = str(self.arg) in run_sidecars
        elif self.kind == "field":
            own = str(self.arg) in run_fields
        elif self.kind == "expr":
            own = run_names(self.names)
        elif self.kind == "cases":
            own = all((cond is None or run_names(cond[1]))
                      and (sub is None or sub.run_level(run_sidecars, run_concepts, run_fields))
                      for cond, _, sub in self.cases)
        else:
            own = False
        return own and (self.fallback is None
                        or self.fallback.run_level(run_sidecars, run_concepts, run_fields))

    def sources(self) -> list[ConceptMapping]:
        """This mapping, its case mappings and its fallbacks."""
        return [self] + [s for k in self._children() for s in k.sources()]

    # -- evaluation -------------------------------------------------------------------------

    def values(self, view: FileView, errors: list[str] | None = None) -> list[Value]:
        """Typed, unit-converted values; [] when the file has no value (Missing). A value that
        cannot be typed is dropped and described in `errors` (the others are kept). With no
        value, the fallback is tried; this mapping's errors count only if it gives none either."""
        if self.fallback is None:
            return self._values(view, errors)
        mine: list[str] = []
        out = self._values(view, mine)
        if out:
            if errors is not None:
                errors.extend(mine)
            return out
        out = self.fallback.values(view, errors)
        if not out and errors is not None:
            errors[:0] = mine
        return out

    def _values(self, view: FileView, errors: list[str] | None = None) -> list[Value]:
        try:
            raw = self._raw(view)
        except Empty:
            return [("", FILE_LEVEL, None)]   # decided: no value
        except Missing:
            return []
        except BadValue as e:
            if errors is not None:
                errors.append(str(e))
            return []
        out = []
        for q, idx, v in raw:
            if self.part is not None and v is not None:
                found = self.part.fullmatch(str(v).strip())
                if not found or (found.groups() and found.group(1) is None):
                    continue
                v = found.group(1) if found.groups() else found.group()
            if self.vmap is not None and v in self.vmap:
                v = self.vmap[v]
            try:
                if self.epoch is not None and v is not None and not isinstance(v, str):
                    v = _from_epoch(v, self.epoch)
                elif self.dt_format is not None and isinstance(v, str):
                    try:
                        v = datetime.strptime(v.strip(), self.dt_format).isoformat()
                    except ValueError as e:
                        raise BadValue(f"{self.concept.name}: {v!r}: {e}") from None
                local = isinstance(v, str)  # `tz` reads text times; Unix time is UTC already
                v = _typed(self.concept, v)
                if self.tz is not None and local:
                    v = _to_utc(v, self.tz)
            except Missing:
                continue
            except BadValue as e:
                if errors is not None:
                    errors.append(f"{e}" + (f" [{q}]" if q else ""))
                continue
            if self.concept.type in ("float", "int") and self.unit != self.concept.unit:
                v = convert(float(v), self.unit, self.concept.unit)
            out.append((q, idx, v))
        return out

    def _card(self, view: FileView, hdu: Hdu) -> Any:
        """The first of the mapping's keywords the HDU has."""
        for k in self.keywords:
            try:
                return view.card(hdu, k, self.occurrence)
            except Missing:
                continue
        raise Missing(", ".join(self.keywords))

    def _raw(self, view: FileView) -> list[Value]:
        c, k = self.concept, self.kind
        if k == "field":
            if self.arg not in view.fields:
                raise Missing(self.arg)
            return [("", FILE_LEVEL, view.fields[self.arg])]
        if k == "keyword":
            hdus = view.scoped(self.scope)
            if c.qualified and self.scope is not None:
                out = []
                for h in hdus:
                    try:
                        out.append((h.extname or f"#{h.index}", h.index,
                                    self._card(view, h)))
                    except Missing:
                        pass
                return out
            for h in hdus:
                try:
                    return [("", FILE_LEVEL, self._card(view, h))]
                except Missing:
                    continue
            raise Missing(", ".join(self.keywords))
        if k == "pattern":
            out, seen = [], set()
            for h in view.scoped(self.scope):
                for card in h.cards:
                    m = self.rx.fullmatch(card.keyword)
                    if not m or card.vtype == "commentary":
                        continue
                    q = m.groupdict().get("q") or (m.group(1) if m.groups() else card.keyword)
                    if q not in seen:
                        seen.add(q)
                        out.append((q, FILE_LEVEL, card.value))
            return out
        if k == "table":
            # the same table often repeats (one per amplifier): first value per row key wins
            out, seen = [], set()
            col = self.spec["column"]
            for t in view.tables:
                if t.extname.upper() != str(self.arg).upper() or col not in t.columns:
                    continue
                j = 2 + t.columns.index(col)
                for row in t.rows:
                    q = str(row[0]).strip()
                    if not q or q in seen or (self.rows and not self.rows.fullmatch(q)):
                        continue
                    seen.add(q)
                    out.append((q, FILE_LEVEL, row[j]))
            return out
        if k == "expr":
            try:
                v = self.eval(_lookup(view))
            except (TypeError, ZeroDivisionError) as e:
                raise BadValue(f"{c.name}: {e}") from None
            if v is UNKNOWN:      # a condition used as a value, depending on a missing name
                raise Missing(str(self.arg))
            return [("", FILE_LEVEL, v)]
        if k == "cases":
            lk = _lookup(view)
            for cond, literal, sub in self.cases:
                if cond is not None:
                    r = cond[0](lk)
                    if r is UNKNOWN:
                        raise Missing("cases")  # undecided: no value, not a later case's
                    if not r:
                        continue
                if sub is None:
                    if literal is UNDECIDED:
                        raise Missing("cases")   # undecided: true
                    if literal is None:
                        raise Empty("cases")     # value: null
                    return [("", FILE_LEVEL, literal)]
                errs: list[str] = []
                vals = sub.values(view, errs)
                if not vals:
                    if errs:
                        raise BadValue(errs[0])
                    raise Missing("cases")
                return vals
            raise Empty("cases")                 # no entry matched
        if k == "plugin":
            if self.fn is None:
                raise Missing(self.arg)
            if not view.hdus:          # not extracted: plugins expect headers, so not called
                raise Missing(self.arg)
            r = self.fn(view)
            if r is None:
                raise Missing(self.arg)
            if isinstance(r, Mapping):
                return [(str(q), FILE_LEVEL, v) for q, v in r.items()]
            return [("", FILE_LEVEL, r)]
        if k == "present":
            if str(self.arg) not in view.present:
                raise Missing(str(self.arg))
            return [("", FILE_LEVEL, bool(view.present[str(self.arg)]))]
        if k == "sidecar":
            data = view.sidecars.get(str(self.arg))
            if data is None:
                raise Missing(str(self.arg))
            try:
                v = sidecar_lookup(data, self.path)
            except KeyError:
                raise Missing(".".join(self.path)) from None
            if isinstance(v, Mapping):
                if not c.qualified:
                    raise BadValue(f"{c.name}: {'.'.join(self.path)} is a mapping; a qualified "
                                   "concept is needed")
                return [(str(q), FILE_LEVEL, x) for q, x in v.items()]
            if isinstance(v, list):
                if not c.qualified:
                    raise BadValue(f"{c.name}: {'.'.join(self.path)} is a list; a qualified "
                                   "concept is needed")
                return [(str(i), FILE_LEVEL, x) for i, x in enumerate(v)]
            return [("", FILE_LEVEL, v)]
        raise Missing(k)


def _missing(name: str):
    raise Missing(name)


def _lookup(view: FileView) -> Callable[[str, str], Any]:
    """Name lookup for expressions and conditions: primary keyword, field.X, concept.X."""
    def lookup(ns: str, name: str) -> Any:
        if ns == "field":
            if name not in view.fields:
                raise Missing(name)
            return view.fields[name]
        if ns == "concept":
            vals = view.concept(name) if view.concept else []
            if not vals:
                raise Missing(name)
            return vals[0][2]
        return view.card(view.hdus[0], name) if view.hdus else _missing(name)
    return lookup
