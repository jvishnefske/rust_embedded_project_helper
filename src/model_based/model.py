"""The system structure: typed elements joined by typed relations.

The model is deliberately UNTYPED at the metamodel level -- an element's
``kind`` is a free string rather than a closed enum. A fixed metamodel is the
thing most likely to be wrong on day one, and widening one later is a breaking
change for every stored model. Validation reads ``kind`` and can be as strict
as a project wants without the core committing to a vocabulary.

What the core DOES enforce is referential integrity: a relation may not name an
element that does not exist, and an id may not be reused. Those are the errors
that make every later query meaningless, so they are refused at insertion
rather than reported by the validator.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class ModelError(ValueError):
    """Raised for a structural violation the model refuses to store."""


@dataclass(frozen=True, slots=True)
class Element:
    """A node: a component, an interface, an actor, a function.

    ``kind`` is free text by design (see the module docstring).
    """

    id: str
    kind: str
    name: str = ""
    attrs: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id:
            raise ModelError("element id must be non-empty")
        if not self.kind:
            raise ModelError(f"element {self.id!r} must have a kind")


@dataclass(frozen=True, slots=True)
class Relation:
    """A directed edge between two elements, e.g. ``contains``, ``flows_to``."""

    source: str
    kind: str
    target: str

    def __post_init__(self) -> None:
        if not self.kind:
            raise ModelError(
                f"relation {self.source!r} -> {self.target!r} must have a kind"
            )


class Model:
    """A set of elements and the relations between them."""

    def __init__(self) -> None:
        self._elements: dict[str, Element] = {}
        self._relations: list[Relation] = []

    # -- construction -----------------------------------------------------

    def add(self, element: Element) -> Element:
        """Adds `element`. A duplicate id is an error, not an overwrite.

        Silently replacing would make load order significant, and a model
        assembled from several files would then depend on the order they were
        merged in -- a bug that shows up as a wrong answer much later.
        """
        if element.id in self._elements:
            raise ModelError(f"duplicate element id {element.id!r}")
        self._elements[element.id] = element
        return element

    def relate(self, source: str, kind: str, target: str) -> Relation:
        """Relates two EXISTING elements.

        Refusing a dangling endpoint here rather than in the validator is
        deliberate: a relation to a missing element makes every traversal
        through it wrong, so it is a storage error rather than a finding.
        """
        for endpoint in (source, target):
            if endpoint not in self._elements:
                raise ModelError(
                    f"relation {source!r} -{kind}-> {target!r} names unknown "
                    f"element {endpoint!r}"
                )
        relation = Relation(source, kind, target)
        self._relations.append(relation)
        return relation

    # -- queries ----------------------------------------------------------

    def __contains__(self, element_id: object) -> bool:
        return element_id in self._elements

    def __len__(self) -> int:
        return len(self._elements)

    @property
    def elements(self) -> tuple[Element, ...]:
        """Every element, in insertion order."""
        return tuple(self._elements.values())

    @property
    def relations(self) -> tuple[Relation, ...]:
        """Every relation, in insertion order."""
        return tuple(self._relations)

    def get(self, element_id: str) -> Element:
        try:
            return self._elements[element_id]
        except KeyError:
            raise ModelError(f"unknown element {element_id!r}") from None

    def of_kind(self, kind: str) -> tuple[Element, ...]:
        return tuple(e for e in self._elements.values() if e.kind == kind)

    def outgoing(self, element_id: str, kind: str | None = None) -> tuple[Relation, ...]:
        return tuple(
            r
            for r in self._relations
            if r.source == element_id and (kind is None or r.kind == kind)
        )

    def incoming(self, element_id: str, kind: str | None = None) -> tuple[Relation, ...]:
        return tuple(
            r
            for r in self._relations
            if r.target == element_id and (kind is None or r.kind == kind)
        )
