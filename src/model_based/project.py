"""One document, one cargo crate.

A system is not a channel diagram, or a state machine, or a page of equations
-- it is all three, and they refer to each other: a guard is an equation, an
event is what arrives on a channel. Holding them in one document is what makes
the cross-checks possible at all, and generating them into one crate is what
keeps the three from being regenerated at three different times.

The crate layout is flat and predictable, because a generated tree that
reorganises itself between runs cannot be reviewed:

    Cargo.toml          libm only when an equation actually needs it
    src/lib.rs          `#![no_std]`, and one `pub mod` per section
    src/equations.rs    the named equations
    src/channels.rs     message types, the Transport trait, per-channel modules
    src/<machine>.rs    one table-driven machine each
    src/blocks.rs       the block-diagram model, if the document carries one
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from model_based import expr
from model_based.blocks import (
    BUILTIN,
    BlockKind,
    catalogue as block_catalogue,
    kind_from_dict,
    kind_to_dict,
)
from model_based.simulate import Scenario, scenario_from_dict, scenario_to_dict
from model_based.checks import (
    Check,
    Requirement,
    check_from_dict,
    check_to_dict,
    validate_checks,
)
from model_based.channels import (
    ChannelSystem,
    Transport,
    system_from_dict,
    system_to_dict,
    validate_channels,
)
from model_based.codegen import generate_lib_rs as generate_blocks_rs
from model_based.composite import (
    Composite,
    CompositeError,
    composite_from_dict,
    composite_to_dict,
    expand,
)
from model_based.device import (
    DeviceBinding,
    device_from_dict,
    device_to_dict,
    validate_device,
)
from model_based.codegen_channels import generate_channels_rs
from model_based.codegen_expr import generate_equations_rs
from model_based.schema import missing_keys as find_missing_keys
from model_based.schema import unknown_keys as find_unknown_keys
from model_based.schema import wrong_shapes as find_wrong_shapes
from model_based.codegen_hal import PORTABLE_DEPENDENCIES as HAL_DEPENDENCIES
from model_based.codegen_hal import generate_hal_rs
from model_based.codegen_sm import generate_machine_rs
from model_based.equations import Equation, equation_from_dict, equation_to_dict, validate_equations
from model_based.findings import Finding, sort_findings
from model_based.blocks import BlockError
from model_based.graph import (
    BlockGraph,
    BlockInstance,
    Connection,
    Endpoint,
    GraphError,
    resolve,
)
from model_based.statemachine import (
    StateMachine,
    machine_from_dict,
    machine_to_dict,
    validate_machine,
)


@dataclass
class SystemDocument:
    """Everything the editor edits, in the shape it is stored in."""

    name: str = "system"
    equations: list[Equation] = field(default_factory=list)
    machines: list[StateMachine] = field(default_factory=list)
    channels: ChannelSystem | None = None
    blocks: BlockGraph | None = None
    #: How the model reaches a wire: which machine runs on the part, which
    #: message raises which event, and what comes back. Absent until someone
    #: intends to flash something.
    device: DeviceBinding | None = None
    #: What the system must do, and the checks that verify it against a run.
    #: Everything else here answers "does the code match the model"; these
    #: are the only part that answers "is the model right", which is a
    #: different question and the one a requirement is written to ask.
    requirements: list[Requirement] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    #: The conditions to run under. A stimulus lives here and nowhere else, so
    #: that the trace someone is looking at and the trace their requirements
    #: are judged against cannot be different runs.
    scenarios: list[Scenario] = field(default_factory=list)
    #: Block kinds this document defines, on top of the stock catalogue.
    #:
    #: The stock catalogue is nine linear blocks. It is not a component
    #: library and was never meant to be one, and a control engineer's first
    #: real signal chain starts with something it cannot say -- a thermistor
    #: curve, a deadband, a unit conversion. Since a kind is already DATA whose
    #: arithmetic is an expression, a document can carry its own, and the
    #: expression is rendered to Rust and evaluated in Python by the same code
    #: paths as a builtin. So a contributed block is simulated, checked and
    #: generated on the day it is written rather than trusted.
    kinds: list[BlockKind] = field(default_factory=list)
    #: Subgraphs used as blocks. See `composite.py`: they are expanded into
    #: `blocks` at load, so nothing downstream knows they exist.
    composites: list[Composite] = field(default_factory=list)
    #: The block graph AS WRITTEN, when it differs from `blocks` because a
    #: composite was expanded. Serialisation reads this; nothing else should.
    #:
    #: `blocks` is deliberately the FLAT graph rather than the authored one.
    #: Sweeping two dozen consumers to call an `expand` they could each forget
    #: is how the last extension point ended up half-wired, and a consumer that
    #: forgets this one would schedule, generate and verify a model that is not
    #: the one on disk.
    source_blocks: BlockGraph | None = None
    #: What went wrong expanding a composite, if anything. Kept rather than
    #: raised for the same reason a malformed kind is: the editor saves what
    #: somebody is halfway through writing.
    composite_error: str | None = None
    #: Keys no loader reads, as `(where, key, what was expected)`. Held so
    #: that validation can report them: every loader takes what it recognises
    #: and ignores the rest, so without this a typo is a silent deletion.
    unknown_keys: list[tuple[str, str, list[str]]] = field(default_factory=list)
    #: Required keys the document does not have. Without these a loader
    #: raises where it stands, so they are looked for before anything is
    #: built.
    missing_keys: list[tuple[str, str, list[str]]] = field(default_factory=list)
    #: Values of the right name and the wrong kind, as `(where, wanted,
    #: found)`. Checked before anything is built, because the loader's own
    #: complaint about one is an exception about our code.
    wrong_shapes: list[tuple[str, str, str]] = field(default_factory=list)
    #: Why the document could not be built at all, if it could not. Held
    #: rather than raised: something has to be returned for the findings to
    #: hang off, and the editor must never fail to load what it saved.
    unreadable: str | None = None
    #: Kinds that did not parse, kept verbatim so that saving a document does
    #: not silently delete what somebody was in the middle of typing. They are
    #: reported by `validate_document` and are absent from `catalogue`.
    malformed_kinds: list[dict[str, Any]] = field(default_factory=list)

    def composites_by_name(self) -> dict[str, Composite]:
        return {c.name: c for c in self.composites}

    def catalogue(self) -> dict[str, BlockKind]:
        """The stock catalogue extended with this document's own kinds."""
        return block_catalogue({k.name: k for k in self.kinds})

    def control_period(self) -> float | None:
        """Seconds between runs of the schedule, as the deployment states it.

        The graph says how often a block runs relative to a base clock; the
        device says how often that clock ticks. Only the second is a duration,
        so it is the one a trace should be measured in. Without it a scope
        assumes a default and the plot runs the control law at a speed the
        board will not -- silently, since both halves stay internally
        consistent and only the axis is wrong.
        """
        if self.device is None or self.blocks is None:
            return None
        compute = self.device.compute
        for timer in self.device.timers:
            if compute is None or timer.event == compute.on:
                return 1.0 / timer.hz if timer.hz else None
        return None

    @property
    def crate_name(self) -> str:
        return "".join(c if c.isalnum() else "_" for c in self.name).strip("_") or "system"


