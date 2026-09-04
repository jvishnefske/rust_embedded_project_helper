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

    "scenarios[]": frozenset({"id", "stimulus", "steps", "dt", "doc", "event",
                              "raises"}),
    "scenarios[].raises[]": frozenset({"at", "event"}),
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


#: Keys a loader reads with `raw[...]` rather than `.get(...)`, so a document
#: without one raises where it stands instead of loading. Hand-written for the
#: same reason the vocabulary is: required-ness is a property of a key, which
#: is the only thing this module claims to know about.
#:
#: The `name`-versus-`id` split below is a wart worth seeing in one place.
#: Every other list in the document is keyed by `name` -- equations, states,
#: message types, block kinds, composites -- and these three are keyed by
#: `id`, which is most of why a first document fails to load at all.
REQUIRED: dict[str, frozenset[str]] = {
    "blocks.blocks[]": frozenset({"id", "kind"}),
    "blocks.connections[]": frozenset({"source", "target"}),
    "blocks.connections[].source": frozenset({"port"}),
    "blocks.connections[].target": frozenset({"port"}),
    "equations[]": frozenset({"name", "expression"}),
    "machines[].states[]": frozenset({"name"}),
    "machines[].events[]": frozenset({"name"}),
    "machines[].variables[]": frozenset({"name"}),
    "machines[].transitions[]": frozenset({"state", "event"}),
    "channels.types[]": frozenset({"name"}),
    "channels.types[].fields[]": frozenset({"name", "ty"}),
    "channels.channels[]": frozenset({"name", "type", "transport"}),
    "channels.nodes[]": frozenset({"name"}),
    "device.inputs[]": frozenset({"channel", "event"}),
    "device.timers[]": frozenset({"event", "hz"}),
    "device.compute": frozenset({"on"}),
    "device.telemetry": frozenset({"channel"}),
    "device.tuning": frozenset({"channel"}),
    "requirements[]": frozenset({"id"}),
    "checks[]": frozenset({"id", "signal", "expect"}),
    "checks[].after": frozenset({"signal", "holds"}),
    "scenarios[]": frozenset({"id"}),
    "scenarios[].raises[]": frozenset({"at", "event"}),
    "blockKinds[].updates[]": frozenset({"field", "expr"}),
    "composites[].blocks[]": frozenset({"id", "kind"}),
    "composites[].connections[]": frozenset({"source", "target"}),
    "composites[].connections[].source": frozenset({"port"}),
    "composites[].connections[].target": frozenset({"port"}),
}


def missing_keys(document: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """Every required key a document does not have, as `(where, key, siblings)`.

    A loader reads these with `raw[...]`, so without this the document does
    not load at all -- it raises where it stands, and a beginner sees
    `KeyError: 'id'` with no path and no idea what was expected. Worse, the
    raise happens BEFORE `unknown_keys` runs, so a document whose real problem
    is a misspelled key is diagnosed as a missing one.
    """
    found: list[tuple[str, str, list[str]]] = []
    _walk(document, "", [], found, [])
    return found


def unknown_keys(document: dict[str, Any]) -> list[tuple[str, str, list[str]]]:
    """Every key no loader reads, as `(where, key, what was expected)`.

    Walks only paths the schema names. A value at an unnamed path is not
    inspected -- absent from `SCHEMA` means "not a schema-shaped object",
    which is how the open dicts and every scalar are left alone.
    """
    found: list[tuple[str, str, list[str]]] = []
    _walk(document, "", found, [], [])
    return found


def wrong_shapes(document: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every value of the wrong kind, as `(where, wanted, found)`.

    The keys were checked and the types were not, so a document with the
    right word and the wrong shape got the loader's exception verbatim:
    `AttributeError: 'str' object has no attribute 'get'` for a `machines`
    written as a string. That is a sentence about our code, and it misleads
    besides -- `.get` implies a mapping, so the reader's next guess is that
    `machines` is keyed by name, which it is not.

    Leaf lists are still unchecked: a scalar written where a list of names
    belongs is a shape the vocabulary cannot tell from a list of objects.
    """
    found: list[tuple[str, str, str]] = []
    _walk(document, "", [], [], found)
    return found


#: What the VALUES of an open dict must be. Iteration 42 established that the
#: KEYS of these are the user's -- named by a block's kind, by the model's
#: inputs, by a message's fields -- so they are not validated. Their values
#: still have a kind, and nothing looked at it: `{"a": true}` on a gain became
#: `1.0`, because `float(True)` is, and a one-pole filter with unity gain is a
#: pass-through. The filter is gone and the document does not say so.
#:
#: `channels.channels[].config` is deliberately absent: it is transport
#: specific and has no single kind.
VALUES: dict[str, tuple[str, tuple[type, ...]]] = {
    "blocks.blocks[].params": ("a number", (int, float)),
    "blocks.stimulus": ("an expression", (str,)),
    "device.compute.inputs": ("the name of a message field", (str,)),
    "device.telemetry.fields": ("an expression", (str,)),
    "device.tuning.fields": ("a `<block>.<parameter>`", (str,)),
    "scenarios[].stimulus": ("an expression", (str,)),
    # A composite's inner parameter may be a number OR an expression over the
    # composite's own parameters -- `-kd / dt` -- which is what makes two
    # instances able to differ by something other than hand-worked numbers.
    "composites[].blocks[].params": ("a number or an expression",
                                     (int, float, str)),
}


def _shape(value: Any) -> str:
    """What the document has here, in words a reader of JSON recognises."""
    return {dict: "an object", list: "a list", str: "a string",
            bool: "a true/false", type(None): "null"}.get(
                type(value), "a number" if isinstance(value, (int, float))
                else type(value).__name__)


def _walk(value: Any, path: str, unknown: list, absent: list,
          wrong: list) -> None:
    known = SCHEMA.get(path)
    if known is None or not isinstance(value, dict):
        return
    if not known:  # an open dict: the user names these
        wanted = VALUES.get(path)
        if wanted is not None:
            expected, kinds = wanted
            for key, item in value.items():
                # `True` is an `int` in Python and is not a number here.
                if isinstance(item, bool) or not isinstance(item, kinds):
                    wrong.append((f"{path}.{key}", expected, _shape(item)))
        return
    for key in REQUIRED.get(path, ()):
        if key not in value:
            absent.append((path or "the document", key, sorted(known)))
    for key in value:
        if key not in known:
            unknown.append((path or "the document", key, sorted(known)))
            continue
        child = value[key]
        here = f"{path}.{key}" if path else key
        # The vocabulary already says the shape: a path is a list exactly
        # when the vocabulary has an entry for its items, and an object
        # exactly when it has one for the path itself. Deriving it means
        # there is no second table to drift -- the register that keeps
        # SCHEMA in step with the loaders keeps this in step too.
        if f"{here}[]" in SCHEMA:
            if not isinstance(child, list):
                wrong.append((here, "a list", _shape(child)))
                continue
            for item in child:
                _walk(item, f"{here}[]", unknown, absent, wrong)
        elif here in SCHEMA:
            if not isinstance(child, dict):
                wrong.append((here, "an object", _shape(child)))
                continue
            _walk(child, here, unknown, absent, wrong)
