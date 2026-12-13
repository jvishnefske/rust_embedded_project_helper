"""Language-agnostic equations: one expression, three renderings.

The premise is that an equation in a model is not C, or Python, or Rust -- it
is a claim about arithmetic that has to mean the SAME THING in whichever of
them the model is realised in. So this module parses a small expression
language of its own and renders it, rather than embedding a host language's
syntax and hoping.

WHAT IS IN THE LANGUAGE IS DECIDED BY THE INTERSECTION, and the boundary is
the interesting part:

  - Every callable in ``FUNCTIONS`` exists in BOTH C99 ``math.h`` and Python's
    ``math``, with the same argument order and the same meaning. Where the two
    spell it differently (``tgamma`` / ``math.gamma``) the C name is canonical,
    because C is the more constrained of the pair.
  - ``EXCLUDED`` records what was deliberately left out and why. It is not a
    to-do list; it is the boundary, written down. ``fmin``/``fmax`` are absent
    because Python's are builtins rather than ``math`` members, ``frexp`` and
    ``modf`` because they return a tuple in Python and write through a pointer
    in C, and ``fma`` because ``math.fma`` predates no Python this targets.
  - Two OPERATORS are refused outright: ``^`` (exponentiation in nobody's C,
    xor in C, and neither in Python) and ``%`` (integer-only in C, and
    sign-of-divisor in Python where C's ``fmod`` is sign-of-dividend). Both
    have a portable spelling -- ``pow`` and ``fmod`` -- and the parser says so.

Everything is one type, ``float``, plus ``bool`` for comparisons and the
logical operators. Single-typed arithmetic is what makes ``/`` portable at all:
the C/Python division difference is entirely about integers, which the language
does not have.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import Any, Callable, Literal, Sequence

Type = Literal["float", "bool"]


class ExprError(ValueError):
    """Raised for a malformed expression: syntax, unknown name, or type."""

    def __init__(self, message: str, position: int | None = None) -> None:
        super().__init__(message)
        self.position = position


# --------------------------------------------------------------------------
# The catalogue: the C99 math.h / Python math intersection.
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Func:
    """One callable, and how each target language spells it.

    ``rust`` is a template rather than a name because the three shapes a call
    can take in Rust -- a ``libm`` free function, a ``core`` method, an
    operator -- are not interchangeable, and pretending they are is how a
    generator emits ``libm::is_nanf``.
    """

    name: str
    arity: int
    returns: Type
    doc: str
    c: str
    py: str
    rust: str
    note: str = ""

    @property
    def needs_libm(self) -> bool:
        return "libm::" in self.rust


def _f(name, arity, doc, *, py=None, rust=None, returns="float", note="") -> Func:
    """A function whose C name is canonical and whose Rust form is libm."""
    return Func(
        name=name,
        arity=arity,
        returns=returns,
        doc=doc,
        c=f"{name}({{}})" if arity == 1 else f"{name}({{}}, {{}})",
        py=py or (f"math.{name}({{}})" if arity == 1 else f"math.{name}({{}}, {{}})"),
        rust=rust or (f"libm::{name}f({{}})" if arity == 1 else f"libm::{name}f({{}}, {{}})"),
        note=note,
    )


FUNCTIONS: dict[str, Func] = {
    fn.name: fn
    for fn in (
        _f("sqrt", 1, "square root"),
        _f("cbrt", 1, "cube root"),
        _f("exp", 1, "e raised to x"),
        _f("exp2", 1, "2 raised to x", note="math.exp2 requires Python 3.11+"),
        _f("expm1", 1, "exp(x) - 1, accurate for small x"),
        _f("log", 1, "natural logarithm", note="one-argument math.log only"),
        _f("log2", 1, "base-2 logarithm"),
        _f("log10", 1, "base-10 logarithm"),
        _f("log1p", 1, "log(1 + x), accurate for small x"),
        _f("sin", 1, "sine of x in radians"),
        _f("cos", 1, "cosine of x in radians"),
        _f("tan", 1, "tangent of x in radians"),
        _f("asin", 1, "arcsine, in radians"),
        _f("acos", 1, "arccosine, in radians"),
        _f("atan", 1, "arctangent, in radians"),
        _f("sinh", 1, "hyperbolic sine"),
        _f("cosh", 1, "hyperbolic cosine"),
        _f("tanh", 1, "hyperbolic tangent"),
        _f("asinh", 1, "inverse hyperbolic sine"),
        _f("acosh", 1, "inverse hyperbolic cosine"),
        _f("atanh", 1, "inverse hyperbolic tangent"),
        _f("ceil", 1, "smallest integral value >= x",
           note="returns an int in Python, a double in C; the value is the same"),
        _f("floor", 1, "largest integral value <= x",
           note="returns an int in Python, a double in C; the value is the same"),
        _f("trunc", 1, "integral part, toward zero", note="returns an int in Python"),
        _f("fabs", 1, "absolute value"),
        _f("erf", 1, "error function", rust="libm::erff({})"),
        _f("erfc", 1, "complementary error function", rust="libm::erfcf({})"),
        _f("lgamma", 1, "log of the absolute gamma function"),
        _f("tgamma", 1, "gamma function", py="math.gamma({})",
           note="Python spells it math.gamma"),
        _f("pow", 2, "x raised to y", py="math.pow({}, {})",
           note="use this instead of ^ or **"),
        _f("atan2", 2, "arctangent of y/x, quadrant-aware; atan2(y, x)"),
        _f("hypot", 2, "sqrt(x*x + y*y) without overflow"),
        _f("fmod", 2, "remainder with the sign of the dividend",
           note="this, not %: Python's % takes the sign of the divisor"),
        _f("remainder", 2, "IEEE remainder, rounding the quotient to nearest"),
        _f("copysign", 2, "magnitude of x with the sign of y"),
        _f("ldexp", 2, "x * 2**n", rust="libm::ldexpf({}, ({}) as i32)",
           py="math.ldexp({}, int({}))",
           note="n is an integer exponent; it is truncated on the way in"),
        Func("isnan", 1, "bool", "true when x is NaN",
             "isnan({})", "math.isnan({})", "({}).is_nan()"),
        Func("isinf", 1, "bool", "true when x is an infinity",
             "isinf({})", "math.isinf({})", "({}).is_infinite()"),
        Func("isfinite", 1, "bool", "true when x is neither NaN nor an infinity",
             "isfinite({})", "math.isfinite({})", "({}).is_finite()"),
    )
}


#: What the intersection leaves out, and why. Written down because the absence
#: of `fmax` is otherwise indistinguishable from an oversight.
EXCLUDED: dict[str, str] = {
    "fmin/fmax": "Python's min/max are builtins, not members of math",
    "fma": "math.fma is newer than the Python this targets",
    "frexp/modf": "returns a tuple in Python and writes through a pointer in C",
    "degrees/radians": "no C equivalent; write x * 180 / pi",
    "gcd/factorial/comb": "integer functions, and this language has no integers",
    "^": "bitwise xor in C and Python; exponentiation in neither. Use pow(x, y)",
    "%": "integer-only in C, and sign-of-divisor in Python. Use fmod(x, y)",
    "**": "Python-only syntax. Use pow(x, y)",
}


@dataclass(frozen=True, slots=True)
class Konst:
    name: str
    value: float
    c: str
    py: str
    rust: str
    doc: str


CONSTANTS: dict[str, Konst] = {
    k.name: k
    for k in (
        Konst("pi", math.pi, "M_PI", "math.pi", "core::f32::consts::PI", "3.14159..."),
        Konst("e", math.e, "M_E", "math.e", "core::f32::consts::E", "2.71828..."),
        Konst("tau", math.tau, "(2 * M_PI)", "math.tau", "core::f32::consts::TAU", "2 * pi"),
        Konst("inf", math.inf, "INFINITY", "math.inf", "f32::INFINITY", "positive infinity"),
        Konst("nan", math.nan, "NAN", "math.nan", "f32::NAN", "not a number"),
    )
}


# --------------------------------------------------------------------------
# AST
# --------------------------------------------------------------------------


class Node:
    """Base class for expression nodes. Every node is immutable."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Num(Node):
    value: float


