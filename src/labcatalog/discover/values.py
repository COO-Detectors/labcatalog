"""Stateless helpers for interpreting header values: generic FITS conventions and statistics only.
No instrument knowledge: keyword names are never special-cased except FITS-standard structural
keywords."""
from __future__ import annotations

import json
import re
from collections import Counter

_STRUCTURAL = re.compile(
    r"^(SIMPLE|BITPIX|NAXIS\d*|EXTEND|XTENSION|PCOUNT|GCOUNT|GROUPS|TFIELDS|THEAP|"
    r"T(TYPE|FORM|UNIT|NULL|SCAL|ZERO|DISP|DIM|BCOL)\d+|BSCALE|BZERO|BLANK|CHECKSUM|DATASUM|"
    r"EXTNAME|EXTVER|EXTLEVEL|END|"
    r"ZIMAGE|ZSIMPLE|ZEXTEND|ZTENSION|ZBITPIX|ZNAXIS\d*|ZTILE\d+|ZCMPTYPE|ZNAME\d+|ZVAL\d+|"
    r"ZMASKCMP|ZQUANTIZ|ZDITHER0|ZBLANK|ZBLOCKED|ZPCOUNT|ZGCOUNT|ZHECKSUM|ZDATASUM|ZSCALE|ZZERO)$"
)
_INT = re.compile(r"^[+-]?\d+$")
_FLOAT = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eEdD][+-]?\d+)?$")
_BOOLSTR = {"true": True, "false": False, "t": True, "f": False}
DATETIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:?\d{2}(:?\d{2}(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?$")
# Generic unit hints: a FITS-convention "[unit]" comment, or a unit token at the end of the name.
_COMMENT_UNIT = re.compile(r"^\s*\[([^\]]+)\]|\[([^\]]+)\]\s*$")
_NAME_UNITS = [(re.compile(p, re.I), u) for p, u in (
    (r"(_|(?<=[a-z]))msecs?$|_ms$", "ms"), (r"(_|(?<=[a-z]))secs?$|_s$", "s"),
    (r"_us$", "us"), (r"_ns$", "ns"), (r"(_|(?<=[a-z]))pct$|_percent$", "%"),
)]


def is_structural(kw: str) -> bool:
    return bool(_STRUCTURAL.match(kw))


def classify(vtype: str, value) -> str:
    """Value class: the stored vtype, refined for strings that look typed ('str:int', ...)."""
    if vtype != "str":
        return vtype
    v = value.strip()
    if v == "":
        return "str:empty"
    if _INT.match(v):
        return "str:int"
    if _FLOAT.match(v):
        return "str:float"
    if v.lower() in _BOOLSTR:
        return "str:bool"
    if DATETIME.match(v):
        return "str:datetime"
    return "str"


def norm(value):
    """Normalise for comparisons across types: numbers (and numeric strings) -> float,
    booleans (and 'True'/'F' strings) -> 'True'/'False', everything else -> str."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        v = value.strip()
        if _INT.match(v) or _FLOAT.match(v):
            return float(v.replace("d", "e").replace("D", "E"))
        if v.lower() in _BOOLSTR:
            return str(_BOOLSTR[v.lower()])
        return v
    return json.dumps(value)


def infer_type(classes: Counter) -> tuple[str, bool]:
    """(type, coerce): coerce=True when the value is stored as a string but is really typed."""
    c = set(classes) - {"str:empty", "undef"}
    if not c:
        return "empty", False
    if c <= {"int"}:
        return "int", False
    if c <= {"int", "float"}:
        return "float", False
    if c <= {"bool"}:
        return "bool", False
    if c <= {"str:int"}:
        return "int", True
    if c <= {"str:int", "str:float"}:
        return "float", True
    if c <= {"str:bool"}:
        return "bool", True
    # Same value stored natively in some files and as a string in others.
    if c <= {"int", "str:int"}:
        return "int", True
    if c <= {"int", "float", "str:int", "str:float"}:
        return "float", True
    if c <= {"bool", "str:bool"}:
        return "bool", True
    if c <= {"str:datetime"}:
        return "datetime", False
    if all(x.startswith("str") for x in c):
        return "str", False
    return "mixed", False


def guess_unit(keyword: str, comments: Counter) -> str | None:
    for comment, _ in comments.most_common(3):
        m = _COMMENT_UNIT.search(comment or "")
        if m:
            return (m[1] or m[2]).strip()
    for rx, unit in _NAME_UNITS:
        if rx.search(keyword):
            return unit
    return None


def field_name(keyword: str) -> str:
    """A profile field name for a keyword (lower snake case)."""
    return re.sub(r"[^0-9a-zA-Z]+", "_", keyword).strip("_").lower() or "kw"


def natural_key(name: str):
    """Sort key that puts #2 before #10 and Segment2 before Segment10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def tidy_number(x: float):
    """Whole floats as int for readable YAML."""
    return int(x) if float(x).is_integer() and abs(x) < 2**53 else x