def document_from_dict(doc: dict[str, Any]) -> SystemDocument:
    """A document, however malformed, as something that can be reported on.

    The loaders below read required keys with `raw[...]`, so a document
    missing one used to raise where it stood -- and a person writing their
    first model saw `KeyError: 'id'`, with no path, no line and no idea what
    was expected. Worse, the raise happened before the key check ran, so a
    document whose real problem was a misspelled key got diagnosed as a
    missing one.

    So the keys are examined first, and a document that cannot be built is
    still returned: enough of one to carry the findings that say why. The
    editor saves what somebody is halfway through writing, and a loader that
    refuses is a loader that loses their work.
    """
    if not isinstance(doc, dict):
        return SystemDocument(unreadable=f"a document is an object, not a "
                                        f"{type(doc).__name__}")
    unknown = find_unknown_keys(doc)
    absent = find_missing_keys(doc)
    misshapen = find_wrong_shapes(doc)
    try:
        return _document_from_dict(doc, unknown, absent, misshapen)
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        # Reported, not raised. `absent` and `unknown` usually already say
        # what is wrong in the model's own vocabulary; this carries whatever
        # they did not catch, so nothing is ever a traceback.
        return SystemDocument(
            name=doc.get("name", "system") if isinstance(doc, dict) else "system",
            unknown_keys=unknown, missing_keys=absent, wrong_shapes=misshapen,
            unreadable=f"{type(error).__name__}: {error}")


def _document_from_dict(doc, unknown, absent, misshapen) -> SystemDocument:
    kinds, malformed = _kinds_from_dict(doc)
    composites, bad_composite = _composites_from_dict(doc)
    blocks = doc.get("blocks")
    graph = None
    if blocks:
        graph = BlockGraph(
            name=blocks.get("name", "blocks"),
            blocks=[
                # A parameter is a float, so it is stored as one. A browser
                # has a single number type and sends `0` for what Python held
                # as `0.0`; without this the document changes shape every time
                # it passes through the editor.
                BlockInstance(b["id"], b["kind"],
                              {k: float(v) for k, v in b.get("params", {}).items()},
                              b.get("rate_hz"))
                for b in blocks.get("blocks", [])
            ],
            connections=[
                Connection(
                    Endpoint(c["source"].get("block"), c["source"]["port"]),
                    Endpoint(c["target"].get("block"), c["target"]["port"]),
                )
                for c in blocks.get("connections", [])
            ],
            inputs=list(blocks.get("inputs", [])),
            outputs=list(blocks.get("outputs", [])),
            stimulus=dict(blocks.get("stimulus", {})),
        )
    return SystemDocument(
        name=doc.get("name", "system"),
        equations=[equation_from_dict(e) for e in doc.get("equations", [])],
        machines=_machines_from_dict(doc),
        channels=system_from_dict(doc["channels"]) if doc.get("channels") else None,
        device=device_from_dict(doc["device"]) if doc.get("device") else None,
        requirements=[Requirement(r["id"], r.get("text", ""))
                      for r in doc.get("requirements", [])],
        checks=[check_from_dict(c) for c in doc.get("checks", [])],
        scenarios=_scenarios_from_dict(doc, graph),
        kinds=kinds,
        malformed_kinds=malformed,
        composites=composites,
        unknown_keys=unknown,
        missing_keys=absent,
        wrong_shapes=misshapen,
        **_expanded(graph, composites, bad_composite),
    )


def _composites_from_dict(doc: dict[str, Any]) -> tuple[list[Composite], str | None]:
    out: list[Composite] = []
    for raw in doc.get("composites", []):
        try:
            out.append(composite_from_dict(raw))
        except (CompositeError, KeyError, TypeError, AttributeError) as error:
            return out, str(error)
    return out, None


