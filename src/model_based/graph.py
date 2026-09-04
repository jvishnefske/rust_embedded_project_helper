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
    #: Per input, an expression in the model's language with `t` in scope,
    #: used to drive a trace. It lives in the model rather than in whoever
    #: happened to run it: a control law and the stimulus it is judged
    #: against are the same artifact, and a saved one makes a trace something
    #: CI can reproduce instead of something somebody saw once.
    stimulus: dict[str, str] = field(default_factory=dict)

    def by_id(self) -> dict[str, BlockInstance]:
        seen: dict[str, BlockInstance] = {}
        for block in self.blocks:
            if block.id in seen:
                raise GraphError(f"duplicate block id {block.id!r}")
            if not block.id.isidentifier():
                raise GraphError(f"block id {block.id!r} is not an identifier")
            seen[block.id] = block
        return seen


def name_clashes(graph: BlockGraph) -> list[str]:
    """Names that would mean two things in a trace.

    A block and a model output sharing a name makes every mention of it
    ambiguous: a check, a machine input or a legend entry could be either the
    block's value or the model's, and they are only the same until somebody
    rewires the output.
    """
    ids = {b.id for b in graph.blocks}
    return sorted(ids & set(graph.outputs))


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


def step_order(
    graph: BlockGraph, kinds: dict[str, BlockKind]
) -> list[tuple[str, str]]:
    """The order the generated `step` does things, as (block, phase) pairs.

    A stateful block appears twice. Its `output()` is read before anything
    else runs, because what it returns is last tick's value and depends on
    nothing; its `update()` is written after every signal it consumes exists.
    Between the two sits the Kahn order over feedthrough edges.

    This exists so the generator and anything that describes the generator --
    a diagram, a listing, an explanation -- are the same function. A picture
    of the schedule that is drawn by a second implementation is a picture of
    that second implementation.
    """
    order = schedule(graph, kinds)
    return (
        [(b, "read") for b in order if kinds[b].stateful]
        + [(b, "compute") for b in order if not kinds[b].stateful]
        + [(b, "update") for b in order if kinds[b].stateful]
    )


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
    # `timers[].hz`, `baud` and `channels[].rate_hz` are all refused when they
    # are not rates; this one was not, and it divides -- so a zero here was a
    # ZeroDivisionError traceback out of `mbsys validate`.
    for block in graph.blocks:
        if block.rate_hz is not None and block.rate_hz <= 0:
            findings.append(Finding(
                "ERROR", "bad-rate", block.id,
                f"{block.rate_hz:g} Hz is not a rate, and the schedule is "
                f"worked out by dividing by it"))
    declared = {b.id: b.rate_hz for b in graph.blocks
                if b.rate_hz is None or b.rate_hz > 0}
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


