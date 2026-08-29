"""Requirements, and the trace links that connect them to the model.

A trace link is an explicit CLAIM ("this element satisfies that requirement"),
never an inference. Nothing here derives satisfaction from naming, containment
or any other heuristic: an unsatisfied requirement should be visible, and a
model that guesses at satisfaction hides exactly the gap the discipline exists
to expose.

Requirements form a tree via ``parent``, so a high-level requirement can be
satisfied indirectly -- by its children being satisfied -- which
``validate.validate`` treats as its own, weaker, kind of coverage.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class RequirementError(ValueError):
    """Raised for a requirement-set violation refused at insertion."""


class TraceKind(str, Enum):
    """The kinds of claim a trace link can make."""

    SATISFIES = "satisfies"
    """A model element implements the requirement."""
    VERIFIES = "verifies"
    """A test or analysis demonstrates the requirement holds."""
    REFINES = "refines"
    """One requirement makes another more specific."""


@dataclass(frozen=True, slots=True)
class Requirement:
    id: str
    text: str
    parent: str | None = None
    attrs: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id:
            raise RequirementError("requirement id must be non-empty")
        if not self.text:
            raise RequirementError(f"requirement {self.id!r} must have text")
        if self.parent == self.id:
            raise RequirementError(f"requirement {self.id!r} is its own parent")


@dataclass(frozen=True, slots=True)
class Trace:
    """A claim linking a model element (or another requirement) to a requirement."""

    source: str
    kind: TraceKind
    requirement: str


class RequirementSet:
    """The requirements, their hierarchy, and the trace links into a model."""

    def __init__(self) -> None:
        self._requirements: dict[str, Requirement] = {}
        self._traces: list[Trace] = []

    def add(self, requirement: Requirement) -> Requirement:
        if requirement.id in self._requirements:
            raise RequirementError(f"duplicate requirement id {requirement.id!r}")
        self._requirements[requirement.id] = requirement
        return requirement

    def trace(self, source: str, kind: TraceKind, requirement: str) -> Trace:
        """Records a claim.

        The REQUIREMENT end must exist -- a link to a requirement nobody wrote
        is a typo, and accepting it would silently inflate coverage. The SOURCE
        end is checked against the model by `validate`, not here, because a
        requirement set is useful on its own before any model exists.
        """
        if requirement not in self._requirements:
            raise RequirementError(f"unknown requirement {requirement!r}")
        link = Trace(source, TraceKind(kind), requirement)
        self._traces.append(link)
        return link

    def __contains__(self, requirement_id: object) -> bool:
        return requirement_id in self._requirements

    def __len__(self) -> int:
        return len(self._requirements)

    @property
    def requirements(self) -> tuple[Requirement, ...]:
        return tuple(self._requirements.values())

    @property
    def traces(self) -> tuple[Trace, ...]:
        return tuple(self._traces)

    def get(self, requirement_id: str) -> Requirement:
        try:
            return self._requirements[requirement_id]
        except KeyError:
            raise RequirementError(f"unknown requirement {requirement_id!r}") from None

    def children(self, requirement_id: str) -> tuple[Requirement, ...]:
        return tuple(
            r for r in self._requirements.values() if r.parent == requirement_id
        )

    def traces_to(
        self, requirement_id: str, kind: TraceKind | None = None
    ) -> tuple[Trace, ...]:
        return tuple(
            t
            for t in self._traces
            if t.requirement == requirement_id and (kind is None or t.kind == kind)
        )