def _expanded(graph, composites, already: str | None) -> dict[str, Any]:
    """The flat graph, and the authored one when they differ."""
    if graph is None or not composites:
        return {"blocks": graph, "composite_error": already}
    if already is not None:
        return {"blocks": graph, "source_blocks": graph,
                "composite_error": already}
    try:
        flat = expand(graph, {c.name: c for c in composites})
    except (CompositeError, GraphError) as error:
        # Unexpandable: everything downstream sees the graph as written, which
        # reports the composite as an unknown block kind. Loud, and true.
        return {"blocks": graph, "source_blocks": graph,
                "composite_error": str(error)}
    return {"blocks": flat, "source_blocks": graph}


def _kinds_from_dict(doc: dict[str, Any]) -> tuple[list[BlockKind], list[dict]]:
    """Block kinds, split into the ones that parsed and the ones that did not.

    Malformed is not an exception here because the editor saves what somebody
    is typing, and a half-written expression would otherwise make the whole
    document unloadable. It becomes a finding instead, which is where every
    other kind of wrongness in this document already goes.
    """
    good: list[BlockKind] = []
    bad: list[dict] = []
    for raw in doc.get("blockKinds", []):
        try:
            good.append(kind_from_dict(raw))
        except (BlockError, KeyError, TypeError, AttributeError):
            bad.append(raw)
    return good, bad


def _machines_from_dict(doc: dict[str, Any]) -> list[StateMachine]:
    """Machines, each holding the equations its guards may call.

    Derived here because equations belong to the document; a machine that
    owned them could not be shared between two, and one that knew nothing of
    them could not use the vocabulary the document declares.
    """
    equations = tuple(equation_from_dict(e) for e in doc.get("equations", []))
    machines = []
    for raw in doc.get("machines", []):
        machine = machine_from_dict(raw)
        machine.equations = equations
        machines.append(machine)
    return machines


def _verified_machine(document: "SystemDocument"):
    """The machine a scenario would run: the one the device binds, or the only
    one there is. A document with several and no device has no answer, and
    guessing would silently verify the wrong supervisor."""
    if document.device is not None:
        for machine in document.machines:
            if machine.name == document.device.machine:
                return machine
    return document.machines[0] if len(document.machines) == 1 else None


def _scenarios_from_dict(doc: dict[str, Any], graph: BlockGraph | None):
    """Scenarios, or the single stimulus a document written before them had.

    Documents that predate scenarios carried one stimulus on the graph. They
    keep working, as one scenario named for what it was: the only one.
    """
    raw = doc.get("scenarios")
    if raw:
        return [scenario_from_dict(s) for s in raw]
    if graph is not None and graph.stimulus:
        return [Scenario(id="default", stimulus=dict(graph.stimulus),
                         doc="carried over from a document written before "
                             "scenarios existed")]
    return []


def document_to_dict(document: SystemDocument) -> dict[str, Any]:
    out: dict[str, Any] = {"name": document.name}
    if document.equations:
        out["equations"] = [equation_to_dict(e) for e in document.equations]
    if document.machines:
        out["machines"] = [machine_to_dict(m) for m in document.machines]
    if document.requirements:
        out["requirements"] = [{"id": r.id, "text": r.text}
                               for r in document.requirements]
    if document.checks:
        out["checks"] = [check_to_dict(c) for c in document.checks]
    if document.scenarios:
        out["scenarios"] = [scenario_to_dict(s) for s in document.scenarios]
    if document.channels is not None:
        out["channels"] = system_to_dict(document.channels)
    if document.device is not None:
        out["device"] = device_to_dict(document.device)
    if document.kinds or document.malformed_kinds:
        out["blockKinds"] = ([kind_to_dict(k) for k in document.kinds]
                             + list(document.malformed_kinds))
    if document.composites:
        out["composites"] = [composite_to_dict(c) for c in document.composites]
    graph = document.source_blocks or document.blocks
    if graph is not None:
        out["blocks"] = {
            "name": graph.name,
            "inputs": list(graph.inputs),
            "outputs": list(graph.outputs),
            "blocks": [
                {"id": b.id, "kind": b.kind,
                 **({"params": b.params} if b.params else {}),
                 **({"rate_hz": b.rate_hz} if b.rate_hz is not None else {})}
                for b in graph.blocks
            ],
            "connections": [
                {
                    "source": {"block": c.source.block, "port": c.source.port},
                    "target": {"block": c.target.block, "port": c.target.port},
                }
                for c in graph.connections
            ],
            **({"stimulus": dict(graph.stimulus)} if graph.stimulus else {}),
        }
    return out


def _prefixed(domain: str, findings: list[Finding]) -> list[Finding]:
    return [
        Finding(f.severity, f.code, f"{domain}:{f.subject}", f.message) for f in findings
    ]


def _identified_channels(document: SystemDocument) -> frozenset[str]:
    """Channels whose message says which node published it.

    A telemetry field whose expression is the runtime's `node` carries the
    publisher's identity, which is what lets many sensors share one topic --
    the ordinary shape of a sensor network, and otherwise reported as
    publishers a subscriber cannot tell apart.
    """
    device = document.device
    if device is None or device.telemetry is None:
        return frozenset()
    for source in device.telemetry.fields.values():
        try:
            if "node" in expr.variables(expr.parse(source)):
                return frozenset({device.telemetry.channel})
        except expr.ExprError:
            continue
    return frozenset()


