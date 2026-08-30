"""The block graph, and Kahn's algorithm over it.

The scheduling subtlety worth stating: an edge is an ordering constraint ONLY
when it lands on a DIRECT-FEEDTHROUGH input. A stateful block's output is last
step's value, so a connection into it constrains nothing this step. That single
rule is what turns a feedback loop -- which is cyclic as a graph -- into a
schedulable sequence, and it is why `UnitDelay` is not merely a convenience.

A cycle that survives that rule is an ALGEBRAIC LOOP: a set of blocks whose
outputs depend on each other within one step. It has no evaluation order, and
the honest response is to name the cycle and refuse, not to pick an arbitrary
order and produce a plausible wrong answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from model_based.blocks import BlockError, BlockKind

if TYPE_CHECKING:  # pragma: no cover
    from model_based.findings import Finding


class GraphError(ValueError):
    """Raised for a malformed graph: bad reference, arity, or algebraic loop."""


@dataclass(frozen=True, slots=True)
class BlockInstance:
    id: str
    kind: str
    params: dict[str, float] = field(default_factory=dict)
    #: How often this block runs, when the model says. Optional because most
    #: blocks inherit it from whatever drives them; see `rates` below for what
    #: happens when two answers meet at one input.
    rate_hz: float | None = None


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One end of a connection: a block port, or a model-level port."""

    block: str | None  # None means the model boundary
    port: str

    def __str__(self) -> str:
        return f"{self.block}.{self.port}" if self.block else f"<model>.{self.port}"


@dataclass(frozen=True, slots=True)
class Connection:
    source: Endpoint
    target: Endpoint


@dataclass
class BlockGraph:
    """Blocks, the signals between them, and the model's own boundary ports."""

    blocks: list[BlockInstance] = field(default_factory=list)
    connections: list[Connection] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    name: str = "generated_model"

    def by_id(self) -> dict[str, BlockInstance]:
        seen: dict[str, BlockInstance] = {}
        for block in self.blocks:
            if block.id in seen:
                raise GraphError(f"duplicate block id {block.id!r}")
            if not block.id.isidentifier():
                raise GraphError(f"block id {block.id!r} is not an identifier")
            seen[block.id] = block
        return seen


def resolve(graph: BlockGraph, catalogue: dict[str, BlockKind]) -> dict[str, BlockKind]:
    """Checks every reference and arity up front, so codegen cannot fail late."""
    blocks = graph.by_id()
    kinds: dict[str, BlockKind] = {}
    for block in graph.blocks:
        kind = catalogue.get(block.kind)
        if kind is None:
            raise BlockError(
                f"block {block.id!r} has unknown kind {block.kind!r}; "
                f"known: {', '.join(sorted(catalogue))}"
            )
        missing = {p.name for p in kind.params} - set(block.params)
        if missing:
            raise GraphError(
                f"block {block.id!r} ({kind.name}) is missing parameter(s): "
                f"{', '.join(sorted(missing))}"
            )
        kinds[block.id] = kind

    driven: dict[str, Endpoint] = {}
    for conn in graph.connections:
        for end, is_target in ((conn.source, False), (conn.target, True)):
            if end.block is None:
                boundary = graph.outputs if is_target else graph.inputs
                if end.port not in boundary:
                    raise GraphError(
                        f"connection names model port {end.port!r}, which is not "
                        f"declared as a model {'output' if is_target else 'input'}"
                    )
                continue
            if end.block not in blocks:
                raise GraphError(f"connection names unknown block {end.block!r}")
            kind = kinds[end.block]
            ports = kind.inputs if is_target else kind.outputs
            if end.port not in {p.name for p in ports}:
                raise GraphError(
                    f"block {end.block!r} ({kind.name}) has no "
                    f"{'input' if is_target else 'output'} port {end.port!r}"
                )
        key = str(conn.target)
        if key in driven:
            raise GraphError(
                f"{conn.target} is driven twice ({driven[key]} and {conn.source}); "
                "an input takes exactly one signal"
            )
        driven[key] = conn.source

    # Every feedthrough input must be driven, or the generated Rust references a
    # signal that was never bound -- a compile error we can report better here.
    for block in graph.blocks:
        kind = kinds[block.id]
        for port in kind.inputs:
            if str(Endpoint(block.id, port.name)) not in driven:
                raise GraphError(
                    f"input {block.id}.{port.name} is not connected"
                )
    for out in graph.outputs:
        if str(Endpoint(None, out)) not in driven:
            raise GraphError(f"model output {out!r} is not connected")
    return kinds


def schedule(graph: BlockGraph, kinds: dict[str, BlockKind]) -> list[str]:
    """Kahn's algorithm, returning block ids in execution order.

    Only edges into DIRECT-FEEDTHROUGH inputs are constraints; see the module
    docstring. Ties are broken by declaration order so the same graph always
    produces byte-identical Rust -- a generator whose output reorders run to run
    cannot be diffed, and a diff is how anyone reviews generated code.
    """
    order = [b.id for b in graph.blocks]
    position = {bid: i for i, bid in enumerate(order)}
    successors: dict[str, list[str]] = {bid: [] for bid in order}
    indegree: dict[str, int] = {bid: 0 for bid in order}

    for conn in graph.connections:
        if conn.source.block is None or conn.target.block is None:
            continue  # a model boundary port constrains nothing
        if kinds[conn.target.block].stateful:
            continue  # no direct feedthrough: this edge is not an ordering constraint
        successors[conn.source.block].append(conn.target.block)
        indegree[conn.target.block] += 1

    ready = sorted((b for b in order if indegree[b] == 0), key=position.get)
    scheduled: list[str] = []
    while ready:
        current = ready.pop(0)
        scheduled.append(current)
        newly: list[str] = []
        for successor in successors[current]:
            indegree[successor] -= 1
            if indegree[successor] == 0:
                newly.append(successor)
        ready = sorted(ready + newly, key=position.get)

    if len(scheduled) != len(order):
        stuck = [b for b in order if b not in set(scheduled)]
        raise GraphError(
            "algebraic loop: no evaluation order exists for "
            f"{', '.join(stuck)}. Every block in the cycle has direct "
            "feedthrough; break it with a stateful block (e.g. UnitDelay)."
        )
    return scheduled


