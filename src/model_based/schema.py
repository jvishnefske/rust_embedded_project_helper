"""Which keys a document may carry, and what to say about the rest.

Every loader here reads what it recognises with `.get()` and ignores anything
else. So a document with `connectons` where it meant `connections` loads
cleanly, reports nothing, and has no signal chain -- and the only symptom is a
finding about an input that is not connected, which points somewhere else
entirely.

Worse, the loss is written back. The editor's Save asks `/system/canonical`
for "the bytes `mbsys` would write", and those bytes are
`document_to_dict(document_from_dict(...))` -- so opening a hand-edited file
and pressing Save deletes the key. In a tool whose claim is that the model is
text your team reviews, that deletion arrives in `git diff` as a clean removal
attributable to the person who saved it, with nothing anywhere having said a
word. A `.slx` at least does not pretend you can hand-edit it.

So the vocabulary is written down. It is a list rather than a schema language
because it has one job -- name the keys, name the path, and say what was
meant -- and because a reader can check it against the loaders by eye.

WHAT IS NOT VALIDATED, and this is the part to get right: several dicts have
user-chosen keys. A block's `params` are named by its kind, a `stimulus` is
named by the model's inputs, a telemetry `fields` by the message's fields.
Validating those as schema would reject every real document, so each one is
marked open below and its contents are not walked.
"""

from __future__ import annotations

from typing import Any

#: `path -> keys`, where a path is the document position with `[]` for "each
#: element of this list". A path present here with `OPEN` as its value is a
#: dict whose keys the user chooses; nothing inside it is checked.
OPEN = frozenset()

SCHEMA: dict[str, frozenset[str]] = {
    "": frozenset({
        "name", "equations", "machines", "channels", "device", "requirements",
        "checks", "scenarios", "blockKinds", "composites", "blocks",
    }),

    "blocks": frozenset({"name", "blocks", "connections", "inputs", "outputs",
                         "stimulus"}),
    "blocks.blocks[]": frozenset({"id", "kind", "params", "rate_hz"}),
    "blocks.blocks[].params": OPEN,          # named by the block's kind
    "blocks.stimulus": OPEN,                 # named by the model's inputs
    "blocks.connections[]": frozenset({"source", "target"}),
    "blocks.connections[].source": frozenset({"block", "port"}),
    "blocks.connections[].target": frozenset({"block", "port"}),

    "equations[]": frozenset({"name", "expression", "doc", "inputs", "unit"}),

    "machines[]": frozenset({"name", "initial", "states", "events", "variables",
                             "inputs", "transitions"}),
    # A state or an event may also be a bare string, which is skipped.
    "machines[].states[]": frozenset({"name", "on_entry", "on_exit", "parent",
                                      "initial", "doc"}),
    "machines[].events[]": frozenset({"name", "doc"}),
    "machines[].variables[]": frozenset({"name", "initial", "doc"}),
    "machines[].transitions[]": frozenset({"state", "event", "target", "guard",
                                           "actions", "internal", "doc"}),

    "channels": frozenset({"name", "types", "channels", "nodes"}),
    "channels.types[]": frozenset({"name", "fields", "doc"}),
    "channels.types[].fields[]": frozenset({"name", "ty", "count", "doc"}),
    "channels.channels[]": frozenset({"name", "type", "transport", "config",
                                      "rate_hz", "depth", "reliable", "ordered",
                                      "doc"}),
    "channels.channels[].config": OPEN,      # named by the transport
    "channels.nodes[]": frozenset({"name", "publishes", "subscribes", "doc"}),

    "device": frozenset({"chip", "machine", "baud", "interface", "inputs",
                         "timers", "compute", "telemetry", "node",
                         "i2c_address", "tuning"}),
    "device.inputs[]": frozenset({"channel", "event", "when", "doc"}),
    "device.timers[]": frozenset({"event", "hz", "doc"}),
    "device.compute": frozenset({"on", "inputs"}),
    "device.compute.inputs": OPEN,           # named by the graph's inputs
    "device.telemetry": frozenset({"channel", "fields"}),
    "device.telemetry.fields": OPEN,         # named by the message's fields
    "device.tuning": frozenset({"channel", "fields"}),
    "device.tuning.fields": OPEN,            # named by the message's fields

    "requirements[]": frozenset({"id", "text"}),

    "checks[]": frozenset({"id", "signal", "expect", "verifies", "start", "end",
                           "scenarios", "after", "mode"}),
    "checks[].after": frozenset({"signal", "holds"}),

    "scenarios[]": frozenset({"id", "stimulus", "steps", "dt", "doc", "event"}),
    "scenarios[].stimulus": OPEN,            # named by the model's inputs

    # `state_fields` and the raw-Rust bodies are deliberately absent: a
    # document may not carry them, and saying so is better than dropping them.
    "blockKinds[]": frozenset({"name", "doc", "inputs", "outputs", "params",
                               "step", "output", "updates", "rate_transition"}),
    "blockKinds[].updates[]": frozenset({"field", "expr"}),

    "composites[]": frozenset({"name", "doc", "inputs", "outputs", "params",
                               "blocks", "connections"}),
    "composites[].blocks[]": frozenset({"id", "kind", "params", "rate_hz"}),
    "composites[].blocks[].params": OPEN,    # named by the kind, and may be
                                             # expressions over the composite's
    "composites[].connections[]": frozenset({"source", "target"}),
    "composites[].connections[].source": frozenset({"block", "port"}),
    "composites[].connections[].target": frozenset({"block", "port"}),
}


def unknown_keys(document: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """Every key no loader reads, as `(where, key, what was expected)`.

    Walks only paths the schema names. A value at an unnamed path is not
    inspected -- absent from `SCHEMA` means "not a schema-shaped object",
    which is how the open dicts and every scalar are left alone.
    """
    found: list[tuple[str, str, list[str]]] = []
    _walk(document, "", found)
    return found


def _walk(value: Any, path: str, found: list) -> None:
    known = SCHEMA.get(path)
    if known is None or not isinstance(value, dict):
        return
    if not known:  # an open dict: the user names these
        return
    for key in value:
        if key not in known:
            found.append((path or "the document", key, sorted(known)))
            continue
        child = value[key]
        here = f"{path}.{key}" if path else key
        if isinstance(child, list):
            for item in child:
                _walk(item, f"{here}[]", found)
        else:
            _walk(child, here, found)