@dataclass(frozen=True, slots=True)
class Const(Node):
    name: str


@dataclass(frozen=True, slots=True)
class Var(Node):
    name: str


@dataclass(frozen=True, slots=True)
class Unary(Node):
    op: str  # '-' or '!'
    operand: Node


@dataclass(frozen=True, slots=True)
class Binary(Node):
    op: str
    left: Node
    right: Node


@dataclass(frozen=True, slots=True)
class Call(Node):
    name: str
    args: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Cond(Node):
    """``test ? then : other`` -- spelled differently in all three targets."""

    test: Node
    then: Node
    other: Node


def walk(node: Node):
    """Yields every node in the tree, parents before children."""
    yield node
    if isinstance(node, Unary):
        yield from walk(node.operand)
    elif isinstance(node, Binary):
        yield from walk(node.left)
        yield from walk(node.right)
    elif isinstance(node, Call):
        for arg in node.args:
            yield from walk(arg)
    elif isinstance(node, Cond):
        yield from walk(node.test)
        yield from walk(node.then)
        yield from walk(node.other)


def variables(node: Node) -> list[str]:
    """The free variables, in first-appearance order (deterministic output)."""
    seen: list[str] = []
    for sub in walk(node):
        if isinstance(sub, Var) and sub.name not in seen:
            seen.append(sub.name)
    return seen


