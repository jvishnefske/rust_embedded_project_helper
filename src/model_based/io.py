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
import os
from pathlib import Path

from model_based.model import Element, Model
from model_based.requirements import Requirement, RequirementSet, TraceKind


class DocumentError(ValueError):
    """Raised for a document of the wrong shape: a missing key, a number where
    a name goes, an array where an object goes."""


def _records(doc: dict, key: str) -> list[dict]:
    """The list under `key`, each entry an object -- or a ValueError saying so."""
    records = doc.get(key, [])
    if not isinstance(records, list):
        raise DocumentError(f"{key!r} must be a JSON array")
    for index, raw in enumerate(records):
        if not isinstance(raw, dict):
            raise DocumentError(f"{key}[{index}] must be a JSON object")
    return records


def _text(raw: dict, where: str, key: str, default: str | None = None) -> str:
    """A string field. Missing is an error unless there is a default."""
    if key not in raw:
        if default is None:
            raise DocumentError(f"{where} has no {key!r}")
        return default
    value = raw[key]
    if not isinstance(value, str):
        raise DocumentError(f"{where}.{key} must be a string")
    return value


def _attrs(raw: dict, where: str) -> dict[str, str]:
    attrs = raw.get("attrs", {})
    if not isinstance(attrs, dict):
        raise DocumentError(f"{where}.attrs must be a JSON object")
    return dict(attrs)


def loads(text: str) -> tuple[Model, RequirementSet]:
    """Parses a model document. Raises ValueError for any structural violation.

    That includes a document of the wrong SHAPE -- a missing key, a number
    where a name goes, an array where an object goes -- which used to escape
    as whatever `KeyError` or `TypeError` the first bad access happened to
    raise, so a caller catching ValueError still got a traceback.
    """
    try:
        doc = json.loads(text)
    except RecursionError:
        raise DocumentError("model document nests too deeply") from None
    if not isinstance(doc, dict):
        raise ValueError("model document must be a JSON object")

    model = Model()
    for index, raw in enumerate(_records(doc, "elements")):
        where = f"elements[{index}]"
        model.add(
            Element(
                id=_text(raw, where, "id"),
                kind=_text(raw, where, "kind"),
                name=_text(raw, where, "name", ""),
                attrs=_attrs(raw, where),
            )
        )
    for index, raw in enumerate(_records(doc, "relations")):
        where = f"relations[{index}]"
        model.relate(_text(raw, where, "source"), _text(raw, where, "kind"),
                     _text(raw, where, "target"))

    requirements = RequirementSet()
    for index, raw in enumerate(_records(doc, "requirements")):
        where = f"requirements[{index}]"
        parent = raw.get("parent")
        if parent is not None and not isinstance(parent, str):
            raise DocumentError(f"{where}.parent must be a string or null")
        requirements.add(
            Requirement(
                id=_text(raw, where, "id"),
                text=_text(raw, where, "text"),
                parent=parent,
                attrs=_attrs(raw, where),
            )
        )
    for index, raw in enumerate(_records(doc, "traces")):
        where = f"traces[{index}]"
        requirements.trace(_text(raw, where, "source"),
                           TraceKind(_text(raw, where, "kind")),
                           _text(raw, where, "requirement"))

    return model, requirements


class OutsideRootError(ValueError):
    """Raised for a document path that resolves outside the directory it is
    allowed to come from."""


def confine(path: str | Path, root: str | Path) -> Path:
    """``path`` resolved inside ``root``, or `OutsideRootError`.

    A relative path is taken relative to ``root``. Both are resolved first --
    symlinks followed, ``..`` collapsed -- so neither ``../../etc/passwd`` nor a
    link that points out of the tree gets past the comparison, which is made
    on whole path components rather than on string prefixes (``/srv/a`` is
    not inside ``/srv/ab``).
    """
    base = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(base, os.fspath(path)))
    if os.path.commonpath([base, candidate]) != base:
        raise OutsideRootError(f"{os.fspath(path)!r} is outside {base}")
    return Path(candidate)


def load(path: str | Path, *, root: str | Path | None = None) -> tuple[Model, RequirementSet]:
    """Reads a model document from a file under ``root``.

    ``root`` defaults to the current directory: the CLI validates documents
    from the tree it is run in, and a path that climbs out of it is refused
    with `OutsideRootError` (a ValueError) rather than read.
    """
    target = confine(path, Path.cwd() if root is None else root)
    with open(target, encoding="utf-8") as handle:
        return loads(handle.read())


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