def validate_composites(document: SystemDocument) -> list[Finding]:
    """What is wrong with the subgraphs this document uses as blocks.

    An expansion that failed is reported here rather than raised at load,
    because the editor saves what somebody is halfway through writing. When it
    fails, `blocks` is the graph as WRITTEN, so every other check will also
    report the composite as an unknown block kind -- which is loud, and true.
    """
    findings: list[Finding] = []
    if document.composite_error:
        findings.append(Finding(
            "ERROR", "bad-composite", "composites", document.composite_error))

    seen: set[str] = set()
    for composite in document.composites:
        subject = f"composites:{composite.name}"
        if composite.name in seen:
            findings.append(Finding(
                "ERROR", "duplicate-composite", subject,
                "two composites share a name, so which one an instance means "
                "depends on the order they are stored in"))
        seen.add(composite.name)
        if composite.name in BUILTIN or composite.name in {k.name for k in document.kinds}:
            findings.append(Finding(
                "ERROR", "composite-shadows-kind", subject,
                f"{composite.name} is also a block kind, and a block naming it "
                "would mean whichever the expander reached first"))
        # A port nothing inside is wired to is a wire that goes nowhere: the
        # instance offers it, and connecting to it silently does nothing.
        wired_in = {c.source.port for c in composite.connections if c.source.block is None}
        wired_out = {c.target.port for c in composite.connections if c.target.block is None}
        for port in composite.inputs:
            if port not in wired_in:
                findings.append(Finding(
                    "WARNING", "composite-port-unused", f"{subject}/{port}",
                    "nothing inside reads this input, so a wire into it goes "
                    "nowhere"))
        for port in composite.outputs:
            if port not in wired_out:
                findings.append(Finding(
                    "ERROR", "composite-output-undriven", f"{subject}/{port}",
                    "nothing inside drives this output, so an instance would "
                    "produce a signal that does not exist"))
    return findings


def validate_kinds(document: SystemDocument) -> list[Finding]:
    """What is wrong with the block kinds this document defines."""
    findings: list[Finding] = []
    for raw in document.malformed_kinds:
        name = raw.get("name") if isinstance(raw, dict) else None
        try:
            kind_from_dict(raw)
            reason = "it is not a block kind"
        except Exception as error:  # noqa: BLE001 - the message is the finding
            reason = str(error)
        findings.append(Finding(
            "ERROR", "bad-block-kind", f"blockKinds:{name or '?'}", reason))

    seen: set[str] = set()
    for kind in document.kinds:
        subject = f"blockKinds:{kind.name}"
        if kind.name in seen:
            findings.append(Finding(
                "ERROR", "duplicate-block-kind", subject,
                "two kinds share a name, so which one a block means depends "
                "on the order they are stored in",
            ))
        seen.add(kind.name)
        if kind.name in BUILTIN:
            findings.append(Finding(
                "ERROR", "shadows-stock-block", subject,
                f"{kind.name} is a stock block kind and this definition "
                "replaces it, so a diagram that looks like every other one "
                "computes something else",
            ))
        # An input, a parameter and a state field reach the body through the
        # same names, so a collision makes the body mean whichever the
        # generator binds last. An OUTPUT does not: a body is an expression
        # over inputs, parameters and state, and the output is what it
        # evaluates to. Counting output names here rejected `y += a * (u - y)`
        # -- which is how everybody writes a one-pole filter.
        names = [p.name for p in (*kind.inputs, *kind.params)]
        names += [f for f, _ in kind.updates]
        for name in sorted({n for n in names if names.count(n) > 1}):
            findings.append(Finding(
                "ERROR", "block-kind-name-clash", subject,
                f"{name!r} names more than one of this kind's ports, "
                "parameters and state fields",
            ))
        if not kind.stateful and len(kind.outputs) != 1:
            findings.append(Finding(
                "ERROR", "block-kind-arity", subject,
                "a combinational kind computes one expression, so it has "
                "exactly one output",
            ))
    return findings


def validate_document(
    document: SystemDocument,
    transport_catalogue: dict[str, Transport] | None = None,
    blocks: dict[str, BlockKind] | None = None,
) -> list[Finding]:
    """Every finding from every half, in one deterministically sorted list.

    Never raises. Loading was made unable to raise when a document that could
    not be built started explaining itself instead of showing a `KeyError`;
    the same rule was never applied to VALIDATING, so a value of the wrong
    kind got past the loader's coercion and came out of `mbsys validate` as a
    traceback from `expr.py` or a `ZeroDivisionError` from the scheduler.
    Whatever findings were gathered before the fault are kept -- they are
    usually the ones that explain it.
    """
    findings: list[Finding] = []
    try:
        _collect_findings(document, transport_catalogue, blocks, findings)
    except Exception as error:  # noqa: BLE001 - the whole point
        # Silent when something already named the cause in the model's own
        # words: `AttributeError: 'dict' object has no attribute 'strip'`
        # beside "device.telemetry.fields.state is an expression and this
        # document has an object there" is not a second opinion.
        explained = any(f.code in ("wrong-shape", "missing-key")
                        for f in findings)
        if not explained:
            findings.append(Finding(
                "ERROR", "validator-stopped", "the document",
                f"a rule could not be run against this document, so the list "
                f"above is not the whole story ({type(error).__name__}: "
                f"{error}). That is a fault in the tool as much as in the "
                f"model, and worth reporting"))
    return sort_findings(findings)


