"""Safe expressions for derived concepts and conditions, e.g. `exp_s + exp_ms / 1000` or
`concept.lamp_on == 1 and concept.lamp_current > 0`.

Parsed once with `ast` into a closure. Allowed: numbers, quoted text, true/false (`True`,
`False`), + - * /, unary minus, parentheses, min/max/abs/round, comparisons (== != < <= > >=,
chains like `0 < x < 5`), `in` / `not in` with a literal tuple or list, and `and` / `or` /
`not`, and coalesce(a, b, ...) = the first argument that has a value. Names are looked up
through a callback, so what a name means (header keyword, path field, other concept) is decided
by the caller:
  NAME            a header keyword of the primary HDU
  field.NAME      a path/filename field
  concept.NAME    another concept of the same file
  kw("DATE-OBS")  a keyword that is not a valid identifier

Arithmetic needs every name: a missing one leaves the result unset (Missing). Conditions use
three-valued logic instead: a comparison with a missing name is *unknown*, `x or unknown` is
true when x is true, `x and unknown` is false when x is false, anything else with unknown stays
unknown. So `concept.led_on == 1 or concept.plan_led` is true for a frame that only has the
second, and unknown (not false) for a frame that has neither recorded. Where a missing name
should count as a value, say so: `coalesce(concept.led_on, 0) == 1` is false when led_on was
never recorded.

Text compares as text (stripped); a number compared with text that reads as a number (padded
DAQ strings such as ' 1') compares as numbers. A bare name used as a condition is true when it
is a non-zero number, true/false text, or other non-empty text.
"""
from __future__ import annotations

import ast
import operator
from collections.abc import Callable
from typing import Any

Lookup = Callable[[str, str], Any]  # (namespace, name) -> value; raises Missing

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv}
_FUNCS: dict[str, Callable[..., Any]] = {"min": min, "max": max, "abs": abs, "round": round}
NAMESPACES = ("field", "concept")
ALLOWED = ("numbers, text, True/False, + - * /, min/max/abs/round, comparisons, in (...), "
           "and/or/not, coalesce(...), names, field.X, concept.X, kw('X')")


class ExprError(ValueError):
    """The expression is not allowed or not well formed (a profile error)."""


class Missing(LookupError):
    """A name has no value for this file: the concept is left unset, not an error."""


class _Unknown:
    """A condition whose truth cannot be decided (it depends on a missing name)."""

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()


def _num(v: Any) -> float:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str):  # numbers stored as padded strings are common in DAQ headers
        try:
            return float(v.strip())
        except ValueError:
            pass
    raise TypeError(f"not a number: {v!r}")


def truth(v: Any) -> bool:
    """A value used as a condition."""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "t", "yes"):
            return True
        if s in ("false", "f", "no", ""):
            return False
        try:
            return float(s) != 0
        except ValueError:
            return True
    return bool(v)


