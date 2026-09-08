"""One document, the `no_std` Rust generated from it, and the evidence they agree.

- ``blocks``/``graph``/``codegen``  block diagrams, scheduled and compiled.
- ``expr``/``render``/``equations`` equations in the C `math.h` / Python
  `math` intersection, rendered into all three languages.
- ``channels``     pubsub topics, checked against what the transport can do.
- ``statemachine`` event-triggered machines held as a transition table.
- ``project``      one document, one crate.
- ``checks``       what the model must do, and whether a scenario shows it.
- ``differential`` the generated Rust driven by the document's own scenarios
  and compared against the interpreter on f32 bit patterns.

An earlier ``model``/``requirements``/``validate`` trio held a separate typed
element-and-relation model with its own trace links. ``checks`` superseded it
-- requirements there are judged over scenarios that actually run -- and it
was removed rather than left as a second answer to the same question.

Every validator reports the same ``Finding``, so a caller that
wants the whole picture concatenates the lists and sorts once.
"""

from model_based.channels import Channel, ChannelSystem, MessageType, Transport
from model_based.equations import Equation
from model_based.findings import Finding, Severity, sort_findings
from model_based.project import SystemDocument, validate_document
from model_based.statemachine import StateMachine, State, Transition

__all__ = [
    "Finding",
    "Severity",
    "sort_findings",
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
