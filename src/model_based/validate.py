"""The consistency questions worth asking of a model and its requirements.

Every check here reports rather than raises. The structural errors that make a
model meaningless (duplicate ids, dangling relation endpoints) are already
refused at insertion by `model` and `requirements`; what is left is the class
of finding a project needs to SEE and then decide about, which is not the same
as an error.

Severity is a two-value scale on purpose. ``ERROR`` means the finding makes
some claim in the model false -- a trace naming an element nobody defined.
``WARNING`` means the model is coherent but incomplete, which is the normal
state of a system under design and must not fail a build by default.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from model_based.model import Model
from model_based.requirements import RequirementSet, TraceKind

Severity = Literal["ERROR", "WARNING"]


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    code: str
    subject: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity}: {self.code}: {self.subject}: {self.message}"


def validate(model: Model, requirements: RequirementSet) -> list[Finding]:
    """Returns every finding, ERRORs first, then by code and subject.

    Sorted so two runs over the same inputs produce identical output: a
    findings list that reorders run to run cannot be diffed, and a report you
    cannot diff is one nobody notices a regression in.
    """
    findings: list[Finding] = []

    # A trace whose source names nothing is a false claim, not a gap: it looks
    # like coverage in any count that does not check the endpoint.
    for trace in requirements.traces:
        if trace.kind is TraceKind.REFINES:
            if trace.source not in requirements:
                findings.append(
                    Finding(
                        "ERROR",
                        "dangling-trace",
                        trace.source,
                        f"refines {trace.requirement!r} but is not a known requirement",
                    )
                )
        elif trace.source not in model:
            findings.append(
                Finding(
                    "ERROR",
                    "dangling-trace",
                    trace.source,
                    f"{trace.kind.value} {trace.requirement!r} but is not a known "
                    "model element",
                )
            )

    # A parent nobody wrote breaks the hierarchy the coverage roll-up walks.
    for requirement in requirements.requirements:
        if requirement.parent is not None and requirement.parent not in requirements:
            findings.append(
                Finding(
                    "ERROR",
                    "unknown-parent",
                    requirement.id,
                    f"parent {requirement.parent!r} does not exist",
                )
            )

    # Coverage. A LEAF requirement must be satisfied directly; a parent may be
    # covered by its children, so it is reported only when it has neither its
    # own satisfying element nor any children to inherit from.
    for requirement in requirements.requirements:
        satisfied = requirements.traces_to(requirement.id, TraceKind.SATISFIES)
        children = requirements.children(requirement.id)
        if not satisfied and not children:
            findings.append(
                Finding(
                    "WARNING",
                    "unsatisfied",
                    requirement.id,
                    "no element satisfies it and it has no children to inherit from",
                )
            )
        if not requirements.traces_to(requirement.id, TraceKind.VERIFIES) and not children:
            findings.append(
                Finding(
                    "WARNING",
                    "unverified",
                    requirement.id,
                    "nothing verifies it",
                )
            )

    # An element tracing to no requirement is unjustified scope -- the mirror
    # of an unsatisfied requirement, and the one people forget to look for.
    traced = {t.source for t in requirements.traces}
    for element in model.elements:
        if element.id not in traced:
            findings.append(
                Finding(
                    "WARNING",
                    "untraced-element",
                    element.id,
                    f"{element.kind} satisfies no requirement",
                )
            )

    order: dict[str, int] = {"ERROR": 0, "WARNING": 1}
    findings.sort(key=lambda f: (order[f.severity], f.code, f.subject))
    return findings
