"""Loading a model and its requirements from JSON.

One file holds both, because a model and the requirements it satisfies are
only meaningful together -- splitting them across files makes a half-loaded
state representable, and every consumer would then have to handle it.

Schema::

    {
      "elements":     [{"id": .., "kind": .., "name": ?, "attrs": ?}],
      "relations":    [{"source": .., "kind": .., "target": ..}],
      "requirements": [{"id": .., "text": .., "parent": ?, "attrs": ?}],
      "traces":       [{"source": .., "kind": .., "requirement": ..}]
    }

Load order is load-bearing and is fixed here: elements before relations (a
relation checks both endpoints), and requirements before traces (a trace checks
the requirement end). Any other order rejects a valid file.
"""

from __future__ import annotations

import json
from pathlib import Path

from model_based.model import Element, Model
from model_based.requirements import Requirement, RequirementSet, TraceKind


def loads(text: str) -> tuple[Model, RequirementSet]:
    """Parses a model document. Raises for any structural violation."""
    doc = json.loads(text)
    if not isinstance(doc, dict):
        raise ValueError("model document must be a JSON object")

    model = Model()
    for raw in doc.get("elements", []):
        model.add(
            Element(
                id=raw["id"],
                kind=raw["kind"],
                name=raw.get("name", ""),
                attrs=dict(raw.get("attrs", {})),
            )
        )
    for raw in doc.get("relations", []):
        model.relate(raw["source"], raw["kind"], raw["target"])

    requirements = RequirementSet()
    for raw in doc.get("requirements", []):
        requirements.add(
            Requirement(
                id=raw["id"],
                text=raw["text"],
                parent=raw.get("parent"),
                attrs=dict(raw.get("attrs", {})),
            )
        )
    for raw in doc.get("traces", []):
        requirements.trace(raw["source"], TraceKind(raw["kind"]), raw["requirement"])

    return model, requirements


def load(path: str | Path) -> tuple[Model, RequirementSet]:
    return loads(Path(path).read_text(encoding="utf-8"))


def dumps(model: Model, requirements: RequirementSet, *, indent: int = 2) -> str:
    """Serializes back to the same schema. ``loads(dumps(x)) == x`` structurally."""
    doc = {
        "elements": [
            {"id": e.id, "kind": e.kind, "name": e.name, "attrs": e.attrs}
            for e in model.elements
        ],
        "relations": [
            {"source": r.source, "kind": r.kind, "target": r.target}
            for r in model.relations
        ],
        "requirements": [
            {"id": r.id, "text": r.text, "parent": r.parent, "attrs": r.attrs}
            for r in requirements.requirements
        ],
        "traces": [
            {"source": t.source, "kind": t.kind.value, "requirement": t.requirement}
            for t in requirements.traces
        ],
    }
    return json.dumps(doc, indent=indent) + "\n"
