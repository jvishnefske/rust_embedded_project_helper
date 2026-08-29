"""A small model-based systems engineering core.

Three things, deliberately kept separate:

- ``model``        the system structure: typed elements and typed relations.
- ``requirements`` what the system must do, and the links that claim an
  element satisfies a requirement or a case verifies it.
- ``validate``     the consistency questions worth asking of the pair.

The split is the point. Structure and intent are modelled independently and
joined only by explicit trace links, so an unsatisfied requirement and a
dangling link are both findings rather than silent gaps.
"""

from model_based.model import Element, Model, Relation
from model_based.requirements import Requirement, Trace, TraceKind
from model_based.validate import Finding, validate

__all__ = [
    "Element",
    "Model",
    "Relation",
    "Requirement",
    "Trace",
    "TraceKind",
    "Finding",
    "validate",
]
__version__ = "0.1.0"
