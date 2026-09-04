"""Every capability the document can carry, and whether anyone can reach it.

Three iterations running found the same defect: something modelled, validated,
generated, oracle-supported and tested, which the editor could not author. The
block graph before iteration 6, `compute` for twenty-two iterations, `timers`
for eight, and requirements and checks for five.

No test fails for that, because every other test drives the model directly. So
this one is not a detector -- attempts at detecting it by pattern were wrong in
both directions, calling `internal` unreachable when it has a checkbox -- it is
a **register**. Every field the schema can carry is listed here as reachable or
deferred, with a reason, and a field that is neither fails. Adding a capability
therefore means deciding, in writing, whether a person can use it.
"""

import dataclasses
import sys
import typing
import unittest

import model_based
from model_based.project import SystemDocument

_MODULES = ("statemachine", "channels", "equations", "device", "graph",
            "checks", "simulate", "project")
for _name in _MODULES:
    __import__(f"model_based.{_name}")


def _hints(cls):
    namespace = dict(vars(sys.modules[cls.__module__]))
    for name in _MODULES:
        namespace.update(vars(getattr(model_based, name)))
    return typing.get_type_hints(cls, namespace)


def _leaf(annotation):
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    while args:
        annotation = args[0]
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
    return annotation


def schema_fields(cls=SystemDocument, path="", depth=0, seen=()):
    """Every dotted field the document can carry.

    Walked from the dataclasses rather than from a worked example, because an
    example only exercises what somebody happened to write: deriving it from
    the documents missed `states[].parent` and `transitions[].internal`
    entirely, which is how a whole feature stays invisible.
    """
    if depth > 4 or cls in seen:
        return
    for name, annotation in _hints(cls).items():
        here = f"{path}.{name}".lstrip(".")
        yield here
        target = _leaf(annotation)
        if dataclasses.is_dataclass(target):
            yield from schema_fields(target, f"{here}[]", depth + 1, seen + (cls,))


