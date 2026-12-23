"""Unit conversion for concept values: a small table of linear (and one affine) conversions to the
units the vocabulary uses. Generic physics only; which unit an instrument writes is profile data."""
from __future__ import annotations

# unit -> (dimension, scale, offset): canonical = value * scale + offset
_UNITS: dict[str, tuple[str, float, float]] = {
    "s": ("time", 1.0, 0.0), "ms": ("time", 1e-3, 0.0), "us": ("time", 1e-6, 0.0),
    "min": ("time", 60.0, 0.0), "h": ("time", 3600.0, 0.0),
    "K": ("temperature", 1.0, 0.0), "degC": ("temperature", 1.0, 273.15),
    "V": ("voltage", 1.0, 0.0), "mV": ("voltage", 1e-3, 0.0), "kV": ("voltage", 1e3, 0.0),
    "A": ("current", 1.0, 0.0), "mA": ("current", 1e-3, 0.0), "uA": ("current", 1e-6, 0.0),
    "nA": ("current", 1e-9, 0.0),
    "m": ("length", 1.0, 0.0), "um": ("length", 1e-6, 0.0), "nm": ("length", 1e-9, 0.0),
    "Angstrom": ("length", 1e-10, 0.0),
}


class UnitError(ValueError):
    pass


def check(src: str | None, dst: str | None) -> None:
    """Raise UnitError unless src converts to dst (same unit, or both known, same dimension)."""
    if src is None or dst is None or src == dst:
        return
    if src not in _UNITS or dst not in _UNITS:
        raise UnitError(f"cannot convert {src!r} to {dst!r} (known: {', '.join(_UNITS)})")
    if _UNITS[src][0] != _UNITS[dst][0]:
        raise UnitError(f"cannot convert {src!r} ({_UNITS[src][0]}) to {dst!r} ({_UNITS[dst][0]})")


def convert(value: float, src: str | None, dst: str | None) -> float:
    if src is None or dst is None or src == dst:
        return value
    check(src, dst)
    _, s1, o1 = _UNITS[src]
    _, s2, o2 = _UNITS[dst]
    return ((value * s1 + o1) - o2) / s2