def functions_used(node: Node) -> list[str]:
    seen: list[str] = []
    for sub in walk(node):
        if isinstance(sub, Call) and sub.name not in seen:
            seen.append(sub.name)
    return seen


def needs_libm(node: Node) -> bool:
    """True when the Rust rendering pulls in the ``libm`` crate."""
    return any(FUNCTIONS[name].needs_libm for name in functions_used(node))


# --------------------------------------------------------------------------
# Lexer
# --------------------------------------------------------------------------

_PUNCT = (
    "<=", ">=", "==", "!=", "&&", "||", "**", "//",
    "+", "-", "*", "/", "(", ")", ",", "<", ">", "!", "?", ":", "^", "%",
)


@dataclass(frozen=True, slots=True)
class Token:
    kind: str  # 'num' | 'name' | 'punct' | 'end'
    text: str
    pos: int


_NAME_START = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_NAME_CONTINUE = _NAME_START | frozenset("0123456789")


def tokenize(source: str) -> list[Token]:
    tokens: list[Token] = []
    i, n = 0, len(source)
    while i < n:
        ch = source[i]
        if ch.isspace():
            i += 1
            continue
        if ch.isdigit() or (ch == "." and i + 1 < n and source[i + 1].isdigit()):
            start = i
            while i < n and (source[i].isdigit() or source[i] == "."):
                i += 1
            if i < n and source[i] in "eE":
                j = i + 1
                if j < n and source[j] in "+-":
                    j += 1
                if j < n and source[j].isdigit():
                    i = j
                    while i < n and source[i].isdigit():
                        i += 1
            text = source[start:i]
            try:
                value = float(text)
            except ValueError:
                raise ExprError(f"{text!r} is not a number", start) from None
            if math.isinf(value):
                # Every rendering would spell this `inf`, which is a name in C
                # and Python rather than a number. `inf` is the constant.
                raise ExprError(
                    f"{text!r} is too large to be a number; write inf", start
                )
            tokens.append(Token("num", text, start))
            continue
        if ch in _NAME_START:
            # ASCII names only -- the intersection, like everything else
            # here. `isalnum` let in `x²`, which is a syntax error in all
            # three renderings, and `և`, which Python silently normalises to
            # a different name (`եւ`) while C and Rust do not.
            start = i
            while i < n and source[i] in _NAME_CONTINUE:
                i += 1
            tokens.append(Token("name", source[start:i], start))
            continue
        for punct in _PUNCT:
            if source.startswith(punct, i):
                tokens.append(Token("punct", punct, i))
                i += len(punct)
                break
        else:
            raise ExprError(f"unexpected character {ch!r}", i)
    tokens.append(Token("end", "", n))
    return tokens


# --------------------------------------------------------------------------
# Parser: precedence climbing.
# --------------------------------------------------------------------------

#: (precedence, left-associative). Ordered loosest to tightest.
_BINARY: dict[str, tuple[int, bool]] = {
    "||": (1, True),
    "&&": (2, True),
    "==": (3, True), "!=": (3, True),
    "<": (4, True), ">": (4, True), "<=": (4, True), ">=": (4, True),
    "+": (5, True), "-": (5, True),
    "*": (6, True), "/": (6, True),
}

_UNARY_PREC = 7
_CALL_PREC = 8