#: Fields a person can set in the editor, and where.
REACHABLE = {
    "name": "the document name, in the header",
    "equations": "Equations pane", "equations[].name": "Equations pane",
    "equations[].expression": "Equations pane", "equations[].doc": "Equations pane",
    "equations[].inputs": "Equations pane", "equations[].unit": "Equations pane",
    "machines": "State machines pane", "machines[].name": "State machines pane",
    "machines[].initial": "State machines pane",
    "machines[].states": "States card", "machines[].states[].name": "States card",
    "machines[].states[].parent": "States card, 'Inside'",
    "machines[].states[].initial": "States card, 'Starts in'",
    "machines[].states[].on_entry": "States card",
    "machines[].states[].on_exit": "States card",
    "machines[].events": "Events card", "machines[].events[].name": "Events card",
    "machines[].variables": "Variables card",
    "machines[].variables[].name": "Variables card",
    "machines[].variables[].initial": "Variables card",
    "machines[].variables[].doc": "Variables card",
    "machines[].inputs": "Reads from the block diagram card",
    "machines[].transitions": "Transitions card",
    "machines[].transitions[].state": "Transitions card",
    "machines[].transitions[].event": "Transitions card",
    "machines[].transitions[].guard": "Transitions card",
    "machines[].transitions[].target": "Transitions card",
    "machines[].transitions[].actions": "Transitions card",
    "machines[].transitions[].internal": "Transitions card, the 'Int.' checkbox",
    "channels": "Channels pane", "channels[].name": "Channels pane",
    "channels[].types": "Message types card",
    "channels[].types[].name": "Message types card",
    "channels[].types[].doc": "Message types card",
    "channels[].types[].fields": "Message types card",
    "channels[].types[].fields[].name": "Message types card",
    "channels[].types[].fields[].ty": "Message types card",
    "channels[].types[].fields[].count": "Message types card",
    "channels[].channels": "Channels table",
    "channels[].channels[].name": "Channels table",
    "channels[].channels[].type": "Channels table",
    "channels[].channels[].transport": "Channels table",
    "channels[].channels[].config": "Channels table",
    "channels[].channels[].rate_hz": "Channels table",
    "channels[].channels[].depth": "Channels table",
    "channels[].channels[].reliable": "Channels table",
    "channels[].channels[].ordered": "Channels table",
    "channels[].nodes": "Nodes card", "channels[].nodes[].name": "Nodes card",
    "channels[].nodes[].publishes": "Nodes card",
    "channels[].nodes[].subscribes": "Nodes card",
    "blocks": "Blocks pane", "blocks[].name": "Blocks pane",
    "blocks[].inputs": "Blocks pane", "blocks[].outputs": "Blocks pane",
    "blocks[].blocks": "Blocks table", "blocks[].blocks[].id": "Blocks table",
    "blocks[].blocks[].kind": "Blocks table",
    "blocks[].blocks[].params": "Blocks table",
    "blocks[].blocks[].rate_hz": "Blocks table",
    "blocks[].connections": "Connections table",
    "blocks[].connections[].source": "Connections table",
    "blocks[].connections[].source[].block": "Connections table",
    "blocks[].connections[].source[].port": "Connections table",
    "blocks[].connections[].target": "Connections table",
    "blocks[].connections[].target[].block": "Connections table",
    "blocks[].connections[].target[].port": "Connections table",
    "scenarios": "Scope card", "scenarios[].id": "Scope card",
    "scenarios[].stimulus": "Scope card", "scenarios[].steps": "Scope card",
    "scenarios[].dt": "Scope card", "scenarios[].event": "Scope card, 'Raises'",
    "requirements": "What the system must do card",
    "requirements[].id": "What the system must do card",
    "requirements[].text": "What the system must do card",
    "checks": "Checks card", "checks[].id": "Checks card",
    "checks[].verifies": "Checks card", "checks[].signal": "Checks card",
    "checks[].expect": "Checks card", "checks[].mode": "Checks card",
    "checks[].start": "Checks card", "checks[].end": "Checks card",
    "checks[].scenarios": "Checks card", "checks[].after": "Checks card",
    "checks[].after[].signal": "Checks card", "checks[].after[].holds": "Checks card",
    "device": "Device pane", "device[].chip": "Device pane",
    "device[].machine": "Device pane", "device[].interface": "Device pane",
    "device[].baud": "Device pane",
    "device[].inputs": "Messages that raise events card",
    "device[].inputs[].channel": "Messages that raise events card",
    "device[].inputs[].event": "Messages that raise events card",
    "device[].inputs[].when": "Messages that raise events card",
    "device[].timers": "Raised by time card",
    "device[].timers[].event": "Raised by time card",
    "device[].timers[].hz": "Raised by time card",
    "device[].timers[].doc": "Raised by time card",
    "device[].compute": "Runs the block diagram card",
    "device[].compute[].on": "Runs the block diagram card",
    "device[].compute[].inputs": "Runs the block diagram card",
    "device[].telemetry": "Telemetry card",
    "device[].telemetry[].channel": "Telemetry card",
    "device[].telemetry[].fields": "Telemetry card",
    "device[].node": "Device card, 'Node' -- which participant of the channel "
                     "system this part is",
    "device[].i2c_address": "Device card, 'I2C address' -- where a peer listens "
                            "on the bus, for the generated I2cLink",
    "device[].tuning": "Tuning card, 'Accept tuning on a channel'",
    "device[].tuning[].channel": "Tuning card, 'Channel'",
    "device[].tuning[].fields": "Tuning card, one row per message field, "
                                "naming the block parameter it writes",
    # Block kinds a document defines: the "Block kinds this model defines" card.
    "kinds": "Block kinds card",
    "kinds[].name": "Block kinds card, 'Name'",
    "kinds[].doc": "Block kinds card, the description under each row",
    "kinds[].inputs": "Block kinds card, 'In'",
    "kinds[].inputs[].name": "Block kinds card, 'In' -- a port IS its name",
    "kinds[].outputs": "Block kinds card, 'Out'",
    "kinds[].outputs[].name": "Block kinds card, 'Out'",
    "kinds[].params": "Block kinds card, 'Parameters'",
    "kinds[].params[].name": "Block kinds card, 'Parameters'",
    "kinds[].step_expr": "Block kinds card, 'Computes'",
    "kinds[].output_expr": "Block kinds card, state row, 'outputs'",
    "kinds[].updates": "Block kinds card, state row, '+ state'",
    "kinds[].rate_transition": "Block kinds card, 'crosses rates'",

    # Composites: the Blocks pane edits one by switching which graph it is on.
    # A composite has the same shape as the model -- inputs, outputs, blocks,
    # connections -- so the same cards edit either, which is why none of this
    # needed a second editor.
    "composites": "Editing card, the composite chips",
    "composites[].name": "Editing card chip, then the Name field",
    "composites[].doc": "Editing card, the description beside the chip",
    "composites[].inputs": "the Inputs field, while editing a composite",
    "composites[].outputs": "the Outputs field, while editing a composite",
    "composites[].params": "the Parameters field, while editing a composite",
    "composites[].blocks": "Blocks card, while editing a composite",
    "composites[].blocks[].id": "Blocks card, while editing a composite",
    "composites[].blocks[].kind": "Blocks card, while editing a composite",
    "composites[].blocks[].params": "Blocks card -- a text field there, not a "
                                    "number, because a parameter inside a "
                                    "composite may be an expression over its own",
    "composites[].blocks[].rate_hz": "Blocks card, while editing a composite",
    "composites[].connections": "Connections card, or drawn on the diagram",
    "composites[].connections[].source": "Connections card, or the diagram",
    "composites[].connections[].source[].block": "Connections card, or the diagram",
    "composites[].connections[].source[].port": "Connections card, or the diagram",
    "composites[].connections[].target": "Connections card, or the diagram",
    "composites[].connections[].target[].block": "Connections card, or the diagram",
    "composites[].connections[].target[].port": "Connections card, or the diagram",
}

