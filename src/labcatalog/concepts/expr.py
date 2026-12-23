"""Safe arithmetic expressions for derived concepts, e.g. `integrate_s + integrate_ms / 1000`.

Parsed once with `ast` into a closure; only numbers, + - * /, unary minus, parentheses and
min/max/abs/round are allowed. Names are looked up through a callback, so what a name means
(header keyword, path field, other concept) is decided by the caller:
  NAME            a header keyword of the primary HDU
  field.NAME      a path/filename field
  concept.NAME    another concept of the same file
  kw("MJD-0BS")   a keyword that is not a valid identifier
"""
from __future__ import annotations

import ast
import operator
from collections.abc import Callable
from typing import Any

Lookup = Callable[[str, str], Any]  # (namespace, name) -> value; raises Missing

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv}
_FUNCS = {"min": min, "max": max, "abs": abs, "round": round}
NAMESPACES = ("field", "concept")


class ExprError(ValueError):
    """The expression is not allowed or not well formed (a profile error)."""


class Missing(LookupError):
    """A name has no value for this file: the concept is left unset, not an error."""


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


def compile_expr(text: str) -> tuple[Callable[[Lookup], float], set[tuple[str, str]]]:
    """(evaluate(lookup), names used as (namespace, name)); namespace '' is a header keyword."""
    try:
        tree = ast.parse(text, mode="eval").body
    except SyntaxError as e:
        raise ExprError(f"{text!r}: {e.msg}") from None
    names: set[tuple[str, str]] = set()

    def build(n: ast.AST) -> Callable[[Lookup], float]:
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) \
                and not isinstance(n.value, bool):
            v = n.value
            return lambda lk: v
        if isinstance(n, ast.Name):
            names.add(("", n.id))
            return lambda lk, k=n.id: _num(lk("", k))
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) \
                and n.value.id in NAMESPACES:
            names.add((n.value.id, n.attr))
            return lambda lk, ns=n.value.id, k=n.attr: _num(lk(ns, k))
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            f, a, b = _BIN[type(n.op)], build(n.left), build(n.right)
            return lambda lk: f(a(lk), b(lk))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.USub, ast.UAdd)):
            a, neg = build(n.operand), isinstance(n.op, ast.USub)
            return (lambda lk: -a(lk)) if neg else a
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and not n.keywords:
            if n.func.id == "kw" and len(n.args) == 1 and isinstance(n.args[0], ast.Constant) \
                    and isinstance(n.args[0].value, str):
                k = n.args[0].value
                names.add(("", k))
                return lambda lk: _num(lk("", k))
            if n.func.id in _FUNCS:
                f, args = _FUNCS[n.func.id], [build(a) for a in n.args]
                return lambda lk: f(*(a(lk) for a in args))
        raise ExprError(f"{text!r}: {ast.unparse(n)!r} is not allowed "
                        "(numbers, + - * /, min/max/abs/round, names, field.X, concept.X, kw('X'))")

    return build(tree), names