_REFUSED = {
    "^": "'^' is bitwise xor in C and in Python, and exponentiation in neither. Use pow(x, y)",
    "**": "'**' is Python-only syntax. Use pow(x, y)",
    "%": "'%' is integer-only in C, and takes the sign of the divisor in Python "
         "where C's fmod takes the sign of the dividend. Use fmod(x, y)",
    "//": "'//' is Python-only floor division. Use floor(x / y)",
}


def _show(token: Token) -> str:
    return "end of expression" if token.kind == "end" else repr(token.text)


#: How deeply an expression may nest. Everything downstream -- the type
#: checker, the interpreter, the three renderings -- walks the tree
#: recursively, so an unbounded depth is a `RecursionError` out of whichever
#: of them meets it first. No equation a person writes comes near this.
MAX_DEPTH = 128


def depth(node: Node) -> int:
    """The height of the tree, counted without recursion."""
    deepest = 0
    stack: list[tuple[Node, int]] = [(node, 1)]
    while stack:
        current, level = stack.pop()
        deepest = max(deepest, level)
        if isinstance(current, Unary):
            stack.append((current.operand, level + 1))
        elif isinstance(current, Binary):
            stack.extend(((current.left, level + 1), (current.right, level + 1)))
        elif isinstance(current, Call):
            stack.extend((arg, level + 1) for arg in current.args)
        elif isinstance(current, Cond):
            stack.extend((child, level + 1)
                         for child in (current.test, current.then, current.other))
    return deepest


class _Parser:
    def __init__(self, tokens: list[Token], source: str) -> None:
        self.tokens = tokens
        self.source = source
        self.i = 0
        self.nesting = 0
        #: Equations this document declares, name -> arity. Empty unless a
        #: caller says otherwise, so an expression parsed on its own still
        #: only knows the maths intersection.
        self.declared: dict[str, int] = {}

    @property
    def peek(self) -> Token:
        return self.tokens[self.i]

    def take(self) -> Token:
        token = self.tokens[self.i]
        self.i += 1
        return token

    def expect(self, text: str) -> Token:
        token = self.peek
        if token.kind == "punct" and token.text == text:
            return self.take()
        raise ExprError(f"expected {text!r}, found {_show(token)}", token.pos)

    def parse(self) -> Node:
        node = self.expression(0)
        if self.peek.kind != "end":
            token = self.peek
            if token.text in _REFUSED:
                raise ExprError(_REFUSED[token.text], token.pos)
            raise ExprError(f"unexpected {token.text!r}", token.pos)
        return node

    def expression(self, min_prec: int) -> Node:
        self.nesting += 1
        try:
            if self.nesting > MAX_DEPTH:
                raise ExprError(
                    f"the expression nests more than {MAX_DEPTH} levels deep",
                    self.peek.pos,
                )
            return self._expression(min_prec)
        finally:
            self.nesting -= 1

    def _expression(self, min_prec: int) -> Node:
        left = self.unary()
        while True:
            token = self.peek
            if token.kind != "punct":
                break
            if token.text in _REFUSED:
                raise ExprError(_REFUSED[token.text], token.pos)
            if token.text == "?" and min_prec == 0:
                self.take()
                then = self.expression(0)
                self.expect(":")
                other = self.expression(0)
                left = Cond(left, then, other)
                continue
            entry = _BINARY.get(token.text)
            if entry is None or entry[0] < min_prec:
                break
            prec, left_assoc = entry
            self.take()
            right = self.expression(prec + 1 if left_assoc else prec)
            left = Binary(token.text, left, right)
        return left

    def unary(self) -> Node:
        token = self.peek
        if token.kind == "punct" and token.text in ("-", "+", "!"):
            self.take()
            operand = self.expression(_UNARY_PREC)
            if token.text == "+":
                return operand
            return Unary(token.text, operand)
        return self.atom()

    def atom(self) -> Node:
        token = self.take()
        if token.kind == "num":
            return Num(float(token.text))
        if token.kind == "punct" and token.text == "(":
            inner = self.expression(0)
            self.expect(")")
            return inner
        if token.kind == "name":
            if self.peek.kind == "punct" and self.peek.text == "(":
                return self.call(token)
            if token.text in CONSTANTS:
                return Const(token.text)
            if token.text in FUNCTIONS:
                raise ExprError(
                    f"{token.text!r} is a function; it needs arguments", token.pos
                )
            return Var(token.text)
        if token.kind == "punct" and token.text in _REFUSED:
            raise ExprError(_REFUSED[token.text], token.pos)
        raise ExprError(f"expected a value, found {_show(token)}", token.pos)

    def call(self, name: Token) -> Node:
        fn = FUNCTIONS.get(name.text)
        arity = fn.arity if fn is not None else self.declared.get(name.text)
        if fn is None and arity is None:
            hint = _suggest(name.text)
            raise ExprError(
                f"unknown function {name.text!r}"
                + (f"; did you mean {hint!r}?" if hint else
                   "; it is not in the C math.h / Python math intersection"
                   " and no equation of this document declares it"),
                name.pos,
            )
        self.expect("(")
        args: list[Node] = []
        if not (self.peek.kind == "punct" and self.peek.text == ")"):
            args.append(self.expression(0))
            while self.peek.kind == "punct" and self.peek.text == ",":
                self.take()
                args.append(self.expression(0))
        self.expect(")")
        if len(args) != arity:
            raise ExprError(
                f"{name.text} takes {arity} argument(s), got {len(args)}", name.pos
            )
        return Call(fn.name if fn is not None else name.text, tuple(args))