def _collect_findings(
    document: SystemDocument,
    transport_catalogue: dict[str, Transport] | None,
    blocks: dict[str, BlockKind] | None,
    findings: list[Finding],
) -> None:
    findings += _prefixed("equations", validate_equations(document.equations))
    for where, key, expected in document.missing_keys:
        findings.append(Finding(
            "ERROR", "missing-key", f"{where}:{key}",
            f"{where} needs {key!r} and does not have one, so nothing can be "
            f"built from it. {where} takes {', '.join(expected)}"))
    for where, wanted, found in document.wrong_shapes:
        findings.append(Finding(
            "ERROR", "wrong-shape", where,
            f"{where} is {wanted} and this document has {found} there, so "
            f"nothing can be built from it"))
    if document.unreadable:
        # Kept even when a finding above already explains it: what this adds
        # is that loading STOPPED, so nothing further down the document has
        # been examined and a clean run of the other rules is not evidence of
        # anything. But the exception TEXT is dropped once something else has
        # named the cause in the model's own words -- `AttributeError: 'str'
        # object has no attribute 'get'` beside "machines is a list and this
        # document has a string there" is not a second opinion, it is the
        # first one in a language about our code, and it misleads: `.get`
        # reads as "so it should have been a mapping", which sent an
        # evaluator off to write `machines` keyed by name.
        explained = bool(document.wrong_shapes or document.missing_keys)
        findings.append(Finding(
            "ERROR", "unreadable-document", "the document",
            "loading stopped here, so nothing after it was checked and the "
            "other findings are not the whole story"
            + ("" if explained else f" ({document.unreadable})")))
    for where, key, expected in document.unknown_keys:
        # An ERROR, not a warning: the key is in the file and nothing reads
        # it, so whatever it was meant to say the model does not say. And
        # naming what was expected makes the diagnostic the schema
        # documentation this project does not otherwise have.
        findings.append(Finding(
            "ERROR", "unknown-key", f"{where}:{key}",
            f"nothing reads {key!r} here, so it has no effect on the model "
            f"and would be dropped by anything that rewrites the file. "
            f"{where} takes {', '.join(expected)}"))
    findings += validate_kinds(document)
    findings += validate_composites(document)
    if document.composite_error:
        # `blocks` is the graph as written, so every check below would report
        # the composite as an unknown block kind and bury the one finding that
        # explains why. One cause, one message.
        findings.append(Finding(
            "WARNING", "blocks-unchecked", "blocks",
            "the block graph was not checked, because a composite in it could "
            "not be expanded"))
        return sort_findings(findings)

    seen: set[str] = set()
    for machine in document.machines:
        if machine.name in seen:
            findings.append(Finding(
                "ERROR", "duplicate-machine", f"machines:{machine.name}",
                "two machines share a name, so they would generate one module",
            ))
        seen.add(machine.name)
        if not machine.name.isidentifier():
            findings.append(Finding(
                "ERROR", "bad-machine-name", f"machines:{machine.name}",
                "a machine name becomes a Rust module, so it must be an identifier",
            ))
        findings += _prefixed(f"machine/{machine.name}", validate_machine(machine))

    if document.channels is not None:
        findings += _prefixed(
            "channels", validate_channels(
                document.channels, transport_catalogue,
                identified=_identified_channels(document))
        )
    if document.blocks is not None and document.blocks.blocks:
        from model_based.graph import rates

        try:
            kinds = resolve(document.blocks, blocks or document.catalogue())
            findings += _prefixed("blocks", rates(document.blocks, kinds)[1])
        except (BlockError, GraphError) as exc:
            findings.append(Finding("ERROR", "bad-graph", "blocks", str(exc)))
    # An input has to come from somewhere. A machine reading a name no graph
    # produces would compile, read zero forever, and take whichever branch
    # zero happens to select.
    if document.blocks is not None:
        from model_based.graph import name_clashes

        for clash in name_clashes(document.blocks):
            findings.append(Finding(
                "ERROR", "output-shadows-block", f"blocks:{clash}",
                "a block and a model output share this name, so a check or a "
                "machine reading it could mean either -- and they are only the "
                "same value until somebody rewires the output",
            ))

    # A machine variable and a signal sharing a name would be two different
    # series under one key in a trace, so a check naming it could be about
    # either, and which one it got would depend on iteration order.
    if document.blocks is not None:
        signal_names = ({b.id for b in document.blocks.blocks}
                        | set(document.blocks.outputs))
        for machine in document.machines:
            for clash in sorted(set(machine.variable_names()) & signal_names):
                findings.append(Finding(
                    "ERROR", "variable-shadows-signal",
                    f"machine/{machine.name}:{clash}",
                    "a machine variable and a graph signal share this name, so "
                    "a check naming it could be about either",
                ))

    graph_outputs = set(document.blocks.outputs) if document.blocks else set()
    for machine in document.machines:
        for name in machine.inputs:
            if name not in graph_outputs:
                findings.append(Finding(
                    "ERROR", "unbound-machine-input", f"machine/{machine.name}:{name}",
                    f"the machine reads {name!r}, which no block graph in this "
                    f"document produces"
                    + (f"; there is {', '.join(sorted(graph_outputs))}"
                       if graph_outputs else " (the document has no block graph)"),
                ))
        # Only when a device exists. A document with a graph, a machine and
        # no device is the ordinary state of a model being simulated, and it
        # runs correctly: the values are handed over by the simulator, not by
        # a binding. Saying "they stay at zero" there was simply false, and it
        # sent an evaluator six commands deep into `device`, `compute`,
        # `timers` and `channels` -- none of which `check` uses -- to silence
        # a warning about firmware they had not asked for yet.
        if machine.inputs and document.device is not None \
                and document.device.compute is None:
            findings.append(Finding(
                "WARNING", "inputs-never-handed-over", f"machine/{machine.name}",
                "the machine reads graph outputs and this document binds a "
                "device, but nothing on the device runs the graph, so in the "
                "FIRMWARE those inputs stay at zero -- `check` is unaffected, "
                "which is what makes this easy to miss. Give the device a "
                "`compute` binding saying which event runs the graph.",
            ))

    # A machine nothing fires is a machine that does not run, and until now
    # the document said nothing. The failure surfaced instead at `check`, as
    # "no signal named 'state:alarm' in the trace" -- which reads like a typo
    # in the check rather than a supervisor that never stepped. An evaluator
    # who did not ablate their own model came away believing a device timer
    # drove it.
    #
    # But a scenario is not the only thing that can fire one. The worked
    # example's machine is driven by arriving messages on a device input and
    # exercised by `verify` against the firmware, and its scenarios test only
    # the graph -- so "no scenario fires it" is not by itself a defect. The
    # first draft of this rule warned about it, which would have been the
    # very mistake the `inputs-never-handed-over` repair above is about: a
    # sentence true of one half of the tool, said as though true everywhere.
    if document.machines:
        fired = {s.event for s in document.scenarios if s.event}
        on_device = set()
        if document.device is not None:
            on_device = ({i.event for i in document.device.inputs}
                         | {t.event for t in document.device.timers})
        watched = {c.signal for c in document.checks
                   if c.signal.startswith("state:")}
        for machine in document.machines:
            handled = {t.event for t in machine.transitions if t.event}
            if not handled or (handled & fired):
                continue
            mine = {f"state:{name}" for name in machine.state_names()} & watched
            if mine:
                # This one is certain: the check cannot pass, and it will
                # fail as though the signal were misspelled.
                findings.append(Finding(
                    "WARNING", "checked-machine-never-driven",
                    f"machine/{machine.name}",
                    f"{', '.join(sorted(mine))} "
                    f"{'is' if len(mine) == 1 else 'are'} watched by a check, "
                    f"but no scenario fires an event this machine handles, so "
                    f"it never steps in a run and that signal is never in the "
                    f"trace. The check fails for a reason that looks like a "
                    f"typo. It handles {', '.join(sorted(handled))}; give a "
                    f"scenario an `event` naming one of them.",
                ))
            elif not (handled & on_device):
                findings.append(Finding(
                    "WARNING", "machine-never-driven", f"machine/{machine.name}",
                    f"nothing in this document fires an event this machine "
                    f"handles -- no scenario, no device input, no timer -- so "
                    f"it can never step and every `state:` signal stays as it "
                    f"started. It handles {', '.join(sorted(handled))}.",
                ))

    # Two numbers that must agree and nothing compared them. A graph whose
    # blocks run at 100 Hz, invoked by a timer at 20, is a model that
    # contradicts itself: the schedule the generator divides down is not the
    # one the part will run.
    if document.device is not None and document.blocks is not None:
        from model_based.graph import decimation
        from model_based.graph import resolve as _resolve

        compute = document.device.compute
        for index, timer in enumerate(document.device.timers):
            if compute is not None and timer.event != compute.on:
                continue
            try:
                _, base, _ = decimation(
                    document.blocks, _resolve(document.blocks,
                                              blocks or document.catalogue()))
            except (BlockError, GraphError):
                break
            if base and timer.hz and abs(base - timer.hz) > 1e-6:
                findings.append(Finding(
                    "ERROR", "clock-disagrees",
                    f"device:timers[{index}]",
                    f"the timer runs the schedule at {timer.hz:g} Hz while the "
                    f"graph's blocks are divided from a {base:g} Hz base clock. "
                    f"One of the two is wrong, and nothing downstream can tell "
                    f"which: the trace would be measured in one and the part "
                    f"would run in the other",
                ))

    if document.requirements or document.checks:
        findings += _prefixed(
            "checks", validate_checks(document.requirements, document.checks,
                                      document.blocks, document.scenarios,
                                      _verified_machine(document)))
    if (document.blocks is not None and document.blocks.blocks
            and document.device is not None and document.device.compute is None):
        findings.append(Finding(
            "WARNING", "blocks-not-executed", "blocks",
            "the document has both a block graph and a device, and nothing on "
            "the device runs the graph: it is generated into the firmware and "
            "never called. Give the device a `compute` binding saying which "
            "event runs the graph and where its inputs come from.",
        ))
    if document.device is not None:
        findings += _prefixed(
            "device",
            validate_device(document.device, document.machines, document.channels,
                            document.blocks),
        )