#: Fields nobody can set, and the reason that is acceptable for now.
DEFERRED = {
    # `blocks` is the EXPANDED graph and `source_blocks` is what was written.
    # The editor edits the document as JSON and never sees either name: it
    # edits `blocks` in the file, which is the authored form. These fields
    # exist so two dozen Python consumers cannot accidentally compute with a
    # model that is not the one on disk.
    "source_blocks": "the authored graph, kept for serialisation; the editor "
                     "edits the same thing under `blocks` in the document",
    "source_blocks[].name": "see source_blocks",
    "source_blocks[].inputs": "see source_blocks",
    "source_blocks[].outputs": "see source_blocks",
    "source_blocks[].stimulus": "see source_blocks",
    "source_blocks[].blocks": "see source_blocks",
    "source_blocks[].blocks[].id": "see source_blocks",
    "source_blocks[].blocks[].kind": "see source_blocks",
    "source_blocks[].blocks[].params": "see source_blocks",
    "source_blocks[].blocks[].rate_hz": "see source_blocks",
    "source_blocks[].connections": "see source_blocks",
    "source_blocks[].connections[].source": "see source_blocks",
    "source_blocks[].connections[].source[].block": "see source_blocks",
    "source_blocks[].connections[].source[].port": "see source_blocks",
    "source_blocks[].connections[].target": "see source_blocks",
    "source_blocks[].connections[].target[].block": "see source_blocks",
    "source_blocks[].connections[].target[].port": "see source_blocks",
    "composite_error": "what went wrong expanding a composite; reported as a "
                       "finding, never authored",
    "scenarios[].raises": "the Raises table on the scenario card: a time and "
                          "an event, added with `+ Raise one event, once`",
    "wrong_shapes": "values of the right name and the wrong kind; reported "
                    "as a finding naming what belongs there, never authored "
                    "-- the editor cannot produce one, since every input it "
                    "offers is typed by the control that writes it",
    "missing_keys": "keys a loader needs and the document does not have; "
                    "reported as a finding naming what was expected, never "
                    "authored -- the editor writes every key it needs",
    "unreadable": "why a document could not be built at all; reported as a "
                  "finding instead of a traceback, never authored",
    "unknown_keys": "keys the document carried that no loader reads; reported "
                    "as a finding naming what was expected, never authored -- "
                    "the editor never produces one, since it only writes keys "
                    "it knows",
    "kinds[].state_fields": "derived from `updates` -- a state field exists "
                            "because something writes it, so authoring the "
                            "two separately could only disagree",
    "kinds[].inputs[].ty": "every signal in a block graph is f32; the document "
                           "form has no type field to reach",
    "kinds[].outputs[].ty": "every signal in a block graph is f32; the document "
                            "form has no type field to reach",
    "kinds[].params[].ty": "every parameter is f32; the document form has no "
                           "type field to reach",
    "kinds[].step_body": "raw Rust, and a document deliberately cannot carry "
                         "it: a kind that generated but could not be evaluated "
                         "would make the plot a guess about the board",
    "kinds[].output_body": "raw Rust; see kinds[].step_body",
    "kinds[].update_body": "raw Rust; see kinds[].step_body",
    "malformed_kinds": "where a kind that did not parse is kept so saving does "
                       "not delete it; reported as a finding, never authored",
    "machines[].equations": "derived at load from the document's own equations; "
                            "not authored, and never serialised",
    "machines[].states[].doc": "documentation only",
    "machines[].events[].doc": "documentation only",
    "machines[].transitions[].doc": "documentation only",
    "channels[].channels[].doc": "documentation only",
    "channels[].nodes[].doc": "documentation only",
    "channels[].types[].fields[].doc": "documentation only",
    "device[].inputs[].doc": "documentation only",
    "scenarios[].doc": "documentation only",
    "blocks[].stimulus": "the shape a document had before scenarios; read for "
                         "compatibility and never written",
}


class TestEveryFieldIsAccountedFor(unittest.TestCase):
    def test_no_field_is_unclassified(self):
        """A new capability has to be decided about, in writing."""
        fields = set(schema_fields())
        unknown = sorted(fields - set(REACHABLE) - set(DEFERRED))
        self.assertEqual(unknown, [],
                         "add each of these to REACHABLE or DEFERRED in this file")

    def test_nothing_listed_has_gone_away(self):
        """A stale entry is a claim about a field that no longer exists."""
        fields = set(schema_fields())
        stale = sorted((set(REACHABLE) | set(DEFERRED)) - fields)
        self.assertEqual(stale, [])

    def test_a_field_is_not_both(self):
        self.assertEqual(sorted(set(REACHABLE) & set(DEFERRED)), [])

    def test_every_deferral_gives_a_reason(self):
        for field, reason in DEFERRED.items():
            with self.subTest(field):
                self.assertGreater(len(reason), 15, "say why, not that")

    def test_the_walk_finds_the_fields_a_worked_example_would_miss(self):
        """The premise. Deriving this from the documents missed hierarchy and
        internal transitions, because neither example uses them."""
        fields = set(schema_fields())
        for hidden in ("machines[].states[].parent",
                       "machines[].transitions[].internal",
                       "machines[].states[].initial"):
            self.assertIn(hidden, fields)