# --------------------------------------------------------------------------
# Rates
# --------------------------------------------------------------------------
#
# The generated `step()` runs every block EXACTLY ONCE per call, so a block
# diagram here is single-rate by construction. That is a real constraint and it
# was, until now, an unstated one: a model could give two blocks different
# rates and the generator would quietly run them at the same one.
#
# A multi-input block is where this stops being academic. Wire a 100 Hz sensor
# and a 10 Hz setpoint into a Sum and the arithmetic is meaningless -- one
# operand is nine steps stale -- but nothing about the graph is malformed, it
# compiles, and it produces numbers. That is the worst failure a modelling tool
# can have, so it is reported here rather than discovered on a bench.


def rates(
    graph: BlockGraph, kinds: dict[str, BlockKind]
) -> tuple[dict[str, float | None], list["Finding"]]:
    """Propagates declared rates through the graph and reports contradictions.

    A block's rate is the rate of whatever drives it. A block with no driver
    and no declared rate has no rate -- which is not an error, it is a model
    that has not said, and everything downstream of it stays unsaid too.

    Returns the rate of each block's output, and the findings.
    """
    from model_based.findings import Finding, sort_findings

    findings: list[Finding] = []
    declared = {b.id: b.rate_hz for b in graph.blocks}
    for block_id, rate in declared.items():
        if rate is not None and rate <= 0:
            findings.append(Finding(
                "ERROR", "bad-rate", block_id,
                f"a rate of {rate} Hz is not a rate",
            ))

    sources: dict[str, list[tuple[str, str]]] = {b.id: [] for b in graph.blocks}
    for conn in graph.connections:
        if conn.source.block is not None and conn.target.block is not None:
            sources[conn.target.block].append((conn.source.block, conn.target.port))

    resolved: dict[str, float | None] = {}
    for block_id in schedule(graph, kinds):
        if kinds[block_id].rate_transition:
            # The one block permitted two rates. It does not inherit: crossing
            # is its whole purpose, and a crossing that guessed its output rate
            # from its input would not be a crossing.
            own = declared.get(block_id)
            if own is None:
                findings.append(Finding(
                    "ERROR", "undeclared-transition", block_id,
                    f"{kinds[block_id].name} crosses time domains, so it has to "
                    "say which one it runs in; give it a rate_hz",
                ))
            resolved[block_id] = own
            continue
        upstream: dict[float, list[str]] = {}
        for source_id, port in sources[block_id]:
            rate = resolved.get(source_id)
            if rate is not None:
                upstream.setdefault(rate, []).append(f"{source_id} -> {port}")

        own = declared.get(block_id)
        if len(upstream) > 1:
            described = "; ".join(
                f"{rate:g} Hz via {', '.join(paths)}"
                for rate, paths in sorted(upstream.items())
            )
            findings.append(Finding(
                "ERROR", "rate-mismatch", block_id,
                f"inputs arrive at different rates ({described}). The generated "
                "step() runs every block once per call, so the slower operand "
                "would be stale and the arithmetic would mean nothing. Split "
                "the model, or resample before combining them.",
            ))
        inherited = next(iter(upstream), None) if len(upstream) == 1 else None

        if own is not None and inherited is not None and own != inherited:
            findings.append(Finding(
                "ERROR", "rate-conflict", block_id,
                f"declares {own:g} Hz but is driven at {inherited:g} Hz; one "
                "block cannot run at two rates in a single-rate schedule",
            ))
        resolved[block_id] = own if own is not None else inherited

    return resolved, sort_findings(findings)


def decimation(
    graph: BlockGraph, kinds: dict[str, BlockKind]
) -> tuple[dict[str, int], float | None, list["Finding"]]:
    """How many base steps pass between runs of each block.

    The generated schedule keeps one clock -- the fastest rate in the model --
    and a block declared slower than that runs on every Nth tick of it. So a
    model is multi-rate in its execution while staying a single ordered
    schedule, which is what keeps the generated code straight-line and the
    whole graph visible to the optimiser.

    Every rate must divide the base evenly. 100 Hz and 30 Hz cannot share a
    clock without one of them drifting, and a generator that rounded would be
    choosing which signal to corrupt.
    """
    from model_based.findings import Finding, sort_findings

    resolved, findings = rates(graph, kinds)
    stated = [r for r in resolved.values() if r is not None]
    if not stated:
        return {b.id: 1 for b in graph.blocks}, None, findings

    base = max(stated)
    factors: dict[str, int] = {}
    for block in graph.blocks:
        rate = resolved.get(block.id)
        if rate is None:
            factors[block.id] = 1
            continue
        ratio = base / rate
        if abs(ratio - round(ratio)) > 1e-9:
            findings.append(Finding(
                "ERROR", "rate-not-divisible", block.id,
                f"{rate:g} Hz does not divide the model's {base:g} Hz base rate "
                f"evenly ({ratio:.4f} steps). Two clocks that do not share a "
                "tick cannot share a schedule; nothing here will round one of "
                "them for you.",
            ))
            factors[block.id] = 1
        else:
            factors[block.id] = int(round(ratio))
    return factors, base, sort_findings(findings)