def _machine_needs_libm(machine: StateMachine) -> bool:
    sources: list[str] = []
    for transition in machine.transitions:
        if transition.guard:
            sources.append(transition.guard)
        sources.extend(a.partition("=")[2] for a in transition.actions)
    for state in machine.states:
        sources.extend(a.partition("=")[2] for a in (*state.on_entry, *state.on_exit))
    for source in sources:
        try:
            if expr.needs_libm(expr.parse(source)):
                return True
        except expr.ExprError:
            continue
    return False


def needs_libm(document: SystemDocument) -> bool:
    """True when the crate must depend on `libm`.

    `core` has no transcendentals -- that is a `std` thing -- so a `no_std`
    crate that calls `sqrt` needs the dependency, and one that does not should
    not carry it. Comparisons, arithmetic and the `is_nan` family stay in
    `core`, which is why this is a question rather than a constant.
    """
    return (
        any(expr.needs_libm(e.ast) for e in document.equations)
        or any(_machine_needs_libm(m) for m in document.machines)
        or _blocks_need_libm(document)
    )


def _blocks_need_libm(document: SystemDocument) -> bool:
    """Whether any block kind the graph uses calls a transcendental.

    Not hypothetical: no stock kind calls one, so this went unasked until a
    document could define its own -- and a thermistor curve is `log`, which is
    the first thing anybody writes. The kinds are narrowed to the ones the
    graph actually instantiates, because a catalogue entry nobody placed emits
    no code and should not add a dependency. A graph that will not resolve
    falls back to every kind, since an unused dependency compiles and a
    missing one does not.
    """
    if document.blocks is None:
        return False
    kinds = document.catalogue()
    try:
        used = set(resolve(document.blocks, kinds).values())
    except (BlockError, GraphError):
        used = set(kinds.values())
    return any(
        expr.needs_libm(expr.parse(source))
        for kind in used
        for source in kind.expressions()
    )


