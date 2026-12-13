"""Fuzz the expression language: tokenizer, parser, renderings, actions.

Oracles:
  * tokenize, parse and parse_action raise only ExprError;
  * every token's text sits at its position in the source;
  * a parsed tree is at most MAX_DEPTH deep and its variables are
    identifiers;
  * the Python rendering, read back by Python's own parser, is the SAME tree,
    and so is the C rendering read back by this parser. A precedence or
    associativity slip in a renderer changes the tree, so it shows up here as
    a mismatch rather than as a wrong number on a part.
"""
import ast
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based import expr
    from model_based.render import to_c, to_python, to_rust
    from model_based.statemachine import parse_action

_DECLARED = {"f": 1, "g": 2}
_BINOPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
_COMPARE = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.Gt: ">",
            ast.LtE: "<=", ast.GtE: ">="}
_PY_CONSTANTS = {k.py: name for name, k in expr.CONSTANTS.items()}
_PY_FUNCTIONS = {fn.py.split("(", 1)[0]: name for name, fn in expr.FUNCTIONS.items()}


def _var(name: str) -> str:
    return f"v_{name}"


def from_python(node: ast.expr) -> expr.Node:
    """Python's parse of the Python rendering, as this language's tree."""
    if isinstance(node, ast.Constant) and type(node.value) is float:
        return expr.Num(node.value)
    if isinstance(node, ast.Name) and node.id.startswith("v_"):
        return expr.Var(node.id[2:])
    if isinstance(node, ast.Attribute):
        return expr.Const(_PY_CONSTANTS[ast.unparse(node)])
    if isinstance(node, ast.UnaryOp):
        op = {ast.USub: "-", ast.Not: "!"}[type(node.op)]
        return expr.Unary(op, from_python(node.operand))
    if isinstance(node, ast.BinOp):
        return expr.Binary(_BINOPS[type(node.op)], from_python(node.left),
                           from_python(node.right))
    if isinstance(node, ast.BoolOp):
        op = "&&" if isinstance(node.op, ast.And) else "||"
        tree = from_python(node.values[0])
        for value in node.values[1:]:
            tree = expr.Binary(op, tree, from_python(value))
        return tree
    if isinstance(node, ast.Compare):
        # Python chains comparisons: `a < b == c` is `a < b and b == c`.
        assert len(node.ops) == 1, f"chained comparison {ast.unparse(node)}"
        return expr.Binary(_COMPARE[type(node.ops[0])], from_python(node.left),
                           from_python(node.comparators[0]))
    if isinstance(node, ast.IfExp):
        return expr.Cond(from_python(node.test), from_python(node.body),
                         from_python(node.orelse))
    if isinstance(node, ast.Call):
        name = _PY_FUNCTIONS[ast.unparse(node.func)]
        args = list(node.args)
        if name == "ldexp":
            # The exponent is an int in Python's math.ldexp.
            assert isinstance(args[1], ast.Call) and ast.unparse(args[1].func) == "int"
            args[1] = args[1].args[0]
        return expr.Call(name, tuple(from_python(a) for a in args))
    raise AssertionError(f"unexpected Python in a rendering: {ast.dump(node)}")


def c_view(node: expr.Node) -> expr.Node:
    """The tree with each constant replaced by this parser's reading of its C
    spelling, which is what reading the C rendering back must produce."""
    if isinstance(node, expr.Const):
        return expr.parse(expr.CONSTANTS[node.name].c)
    if isinstance(node, expr.Var):
        return expr.Var(_var(node.name))
    if isinstance(node, expr.Unary):
        return expr.Unary(node.op, c_view(node.operand))
    if isinstance(node, expr.Binary):
        return expr.Binary(node.op, c_view(node.left), c_view(node.right))
    if isinstance(node, expr.Call):
        return expr.Call(node.name, tuple(c_view(a) for a in node.args))
    if isinstance(node, expr.Cond):
        return expr.Cond(c_view(node.test), c_view(node.then), c_view(node.other))
    return node


def check_tokens(text: str) -> None:
    tokens = expr.tokenize(text)
    last = -1
    for token in tokens[:-1]:
        assert token.pos > last, tokens
        assert text.startswith(token.text, token.pos), (token, text)
        last = token.pos
    assert tokens[-1].kind == "end" and tokens[-1].pos == len(text)


def check_tree(text: str) -> None:
    node = expr.parse(text, _DECLARED)
    assert expr.depth(node) <= expr.MAX_DEPTH, text
    for name in expr.variables(node):
        assert name.isidentifier(), name
    # Calls to declared equations are substituted before anything renders.
    if any(isinstance(n, expr.Call) and n.name in _DECLARED for n in expr.walk(node)):
        return
    assert to_rust(node, _var)
    python = to_python(node, _var)
    assert from_python(ast.parse(python, mode="eval").body) == node, (text, python)
    c = to_c(node, _var)
    assert expr.parse(c) == c_view(node), (text, c)


def TestOneInput(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    try:
        check_tokens(text)
    except expr.ExprError:
        pass
    try:
        check_tree(text)
    except expr.ExprError:
        pass
    try:
        action = parse_action(text)
    except expr.ExprError:
        return
    assert action.target.isidentifier(), action
    assert action.expression and action.expression == action.expression.strip(), action


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