def _eq(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    if isinstance(a, str) or isinstance(b, str):
        try:
            return _num(a) == _num(b)
        except TypeError:
            return False  # text that is not a number never equals a number
    return a == b


def _in(a: Any, items: tuple) -> bool:
    return any(_eq(a, x) for x in items)


_CMP = {ast.Eq: _eq, ast.NotEq: lambda a, b: not _eq(a, b),
        ast.Lt: lambda a, b: _num(a) < _num(b), ast.LtE: lambda a, b: _num(a) <= _num(b),
        ast.Gt: lambda a, b: _num(a) > _num(b), ast.GtE: lambda a, b: _num(a) >= _num(b),
        ast.In: _in, ast.NotIn: lambda a, b: not _in(a, b)}


def _known(f: Callable[[Lookup], Any], lk: Lookup) -> Any:
    """f's value, or UNKNOWN where a name it needs is missing."""
    try:
        return f(lk)
    except Missing:
        return UNKNOWN


def compile_expr(text: str) -> tuple[Callable[[Lookup], Any], set[tuple[str, str]]]:
    """(evaluate(lookup), names used as (namespace, name)); namespace '' is a header keyword.
    evaluate raises Missing when arithmetic needs a missing name; a condition returns True,
    False or UNKNOWN."""
    try:
        tree = ast.parse(text, mode="eval").body
    except SyntaxError as e:
        raise ExprError(f"{text!r}: {e.msg}") from None
    names: set[tuple[str, str]] = set()

    def literal_items(n: ast.AST) -> tuple:
        if isinstance(n, (ast.Tuple, ast.List)) and all(
                isinstance(e, ast.Constant) and isinstance(e.value, (int, float, str))
                for e in n.elts):
            return tuple(e.value for e in n.elts if isinstance(e, ast.Constant))
        raise ExprError(f"{text!r}: `in` needs a literal tuple or list, not "
                        f"{ast.unparse(n)!r}")

    def const(v: Any) -> Callable[[Lookup], Any]:
        return lambda lk: v

    def name(ns: str, k: str) -> Callable[[Lookup], Any]:
        names.add((ns, k))
        return lambda lk: lk(ns, k)

    def build(n: ast.AST) -> Callable[[Lookup], Any]:
        if isinstance(n, ast.Constant) and isinstance(n.value, (bool, int, float, str)):
            return const(n.value)
        if isinstance(n, ast.Name):
            if n.id in ("True", "False"):  # already Constants in Python 3; kept for clarity
                return const(n.id == "True")
            return name("", n.id)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                and n.value.id in NAMESPACES:
            return name(n.value.id, n.attr)
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            f, a, b = _BIN[type(n.op)], build(n.left), build(n.right)
            return lambda lk: f(_num(a(lk)), _num(b(lk)))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            a, neg = build(n.operand), isinstance(n.op, ast.USub)
            return (lambda lk: -_num(a(lk))) if neg else (lambda lk: _num(a(lk)))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            a = build(n.operand)

            def neg_(lk):
                v = _known(a, lk)
                return UNKNOWN if v is UNKNOWN else not truth(v)
            return neg_
        if isinstance(n, ast.BoolOp):
            parts, is_and = [build(v) for v in n.values], isinstance(n.op, ast.And)

            def boolop(lk):
                unknown = False
                for p in parts:
                    v = _known(p, lk)
                    if v is UNKNOWN:
                        unknown = True
                    elif truth(v) != is_and:
                        return not is_and   # a false operand of and / true operand of or
                return UNKNOWN if unknown else is_and
            return boolop
        if isinstance(n, ast.Compare):
            ops, terms = [], [build(n.left)]
            for op, right in zip(n.ops, n.comparators, strict=True):
                if type(op) not in _CMP:
                    raise ExprError(f"{text!r}: {type(op).__name__} is not allowed")
                if isinstance(op, (ast.In, ast.NotIn)):
                    terms.append(const(literal_items(right)))
                else:
                    terms.append(build(right))
                ops.append(_CMP[type(op)])

            def compare(lk):
                vals = [_known(t, lk) for t in terms]
                if any(v is UNKNOWN for v in vals):
                    return UNKNOWN
                try:
                    return all(op(vals[i], vals[i + 1]) for i, op in enumerate(ops))
                except TypeError:
                    return False   # ordering text that is not a number: never true
            return compare
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and not n.keywords:
            if n.func.id == "kw" and len(n.args) == 1 and isinstance(n.args[0], ast.Constant) \
                    and isinstance(n.args[0].value, str):
                return name("", n.args[0].value)
            if n.func.id == "coalesce" and n.args:
                args = [build(a) for a in n.args]

                def coalesce(lk):
                    for a in args:
                        v = _known(a, lk)
                        if v is not UNKNOWN:
                            return v
                    raise Missing("coalesce")
                return coalesce
            if n.func.id in _FUNCS:
                fn, args = _FUNCS[n.func.id], [build(a) for a in n.args]
                return lambda lk: fn(*(_num(a(lk)) for a in args))
        raise ExprError(f"{text!r}: {ast.unparse(n)!r} is not allowed ({ALLOWED})")

    return build(tree), names


def compile_condition(text: str) -> tuple[Callable[[Lookup], bool | _Unknown],
                                          set[tuple[str, str]]]:
    """A condition: evaluate(lookup) -> True, False or UNKNOWN (never raises Missing)."""
    f, names = compile_expr(text)

    def cond(lk: Lookup) -> bool | _Unknown:
        v = _known(f, lk)
        return v if v is UNKNOWN else truth(v)
    return cond, names