def generate_cargo_toml(document: SystemDocument) -> str:
    """The manifest. A dependency appears only when the model needs it."""
    blocks = ""
    if needs_libm(document):
        blocks += (
            "# libm: `core` has no transcendental functions, so a no_std crate that\n"
            "# calls one needs it. It is absent when the model calls none.\n"
            'libm = "0.2"\n'
        )
    if document.device is not None:
        # The peripheral adapters in `hal.rs`. Present for the same reason
        # libm is: the model reaches a wire, and these are the traits every
        # HAL implements so that reaching it is not one vendor's problem.
        blocks += (
            "\n# The peripheral traits the embedded Rust ecosystem agreed on.\n"
            "# Present because this model binds to a device; a model that does\n"
            "# not is still a crate with no dependencies at all.\n"
            + "".join(f'{name} = "{version}"\n' for name, version in HAL_DEPENDENCIES)
        )
    return (
        "# @generated by model-based.\n"
        f"[package]\nname = \"{document.crate_name}\"\nversion = \"0.1.0\"\n"
        "edition = \"2021\"\n\n"
        f"[dependencies]\n{blocks}"
    )


def generate_sources(
    document: SystemDocument,
    transport_catalogue: dict[str, Transport] | None = None,
    blocks: dict[str, BlockKind] | None = None,
) -> dict[str, str]:
    """The whole crate, as path -> contents. Deterministic for one document."""
    errors = [
        f for f in validate_document(document, transport_catalogue, blocks)
        if f.severity == "ERROR"
    ]
    if errors:
        raise ValueError(
            "cannot generate from a document with errors:\n"
            + "\n".join(str(f) for f in errors)
        )

    sources: dict[str, str] = {"Cargo.toml": generate_cargo_toml(document)}
    modules: list[str] = []

    if document.equations:
        sources["src/equations.rs"] = generate_equations_rs(
            document.equations, f"{document.name} equations"
        )
        modules.append("equations")
    if document.channels is not None and document.channels.channels:
        sources["src/channels.rs"] = generate_channels_rs(
            document.channels, transport_catalogue
        )
        modules.append("channels")
    for machine in document.machines:
        sources[f"src/{machine.name}.rs"] = generate_machine_rs(machine)
        modules.append(machine.name)
    if document.blocks is not None and document.blocks.blocks:
        # Only the parameters the binding declares get a setter, so the
        # surface a running device will accept a write to is a list somebody
        # wrote down rather than everything that happens to be a field.
        tunable = tuple(
            sorted((document.device.tuning.targets().values())
                   if document.device is not None
                   and document.device.tuning is not None else ())
        )
        sources["src/blocks.rs"] = generate_blocks_rs(
            document.blocks, blocks or document.catalogue(), crate_attrs=False,
            tunable=tunable,
        )
        modules.append("blocks")

    # The application layer, when the document says how the model meets a
    # wire. It is the loop between the model and a HAL -- decode a frame,
    # raise the events it means, run the graph, dispatch, publish -- and it
    # mentions no chip at all: bytes arrive through a `Sink` the caller
    # implements. Generating it only inside the ESP32 firmware crate meant a
    # team on any other part got the model and had to write this themselves,
    # which is the one piece it would be reasonable to expect from a tool.
    if document.device is not None and document.channels is not None:
        # From `codegen_app`, not from `esp32`. What this path emits names no
        # chip, and until that file existed the portable half imported the
        # portable code out of the vendor module -- which was a claim about
        # where the boundary is, made in the wrong place.
        from model_based.codegen_app import generate_app_rs, generate_framing_rs
        from model_based.device import DeviceError

        largest = max(
            (document.channels.types_by_name()[c.type].wire_size
             for c in document.channels.channels),
            default=0,
        )
        try:
            app = generate_app_rs(document, document.device)
        except DeviceError:
            app = None          # a binding with errors: the model still stands
        if app is not None:
            sources["src/framing.rs"] = generate_framing_rs(largest + 1)
            sources["src/app.rs"] = app
            # Peripherals as the ecosystem's traits rather than one vendor's,
            # so the adapter is generated instead of expected.
            sources["src/hal.rs"] = generate_hal_rs(document.device)
            modules += ["framing", "app", "hal"]

    declarations = "".join(f"pub mod {name};\n" for name in modules)
    sources["src/lib.rs"] = (
        "// @generated by model-based. Do not edit; regenerate from the model.\n\n"
        f"//! `{document.name}`\n//!\n"
        "//! Generated from one model document: its equations, its pubsub\n"
        "//! channels, and its state machines. No allocation and no `dyn`.\n\n"
        "#![no_std]\n"
        "// A generated crate carries the model's whole surface, and a model is\n"
        "// routinely larger than the part any one binary calls.\n"
        "#![allow(dead_code)]\n\n"
        f"{declarations}"
    )
    sources["README.md"] = _crate_readme(document, modules)
    return sources