def _suggest(name: str) -> str | None:
    """A near-miss from the catalogue, so a typo does not read as 'unsupported'."""
    import difflib

    matches = difflib.get_close_matches(name, list(FUNCTIONS) + list(CONSTANTS), n=1)
    return matches[0] if matches else None


def parse(source: str, declared: dict[str, int] | None = None) -> Node:
    """Parses one expression. Raises ``ExprError`` with a character position.

    `declared` names equations this document defines, and how many arguments
    each takes, so an expression may call them. They are substituted by
    `expand` before anything else looks at the tree, so nothing downstream --
    the type checker, the three renderings, the interpreter -- needs to know
    they were ever there.
    """
    if not source.strip():
        raise ExprError("empty expression", 0)
    parser = _Parser(tokenize(source), source)
    parser.declared = dict(declared or {})
    node = parser.parse()
    # A long chain of one left-associative operator (`a + b + c + ...`) is
    # parsed in a loop, so the guard above never sees it, but the tree it
    # builds is just as deep.
    if depth(node) > MAX_DEPTH:
        raise ExprError(f"the expression nests more than {MAX_DEPTH} levels deep", 0)
    return node


def expand(node: Node, bodies: dict[str, tuple[tuple[str, ...], Node]]) -> Node:
    """Replaces a call to a declared equation with the equation itself.

    Substitution rather than a call, so a guard that says `slew_ok(a, b)`
    generates exactly the code it would if somebody had written the condition
    out -- and the interpreter, which has to agree with that code, needs no
    new machinery to do it.
    """
    if isinstance(node, Call):
        args = [expand(a, bodies) for a in node.args]
        if node.name in bodies:
            names, body = bodies[node.name]
            return expand(_substitute(body, dict(zip(names, args))), bodies)
        return Call(node.name, tuple(args))
    if isinstance(node, Binary):
        return Binary(node.op, expand(node.left, bodies), expand(node.right, bodies))
    if isinstance(node, Unary):
        return Unary(node.op, expand(node.operand, bodies))
    if isinstance(node, Cond):
        return Cond(expand(node.test, bodies), expand(node.then, bodies),
                    expand(node.other, bodies))
    return node


def _substitute(node: Node, bound: dict[str, Node]) -> Node:
    if isinstance(node, Var):
        return bound.get(node.name, node)
    if isinstance(node, Call):
        return Call(node.name, tuple(_substitute(a, bound) for a in node.args))
    if isinstance(node, Binary):
        return Binary(node.op, _substitute(node.left, bound),
                      _substitute(node.right, bound))
    if isinstance(node, Unary):
        return Unary(node.op, _substitute(node.operand, bound))
    if isinstance(node, Cond):
        return Cond(_substitute(node.test, bound), _substitute(node.then, bound),
                    _substitute(node.other, bound))
    return node


# --------------------------------------------------------------------------
# Types
# --------------------------------------------------------------------------