class BlockRun:
    """A block graph, executed in Python.

    The point is not simulation for its own sake -- it is that a control law
    generated into firmware can now be PREDICTED, and therefore checked, the
    way a state machine already could. That was impossible while a block's
    arithmetic was a Rust string; it is possible because the catalogue now
    states its arithmetic as expressions in the model's own language, and the
    same expression is what gets rendered.

    The order below mirrors the generated `step()` exactly, and it has to:
    stateful outputs are read first because they are last step's values,
    combinational blocks run in Kahn order, updates happen last, and a block
    running at a divided rate holds its output in between. Any divergence here
    is a wrong prediction, which is worse than no prediction.
    """

    def __init__(self, graph: BlockGraph, kinds: dict[str, BlockKind]) -> None:
        from model_based import expr

        self.graph = graph
        self.kinds = kinds
        self.order = schedule(graph, kinds)
        self.factors, self.base_rate, _ = decimation(graph, kinds)
        self.blocks = graph.by_id()
        self.tick = 0

        opaque = [b for b in self.order if not kinds[b].symbolic]
        if opaque:
            raise GraphError(
                "cannot evaluate a graph whose blocks are written as raw Rust: "
                f"{', '.join(opaque)}. Give the kind a step_expr or output_expr "
                "so the same arithmetic can be both generated and predicted."
            )

        #: Every signal the last `step` produced, by a name a person can ask
        #: for: a model input is `in:<port>`, a block's output is its id. Kept
        #: so a trace can show what happens INSIDE the graph -- the outputs
        #: alone rarely say why a control law is doing what it is doing.
        self.last: dict[str, float] = {}
        self.state: dict[str, dict[str, float]] = {}
        for block_id in self.order:
            kind = kinds[block_id]
            fields = {}
            for field_name in kind.state_fields:
                name = field_name.split(":")[0].strip()
                # Seeded from a like-named parameter when there is one, exactly
                # as the generated constructor does.
                fields[name] = expr.single(float(
                    self.blocks[block_id].params.get("initial", 0.0)
                    if any(p.name == "initial" for p in kind.params) else 0.0
                ))
            self.state[block_id] = fields
        self.held: dict[str, float] = {b: 0.0 for b in self.order}
        #: Every block body, parsed once.
        #:
        #: `simulate` already makes this argument for the stimulus -- "a
        #: thousand steps of a five-input model is five thousand parses, and
        #: the stimulus does not change between them" -- and the block bodies
        #: are the larger instance of exactly that: one per block per phase per
        #: step. On a seventy-block model over four hundred steps it was
        #: thirty-three thousand parses and about two thirds of the run.
        self.programs: dict[str, expr.Node] = {}
        for block_id in self.order:
            for source in self.kinds[block_id].expressions():
                if source not in self.programs:
                    self.programs[source] = expr.parse(source)

    def _program(self, source: str) -> "expr.Node":
        """One block body, parsed. Kinds a document defines land here too."""
        program = self.programs.get(source)
        if program is None:
            program = self.programs[source] = expr.parse(source)
        return program

    def _env(self, block_id: str, inputs: dict[str, float]) -> dict[str, float]:
        return {
            **{p.name: float(v) for p, v in
               ((p, self.blocks[block_id].params[p.name])
                for p in self.kinds[block_id].params)},
            **self.state[block_id],
            **inputs,
        }

    def step(self, **model_inputs: float) -> dict[str, float]:
        """One tick of the base clock. Returns the model's output ports."""
        from model_based import expr

        signals: dict[str, float] = {
            str(Endpoint(None, name)): expr.single(float(value))
            for name, value in model_inputs.items()
        }
        driven = {str(c.target): c.source for c in self.graph.connections}

        def read(block_id: str, port: str) -> float:
            source = driven[str(Endpoint(block_id, port))]
            return signals[str(source)]

        for block_id in self.order:
            kind = self.kinds[block_id]
            if not kind.stateful:
                continue
            value = expr.evaluate(
                self._program(kind.output_expr), self._env(block_id, {}),
                precision="single")
            signals[str(Endpoint(block_id, kind.outputs[0].name))] = float(value)

        for block_id in self.order:
            kind = self.kinds[block_id]
            if kind.stateful:
                continue
            port = Endpoint(block_id, kind.outputs[0].name)
            if self.factors[block_id] > 1 and self.tick % self.factors[block_id] != 0:
                signals[str(port)] = self.held[block_id]
                continue
            inputs = {p.name: read(block_id, p.name) for p in kind.inputs}
            value = float(expr.evaluate(
                self._program(kind.step_expr), self._env(block_id, inputs),
                precision="single"))
            self.held[block_id] = value
            signals[str(port)] = value

        for block_id in self.order:
            kind = self.kinds[block_id]
            if not kind.stateful:
                continue
            if self.factors[block_id] > 1 and self.tick % self.factors[block_id] != 0:
                continue
            inputs = {p.name: read(block_id, p.name) for p in kind.inputs}
            environment = self._env(block_id, inputs)
            updated = {
                field: float(expr.evaluate(
                    self._program(source), environment, precision="single"))
                for field, source in kind.updates
            }
            self.state[block_id].update(updated)

        self.tick += 1
        self.last = {
            **{f"in:{name}": signals[str(Endpoint(None, name))]
               for name in self.graph.inputs
               if str(Endpoint(None, name)) in signals},
            **{block_id: signals[str(Endpoint(
                block_id, self.kinds[block_id].outputs[0].name))]
               for block_id in self.order},
            # The model's own outputs, under the names it declared. Without
            # these the only way to watch what a graph produces is to name the
            # block that currently happens to feed it -- so a requirement
            # would be written against an implementation detail, and rewiring
            # the output would leave the check quietly watching the old block
            # and reporting that the requirement still holds.
            **{name: signals[str(driven[str(Endpoint(None, name))])]
               for name in self.graph.outputs
               if str(Endpoint(None, name)) in driven},
        }
        return {name: signals[str(driven[str(Endpoint(None, name))])]
                for name in self.graph.outputs}