def _crate_readme(document: SystemDocument, modules: list[str]) -> str:
    """What a team who will never touch an ESP32 needs to know.

    Everything visible about this project is ESP32 -- the flasher, the image
    format, the browser page -- and a team on STM32 or nRF reads that and
    leaves. The reason they leave is wrong: this crate depends on nothing but
    `libm`, and the ESP-specific half is the convenience that flashes it, not
    the code that runs. That has to be said in the artifact they receive,
    because they may never read anything else.
    """
    surface = {
        "equations": "`equations::*` -- the named arithmetic, as plain functions.",
        "channels": ("`channels::*` -- one struct per message type, each with "
                     "`encode`/`decode` over a caller-owned buffer and a "
                     "`WIRE_SIZE` constant so the buffer can live on the stack."),
        "blocks": ("`blocks::Model` -- the block diagram. `new()` is `const`; "
                   "`step(...)` runs one period of the schedule."),
    }
    lines = [
        f"# {document.name}", "",
        "@generated by model-based. Do not edit; regenerate from the model.", "",
        "## What this is", "",
        "One model document, as a `#![no_std]` Rust crate: no allocation, no",
        "`dyn`, no registry, no linker sections. The schedule is straight-line",
        "code, so the optimiser sees the whole model.", "",
        "## What it needs", "",
        ("It depends on `libm`, and only because `core` has no transcendental"
         if needs_libm(document) else
         "The model calls no maths functions, so not even `libm` is pulled in."),
        ("functions." if needs_libm(document) else ""),
        "",
        *((f"This model binds to a device, so it {'also ' if needs_libm(document) else ''}depends on `embedded-io`",
           "and `embedded-hal` -- the peripheral traits the ecosystem agreed on,",
           "not any vendor's. `src/hal.rs` wraps anything implementing them, so",
           "the model talks over whatever serial port or I2C bus the board has",
           "without an adapter written by hand.", "")
          if document.device is not None else
          ("There is nothing to bind to a peripheral here, so there are no",
           "peripheral traits either.", "")),
        "There is nothing here about any particular chip. It builds for any",
        "`no_std` target; the test suite builds it for `thumbv6m-none-eabi`,",
        "an ARM Cortex-M0, which is about as unlike the ESP parts this project",
        "flashes as an embedded target gets.", "",
        "## Using it from your own firmware", "",
        "Add it as a path or git dependency and call it from whatever loop,",
        "interrupt or RTOS task you already have:", "",
        "```rust",
    ]
    for name in modules:
        if name in surface:
            lines.append(f"// {surface[name]}")
    for machine in document.machines:
        lines.append(
            f"// `{machine.name}::{camel_case(machine.name)}` -- the supervisor. "
            f"`dispatch(Event::...)` returns whether it moved.")
    if "app" in modules:
        lines.append(
            "// `app::App` -- the loop between the model and your HAL: "
            "`push(byte, sink)` decodes a frame, raises the events it means, "
            "runs the graph, dispatches and publishes.")
    lines += ["```", ""]
    if "app" in modules:
        lines += [
            "## What is left for you to write", "",
            "One thing: somewhere to put bytes.", "",
            "```rust",
            "impl app::Sink for MyUart {",
            "    fn write(&mut self, bytes: &[u8]) { /* your HAL */ }",
            "}",
            "",
            "// from your interrupt, your RTOS task, your `loop {}`:",
            "app.push(byte, &mut uart);",
            "```", "",
            "That is the whole HAL binding. The decoding, the event mapping,",
            "the schedule and the telemetry are generated, and are the same",
            "code the ESP32 firmware runs.", "",
        ]
    lines += [
        "The ESP32 firmware this project can also generate is one caller of",
        "this crate, not a layer under it. Flashing over Web Serial is a",
        "convenience for getting started, not a requirement for using any of",
        "the rest.", "",
        "## Regenerating", "",
        "```sh",
        f"mbsys generate {document.name}.json -o .",
        "```", "",
        "The model is the source. Anything edited here is lost on the next",
        "generate, which is the point: there is one place a change can be made.",
        "",
    ]
    return "\n".join(lines)


def camel_case(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def write_project(
    document: SystemDocument,
    out_dir: str | Path,
    transport_catalogue: dict[str, Transport] | None = None,
    blocks: dict[str, BlockKind] | None = None,
) -> Path:
    """Writes the crate and returns its root."""
    root = Path(out_dir)
    (root / "src").mkdir(parents=True, exist_ok=True)
    for path, contents in generate_sources(document, transport_catalogue, blocks).items():
        (root / path).write_text(contents, encoding="utf-8")
    return root