def typecheck(node: Node, known: Sequence[str] | None = None) -> Type:
    """Returns the expression's type, raising on a mismatch.

    Two types is enough to catch the mistakes that actually happen: a guard
    that is a number rather than a condition, and an arithmetic operand that
    is a comparison.
    """
    if isinstance(node, (Num, Const)):
        return "float"
    if isinstance(node, Var):
        if known is not None and node.name not in known:
            hint = difflib_suggest(node.name, known)
            raise ExprError(
                f"unknown variable {node.name!r}"
                + (f"; did you mean {hint!r}?" if hint else
                   f"; known: {', '.join(sorted(known)) or '(none)'}")
            )
        return "float"
    if isinstance(node, Unary):
        inner = typecheck(node.operand, known)
        want: Type = "bool" if node.op == "!" else "float"
        if inner != want:
            raise ExprError(f"unary {node.op!r} expects {want}, got {inner}")
        return want
    if isinstance(node, Binary):
        left = typecheck(node.left, known)
        right = typecheck(node.right, known)
        if node.op in ("&&", "||"):
            if left != "bool" or right != "bool":
                raise ExprError(
                    f"{node.op!r} expects boolean operands, got {left} and {right}"
                )
            return "bool"
        if node.op in ("==", "!=", "<", ">", "<=", ">="):
            if left != right:
                raise ExprError(
                    f"cannot compare {left} with {right}"
                )
            return "bool"
        if left != "float" or right != "float":
            raise ExprError(
                f"{node.op!r} expects numbers, got {left} and {right}"
            )
        return "float"
    if isinstance(node, Call):
        fn = FUNCTIONS[node.name]
        for index, arg in enumerate(node.args):
            if typecheck(arg, known) != "float":
                raise ExprError(f"argument {index + 1} of {fn.name} must be a number")
        return fn.returns
    if isinstance(node, Cond):
        if typecheck(node.test, known) != "bool":
            raise ExprError("the condition of '?:' must be a boolean")
        then, other = typecheck(node.then, known), typecheck(node.other, known)
        if then != other:
            raise ExprError(f"the branches of '?:' disagree: {then} and {other}")
        return then
    raise ExprError(f"unknown node {node!r}")  # pragma: no cover


def difflib_suggest(name: str, known: Sequence[str]) -> str | None:
    import difflib

    matches = difflib.get_close_matches(name, list(known), n=1)
    return matches[0] if matches else None


# --------------------------------------------------------------------------
# Evaluation -- the oracle the renderings are checked against.
# --------------------------------------------------------------------------

_EVAL_FUNCS: dict[str, Callable[..., float]] = {
    "tgamma": math.gamma,
    **{name: getattr(math, name) for name in
       ("sqrt", "cbrt", "exp", "exp2", "expm1", "log", "log2", "log10", "log1p",
        "sin", "cos", "tan", "asin", "acos", "atan", "sinh", "cosh", "tanh",
        "asinh", "acosh", "atanh", "ceil", "floor", "trunc", "fabs", "erf",
        "erfc", "lgamma", "pow", "atan2", "hypot", "fmod", "remainder",
        "copysign", "ldexp", "isnan", "isinf", "isfinite")
       if hasattr(math, name)},
}


