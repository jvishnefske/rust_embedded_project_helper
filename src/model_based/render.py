"""Rendering one expression AST into Rust, C and Python.

Rust is the target this project GENERATES; C and Python are rendered so the
same equation can be READ in whichever language the reviewer thinks in, and so
the claim that the language is agnostic is checkable rather than asserted. The
Python rendering is checked against the interpreter in `expr.evaluate`, which
is what keeps the three from drifting.

Two things make the emitters more than a string substitution:

  - PRECEDENCE IS PER LANGUAGE. `!`/`not` binds tighter than comparison in
    C and Rust and looser than it in Python, so a shared table would emit
    `not x < 1` for `(!x) < 1`. Each backend carries its own.
  - THE CONDITIONAL HAS NO SHARED SPELLING. `a ? b : c` in C, `if a { b }
    else { c }` in Rust, `b if a else c` in Python. It is the clearest case of
    why the model holds an AST rather than a string.

The Rust rendering targets `no_std`, so every transcendental goes through
`libm`; `expr.needs_libm` reports when the generated crate therefore needs the
dependency. Predicates (`isnan`) stay in `core` as methods.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable

from model_based.expr import (
    CONSTANTS,
    FUNCTIONS,
    Binary,
    Call,
    Cond,
    Const,
    ExprError,
    Node,
    Num,
    Unary,
    Var,
    parse,
    single,
)

VarRenderer = Callable[[str], str]


def rust_float(value: float) -> str:
    """A Rust ``f32`` literal.

    ``repr`` yields Rust-compatible syntax for every float in `f32` range; the
    non-finite cases, and anything that rounds to one in `f32`, have no
    literal syntax in Rust at all and are named.
    """
    value = float(value)
    if math.isnan(value):
        return "f32::NAN"
    if value == float("inf"):
        return "f32::INFINITY"
    if value == float("-inf"):
        return "f32::NEG_INFINITY"
    if math.isinf(single(value)):
        # Finite as an `f64` but past `f32::MAX`: rustc refuses the literal
        # (`overflowing_literals` is deny-by-default), and the value the
        # generated code would hold is the infinity `single` rounds it to.
        return "f32::INFINITY" if value > 0 else "f32::NEG_INFINITY"
    text = repr(value)
    return text if ("." in text or "e" in text or "E" in text) else text + ".0"


@dataclass(frozen=True)
class Backend:
    name: str
    binary: dict[str, tuple[str, int]]  # op -> (spelling, precedence)
    logical_not: tuple[str, int]        # (spelling, precedence)
    negate_prec: int
    number: Callable[[float], str]
    constant: Callable[[str], str]
    call: Callable[[str], str]          # function name -> template
    conditional: Callable[[str, str, str], str]
    #: Comparisons do not nest in this language's sense: Python CHAINS them
    #: (`a < b == c` is `a < b and b == c`) and Rust refuses the chain
    #: outright. Either way a comparison whose operand is a comparison at the
    #: same precedence needs parentheses on BOTH sides, not just the right.
    comparisons_associate: bool = True
    #: A conditional inside a conditional. Python's `b if a else c` and C's
    #: `a ? b : c` both read an unparenthesised nested one differently from
    #: the tree (`a ? (b ? c : d) : e` came out as `c if b else d if a else
    #: e`, which Python reads as `c if b else (d if a else e)`). Rust's braces
    #: make it unambiguous, and rustc warns about parentheses there.
    parenthesise_nested_conditionals: bool = True


_C_BINARY = {
    "||": ("||", 1), "&&": ("&&", 2),
    "==": ("==", 3), "!=": ("!=", 3),
    "<": ("<", 4), ">": (">", 4), "<=": ("<=", 4), ">=": (">=", 4),
    "+": ("+", 5), "-": ("-", 5), "*": ("*", 6), "/": ("/", 6),
}

_RUST_BINARY = {
    "||": ("||", 1), "&&": ("&&", 2),
    "==": ("==", 3), "!=": ("!=", 3),
    "<": ("<", 3), ">": (">", 3), "<=": ("<=", 3), ">=": (">=", 3),
    "+": ("+", 4), "-": ("-", 4), "*": ("*", 5), "/": ("/", 5),
}

_PY_BINARY = {
    "||": ("or", 1), "&&": ("and", 2),
    "==": ("==", 4), "!=": ("!=", 4),
    "<": ("<", 4), ">": (">", 4), "<=": ("<=", 4), ">=": (">=", 4),
    "+": ("+", 5), "-": ("-", 5), "*": ("*", 6), "/": ("/", 6),
}


RUST = Backend(
    name="rust",
    binary=_RUST_BINARY,
    logical_not=("!", 6),
    negate_prec=6,
    number=rust_float,
    constant=lambda name: CONSTANTS[name].rust,
    call=lambda name: FUNCTIONS[name].rust,
    conditional=lambda t, a, b: f"if {t} {{ {a} }} else {{ {b} }}",
    comparisons_associate=False,
    parenthesise_nested_conditionals=False,
)

C = Backend(
    name="c",
    binary=_C_BINARY,
    logical_not=("!", 7),
    negate_prec=7,
    number=lambda v: repr(float(v)),
    constant=lambda name: CONSTANTS[name].c,
    call=lambda name: FUNCTIONS[name].c,
    conditional=lambda t, a, b: f"{t} ? {a} : {b}",
)

PYTHON = Backend(
    name="python",
    binary=_PY_BINARY,
    logical_not=("not ", 3),
    negate_prec=7,
    number=lambda v: repr(float(v)),
    constant=lambda name: CONSTANTS[name].py,
    call=lambda name: FUNCTIONS[name].py,
    conditional=lambda t, a, b: f"{a} if {t} else {b}",
    comparisons_associate=False,
)

BACKENDS: dict[str, Backend] = {b.name: b for b in (RUST, C, PYTHON)}

_CONDITIONAL_PREC = 0  # looser than every operator, so it is always parenthesised
_COMPARISONS = frozenset({"==", "!=", "<", ">", "<=", ">="})


def render(node: Node, backend: Backend, var: VarRenderer | None = None) -> str:
    """Renders an expression, parenthesising only where precedence requires it."""
    text, _ = _render(node, backend, var or (lambda name: name))
    return text


def _render(node: Node, be: Backend, var: VarRenderer) -> tuple[str, int]:
    """Returns (text, precedence-of-the-outermost-operator)."""
    top = 99
    if isinstance(node, Num):
        return be.number(node.value), top
    if isinstance(node, Const):
        return be.constant(node.name), top
    if isinstance(node, Var):
        return var(node.name), top
    if isinstance(node, Call):
        args = [render(a, be, var) for a in node.args]
        return be.call(node.name).format(*args), top
    if isinstance(node, Unary):
        if node.op == "!":
            spelling, prec = be.logical_not
        else:
            spelling, prec = "-", be.negate_prec
        inner, inner_prec = _render(node.operand, be, var)
        if inner_prec < prec:
            inner = f"({inner})"
        return f"{spelling}{inner}", prec
    if isinstance(node, Binary):
        spelling, prec = be.binary[node.op]
        left, left_prec = _render(node.left, be, var)
        right, right_prec = _render(node.right, be, var)
        if left_prec < prec or (
                left_prec == prec and node.op in _COMPARISONS
                and not be.comparisons_associate):
            left = f"({left})"
        # The right operand of a left-associative operator needs parentheses at
        # EQUAL precedence too: `a - (b - c)` is not `a - b - c`.
        if right_prec <= prec:
            right = f"({right})"
        return f"{left} {spelling} {right}", prec
    if isinstance(node, Cond):
        parts = []
        for child in (node.test, node.then, node.other):
            text, child_prec = _render(child, be, var)
            if child_prec == _CONDITIONAL_PREC and be.parenthesise_nested_conditionals:
                text = f"({text})"
            parts.append(text)
        return be.conditional(*parts), _CONDITIONAL_PREC
    raise ExprError(f"cannot render {node!r}")  # pragma: no cover


def to_rust(source: str | Node, var: VarRenderer | None = None) -> str:
    return render(parse(source) if isinstance(source, str) else source, RUST, var)


def to_c(source: str | Node, var: VarRenderer | None = None) -> str:
    return render(parse(source) if isinstance(source, str) else source, C, var)


def to_python(source: str | Node, var: VarRenderer | None = None) -> str:
    return render(parse(source) if isinstance(source, str) else source, PYTHON, var)


def all_renderings(source: str | Node, var: VarRenderer | None = None) -> dict[str, str]:
    node = parse(source) if isinstance(source, str) else source
    return {name: render(node, be, var) for name, be in BACKENDS.items()}
