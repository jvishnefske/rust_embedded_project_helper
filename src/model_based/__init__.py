"""A small model-based systems engineering core, and what is generated from it.

The MBSE half, deliberately kept separate:

- ``model``        the system structure: typed elements and typed relations.
- ``requirements`` what the system must do, and the links that claim an
  element satisfies a requirement or a case verifies it.
- ``validate``     the consistency questions worth asking of the pair.

The split is the point. Structure and intent are modelled independently and
joined only by explicit trace links, so an unsatisfied requirement and a
dangling link are both findings rather than silent gaps.

The design half, which generates `no_std` Rust:

- ``blocks``/``graph``/``codegen``  block diagrams, scheduled and compiled.
- ``expr``/``render``/``equations`` equations in the C `math.h` / Python
  `math` intersection, rendered into all three languages.
- ``channels``     pubsub topics, checked against what the transport can do.
- ``statemachine`` event-triggered machines held as a transition table.
- ``project``      one document, one crate.

Every validator in both halves reports the same ``Finding``, so a caller that
wants the whole picture concatenates the lists and sorts once.
"""

from model_based.channels import Channel, ChannelSystem, MessageType, Transport
from model_based.equations import Equation
from model_based.findings import Finding, Severity, sort_findings
from model_based.model import Element, Model, Relation
from model_based.project import SystemDocument, validate_document
from model_based.requirements import Requirement, Trace, TraceKind
from model_based.statemachine import StateMachine, State, Transition
from model_based.validate import validate

__all__ = [
    "Element",
    "Model",
    "Relation",
    "Requirement",
    "Trace",
    "TraceKind",
    "Finding",
    "Severity",
    "sort_findings",
    "validate",
    "Channel",
    "ChannelSystem",
    "MessageType",
    "Transport",
    "Equation",
    "StateMachine",
    "State",
    "Transition",
    "SystemDocument",
    "validate_document",
]
__version__ = "0.1.0"