def single(value: float) -> float:
    """Rounds to the nearest `f32`, the precision the generated code works in.

    Saturating, because that is what the generated code does. A value past
    the range of an `f32` becomes an infinity in Rust and used to raise
    `OverflowError` here -- so a model that diverged produced a Python
    traceback from the simulator and an infinity on the part. That is a
    disagreement between the oracle and the device in the one direction this
    project cannot afford: the oracle was not modelling `f32`, it was
    modelling `f32` plus an exception.
    """
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def evaluate(
    node: Node, env: dict[str, float] | None = None, *, precision: str = "double"
) -> float | bool:
    """Evaluates in Python, for the editor's preview and for the tests.

    This is the reference semantics. A generated rendering that disagrees with
    it is a bug in the renderer, and that is exactly what the round-trip test
    checks.

    ``precision="single"`` rounds every intermediate to `f32`. That is not a
    detail: the generated code accumulates in `f32`, so an interpreter that
    accumulates in `f64` and rounds once at the end drifts from it after a few
    iterations and reports a difference that is its own. Anything used as an
    ORACLE for generated code has to run at the target's precision.

    It does not make the two bit-identical for transcendentals -- `libm`'s
    `sqrtf` and the host's `sqrt` are not required to agree in the last place
    -- so a comparison over those still needs a tolerance. It does make `+`,
    `-`, `*` and `/` exact, which is what iteration is built from.
    """
    env = env or {}
    narrow = single if precision == "single" else (lambda value: value)
    if isinstance(node, Num):
        return narrow(node.value)
    if isinstance(node, Const):
        return narrow(CONSTANTS[node.name].value)
    if isinstance(node, Var):
        if node.name not in env:
            raise ExprError(f"no value bound for {node.name!r}")
        return narrow(float(env[node.name]))
    if isinstance(node, Unary):
        value = evaluate(node.operand, env, precision=precision)
        return -value if node.op == "-" else not value
    if isinstance(node, Binary):
        left = evaluate(node.left, env, precision=precision)
        if node.op == "&&":
            return bool(left) and bool(evaluate(node.right, env, precision=precision))
        if node.op == "||":
            return bool(left) or bool(evaluate(node.right, env, precision=precision))
        right = evaluate(node.right, env, precision=precision)
        ops: dict[str, Callable[[float, float], float | bool]] = {
            "+": lambda a, b: a + b,
            "-": lambda a, b: a - b,
            "*": lambda a, b: a * b,
            "/": lambda a, b: a / b,
            "<": lambda a, b: a < b,
            ">": lambda a, b: a > b,
            "<=": lambda a, b: a <= b,
            ">=": lambda a, b: a >= b,
            "==": lambda a, b: a == b,
            "!=": lambda a, b: a != b,
        }
        result = ops[node.op](left, right)
        return result if isinstance(result, bool) else narrow(result)
    if isinstance(node, Call):
        args = [evaluate(a, env, precision=precision) for a in node.args]
        if node.name == "ldexp":
            return narrow(math.ldexp(args[0], int(args[1])))
        result = _EVAL_FUNCS[node.name](*args)
        return result if isinstance(result, bool) else narrow(result)
    if isinstance(node, Cond):
        taken = node.then if evaluate(node.test, env, precision=precision) else node.other
        return evaluate(taken, env, precision=precision)
    raise ExprError(f"unknown node {node!r}")  # pragma: no cover


def evaluate_source(
    source: str, env: dict[str, float] | None = None, *, precision: str = "double"
) -> float | bool:
    return evaluate(parse(source), env, precision=precision)


def node_to_dict(node: Node) -> dict[str, Any]:
    """The AST as JSON, for an editor that wants to show how it parsed.

    Precedence mistakes are invisible in a line of text and obvious in a tree,
    which is the whole reason an editor should show one.
    """
    if isinstance(node, Num):
        return {"node": "number", "label": repr(node.value)}
    if isinstance(node, Const):
        return {"node": "constant", "label": node.name}
    if isinstance(node, Var):
        return {"node": "variable", "label": node.name}
    if isinstance(node, Unary):
        return {"node": "unary", "label": node.op,
                "children": [node_to_dict(node.operand)]}
    if isinstance(node, Binary):
        return {"node": "binary", "label": node.op,
                "children": [node_to_dict(node.left), node_to_dict(node.right)]}
    if isinstance(node, Call):
        return {"node": "call", "label": node.name,
                "children": [node_to_dict(a) for a in node.args]}
    if isinstance(node, Cond):
        return {"node": "conditional", "label": "?:", "children": [
            node_to_dict(node.test), node_to_dict(node.then), node_to_dict(node.other)
        ]}
    raise ExprError(f"cannot serialise {node!r}")  # pragma: no cover


def catalogue_json() -> dict[str, Any]:
    """The whole language, for an editor's palette."""
    return {
        "functions": [
            {
                "name": fn.name, "arity": fn.arity, "returns": fn.returns,
                "doc": fn.doc, "c": fn.c, "python": fn.py, "rust": fn.rust,
                "note": fn.note, "needs_libm": fn.needs_libm,
            }
            for fn in sorted(FUNCTIONS.values(), key=lambda f: (f.arity, f.name))
        ],
        "constants": [
            {"name": k.name, "value": k.value if k.value == k.value and
             abs(k.value) != float("inf") else str(k.value),
             "c": k.c, "python": k.py, "rust": k.rust, "doc": k.doc}
            for k in CONSTANTS.values()
        ],
        "operators": [
            {"name": op, "precedence": prec} for op, (prec, _) in _BINARY.items()
        ],
        "excluded": [{"name": k, "reason": v} for k, v in EXCLUDED.items()],
    }
