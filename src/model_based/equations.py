"""Named equations: the model's arithmetic, kept out of the code.

An equation in a model is usually written twice -- once in a document and once
in whatever the firmware is written in -- and the two drift. Naming it here and
generating the code from it is the whole point; `render` then gives the same
equation in Rust, C and Python so the document half can be READ by anyone
without being maintained separately.

Parameters are the free variables in first-appearance order unless `inputs`
names them explicitly. Explicit is better wherever the order is an interface
someone else depends on, because first-appearance order changes when the
expression is rearranged, and a silently reordered signature is the worst kind
of breaking change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from model_based import expr
from model_based.findings import Finding, sort_findings


class EquationError(ValueError):
    """Raised for an equation the model refuses to hold."""


@dataclass(frozen=True, slots=True)
class Equation:
    name: str
    expression: str
    doc: str = ""
    inputs: tuple[str, ...] = ()
    unit: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise EquationError(f"equation name {self.name!r} is not an identifier")

    @property
    def ast(self) -> expr.Node:
        return expr.parse(self.expression)

    def parameters(self) -> list[str]:
        """The signature: declared inputs, or the free variables as they appear."""
        return list(self.inputs) if self.inputs else expr.variables(self.ast)

    def returns(self) -> expr.Type:
        return expr.typecheck(self.ast, self.parameters())


def validate_equations(equations: list[Equation]) -> list[Finding]:
    findings: list[Finding] = []
    names = [e.name for e in equations]
    for name in sorted({n for n in names if names.count(n) > 1}):
        findings.append(Finding("ERROR", "duplicate-equation", name, "declared more than once"))

    for equation in equations:
        if equation.name in expr.FUNCTIONS or equation.name in expr.CONSTANTS:
            findings.append(Finding(
                "ERROR", "shadows-builtin", equation.name,
                f"{equation.name!r} is already a name in the math intersection",
            ))
        try:
            node = equation.ast
        except expr.ExprError as exc:
            findings.append(Finding("ERROR", "bad-expression", equation.name, str(exc)))
            continue

        free = expr.variables(node)
        if equation.inputs:
            undeclared = [v for v in free if v not in equation.inputs]
            for name in undeclared:
                findings.append(Finding(
                    "ERROR", "undeclared-input", equation.name,
                    f"uses {name!r}, which is not one of its declared inputs",
                ))
            for name in equation.inputs:
                if name not in free:
                    findings.append(Finding(
                        "WARNING", "unused-input", equation.name,
                        f"declares input {name!r} and never uses it",
                    ))
        try:
            expr.typecheck(node, equation.parameters())
        except expr.ExprError as exc:
            findings.append(Finding("ERROR", "type-error", equation.name, str(exc)))
            continue

        if not free:
            findings.append(Finding(
                "WARNING", "constant-equation", equation.name,
                "has no variables, so it is a constant",
            ))
        # A literal zero divisor is the one arithmetic mistake visible without
        # knowing any of the inputs, so it is worth catching here rather than
        # in a unit that runs once a fault has already happened.
        for sub in expr.walk(node):
            if isinstance(sub, expr.Binary) and sub.op == "/" and \
                    isinstance(sub.right, expr.Num) and sub.right.value == 0.0:
                findings.append(Finding(
                    "ERROR", "division-by-zero", equation.name,
                    "divides by a literal zero",
                ))
    return sort_findings(findings)


def equation_from_dict(doc: dict[str, Any]) -> Equation:
    return Equation(
        name=doc["name"],
        expression=doc["expression"],
        doc=doc.get("doc", ""),
        inputs=tuple(doc.get("inputs", [])),
        unit=doc.get("unit", ""),
    )


def equation_to_dict(equation: Equation) -> dict[str, Any]:
    # Only what somebody wrote. `inputs` at its default means "the free
    # variables, in first-appearance order" -- writing `[]` back says the same
    # thing while reading as an equation that takes nothing, and a shipped
    # example is the closest thing this schema has to documentation.
    return {
        "name": equation.name,
        "expression": equation.expression,
        **({"doc": equation.doc} if equation.doc else {}),
        **({"inputs": list(equation.inputs)} if equation.inputs else {}),
        **({"unit": equation.unit} if equation.unit else {}),
    }
