"""Composites: a subgraph used as a block, expanded before anything runs.

A block graph here is FLAT, and `examples/attitude.json` is what that costs:
71 blocks expressing about twenty distinct ones, because the three axes are
three hand-written copies of one PID and the four motors are four copies of
one mixing chain. Every real Simulink model has subsystems in it, so a tool
without them turns somebody's three-hundred-block model into three hundred
blocks rather than into sixty.

THE DESIGN DECISION is that a composite is a SOURCE construct, expanded into
the flat graph before scheduling, code generation, simulation or verification
sees anything. Everything downstream is unchanged and cannot be wrong about
composites, because nothing downstream knows they exist. The alternatives --
a composite as a runtime object, or a per-port feedthrough summary carried
through the scheduler -- both mean the Kahn ordering and the direct-feedthrough
rule have to be re-derived for a new kind of node, and the whole value of that
rule is that it is one rule.

The cost is that the generated `step` is as long as the flat graph. That is
the right cost: it is still straight-line code with no `dyn` and no
allocation, and the optimiser still sees the whole model at once.

A composite is NOT a block kind. A kind's arithmetic is one expression, which
is what lets it be evaluated as well as emitted (see `blocks.py`); a composite
is a subgraph. They are both instantiable by name, and that is all they share.

PARAMETERS are what make one worth having. Two axes of a rate controller
differ only in their gains, so an inner block's parameter may be an EXPRESSION
over the composite's own parameters -- `-kd / dt` for a derivative gain -- and
it is evaluated once, at expansion, in the same language as everything else.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from model_based import expr
from model_based.graph import (
    BlockGraph,
    BlockInstance,
    Connection,
    Endpoint,
    GraphError,
)

#: What joins an instance's name to an inner block's. `roll` + `err` reads as
#: `roll_err`, which is what somebody would have called it by hand -- and it
#: stays a Rust identifier, which a `/` would not.
JOIN = "_"


class CompositeError(GraphError):
    """Raised for a malformed composite or a bad instantiation of one."""


@dataclass(frozen=True, slots=True)
class Composite:
    """A named subgraph, instantiated like a block kind."""

    name: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    #: Names an instance supplies. An inner block's parameter may be any
    #: expression over these.
    params: tuple[str, ...] = ()
    blocks: tuple[BlockInstance, ...] = ()
    connections: tuple[Connection, ...] = ()
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise CompositeError(f"composite {self.name!r} is not an identifier")
        if not self.outputs:
            raise CompositeError(f"composite {self.name!r} has no outputs")
        names = [*self.inputs, *self.outputs, *self.params]
        for name in names:
            if not name.isidentifier():
                raise CompositeError(
                    f"composite {self.name!r}: {name!r} is not an identifier")
        clashing = sorted({n for n in names if names.count(n) > 1})
        if clashing:
            raise CompositeError(
                f"composite {self.name!r}: {', '.join(clashing)} names more "
                "than one of its ports and parameters")


def composite_from_dict(raw: dict[str, Any]) -> Composite:
    return Composite(
        name=raw.get("name", ""),
        doc=raw.get("doc", ""),
        inputs=tuple(raw.get("inputs", ())),
        outputs=tuple(raw.get("outputs", ())),
        params=tuple(raw.get("params", ())),
        blocks=tuple(
            # A parameter is a number or an expression over the composite's
            # own parameters; both are stored as written.
            BlockInstance(b["id"], b["kind"],
                          {k: v if isinstance(v, str) else float(v)
                           for k, v in b.get("params", {}).items()},
                          b.get("rate_hz"))
            for b in raw.get("blocks", ())
        ),
        connections=tuple(
            Connection(Endpoint(c["source"].get("block"), c["source"]["port"]),
                       Endpoint(c["target"].get("block"), c["target"]["port"]))
            for c in raw.get("connections", ())
        ),
    )


def composite_to_dict(composite: Composite) -> dict[str, Any]:
    out: dict[str, Any] = {"name": composite.name}
    if composite.doc:
        out["doc"] = composite.doc
    for key, names in (("inputs", composite.inputs), ("outputs", composite.outputs),
                       ("params", composite.params)):
        if names:
            out[key] = list(names)
    out["blocks"] = [
        {"id": b.id, "kind": b.kind,
         **({"params": b.params} if b.params else {}),
         **({"rate_hz": b.rate_hz} if b.rate_hz is not None else {})}
        for b in composite.blocks
    ]
    out["connections"] = [
        {"source": {"block": c.source.block, "port": c.source.port},
         "target": {"block": c.target.block, "port": c.target.port}}
        for c in composite.connections
    ]
    return out


def expand(graph: BlockGraph, composites: dict[str, Composite]) -> BlockGraph:
    """The graph with every composite instance replaced by its contents.

    Recursive, because a composite may use another. A composite that reaches
    itself is refused rather than unrolled: there is no finite expansion, and
    picking a depth would generate a model nobody wrote.
    """
    if not composites:
        return graph
    blocks: list[BlockInstance] = []
    connections: list[Connection] = []
    # Signals crossing an instance's boundary. Inner blocks address them by
    # the instance's port names; the outer graph addresses them by the
    # instance id, and this is where the two meet.
    rewrite_source: dict[tuple[str, str], Endpoint] = {}
    rewrite_target: dict[tuple[str, str], list[Endpoint]] = {}

    for block in graph.blocks:
        composite = composites.get(block.kind)
        if composite is None:
            blocks.append(block)
            continue
        _instantiate(block, composite, composites, blocks, connections,
                     rewrite_source, rewrite_target, ())

    for conn in graph.connections:
        source = conn.source
        if source.block is not None:
            replacement = rewrite_source.get((source.block, source.port))
            if replacement is None and source.block in {b.id for b in graph.blocks
                                                        if b.kind in composites}:
                raise CompositeError(
                    f"{source} names a port {composites[_kind_of(graph, source.block)].name} "
                    "does not have")
            if replacement is not None:
                source = replacement
        targets = [conn.target]
        if conn.target.block is not None:
            inner = rewrite_target.get((conn.target.block, conn.target.port))
            if inner is None and conn.target.block in {b.id for b in graph.blocks
                                                       if b.kind in composites}:
                raise CompositeError(
                    f"{conn.target} names a port "
                    f"{composites[_kind_of(graph, conn.target.block)].name} "
                    "does not have")
            if inner is not None:
                targets = inner
        for target in targets:
            connections.append(Connection(source, target))

    return BlockGraph(
        blocks=blocks, connections=connections,
        inputs=list(graph.inputs), outputs=list(graph.outputs),
        name=graph.name, stimulus=dict(graph.stimulus),
    )


def _kind_of(graph: BlockGraph, block_id: str) -> str:
    return next(b.kind for b in graph.blocks if b.id == block_id)


def _instantiate(block, composite, composites, blocks, connections,
                 rewrite_source, rewrite_target, stack) -> None:
    """One instance, flattened into `blocks` and `connections`."""
    if composite.name in stack:
        raise CompositeError(
            f"composite {composite.name!r} contains itself "
            f"({' -> '.join([*stack, composite.name])}); there is no finite "
            "expansion")
    missing = set(composite.params) - set(block.params)
    if missing:
        raise CompositeError(
            f"block {block.id!r} ({composite.name}) is missing parameter(s): "
            f"{', '.join(sorted(missing))}")
    env = {name: float(block.params[name]) for name in composite.params}

    inner_id = {b.id: f"{block.id}{JOIN}{b.id}" for b in composite.blocks}
    inner_of: dict[str, BlockInstance] = {}
    for inner in composite.blocks:
        inner_of[inner.id] = BlockInstance(
            id=inner_id[inner.id], kind=inner.kind,
            params={k: _value(v, env, composite, inner, k)
                    for k, v in inner.params.items()},
            # An instance's rate wins: it is the outer model that knows how
            # often this copy of the chain runs.
            rate_hz=block.rate_hz if block.rate_hz is not None else inner.rate_hz,
        )

    # Depth-first, so a composite inside a composite is flattened too.
    nested_source: dict[tuple[str, str], Endpoint] = {}
    nested_target: dict[tuple[str, str], list[Endpoint]] = {}
    for inner in composite.blocks:
        deeper = composites.get(inner.kind)
        if deeper is None:
            blocks.append(inner_of[inner.id])
            continue
        _instantiate(inner_of[inner.id], deeper, composites, blocks, connections,
                     nested_source, nested_target, (*stack, composite.name))

    # The instance's own boundary, seen from inside.
    boundary_source: dict[str, Endpoint] = {}
    boundary_target: dict[str, list[Endpoint]] = {}
    for conn in composite.connections:
        source = _inner_endpoint(conn.source, inner_id, nested_source, source=True)
        target = _inner_endpoint(conn.target, inner_id, nested_target, source=False)
        if conn.source.block is None:  # fed by one of the instance's inputs
            for one in target:
                boundary_target.setdefault(conn.source.port, []).append(one)
            continue
        if conn.target.block is None:  # drives one of the instance's outputs
            boundary_source[conn.target.port] = source
            continue
        for one in target:
            connections.append(Connection(source, one))

    for port in composite.outputs:
        if port in boundary_source:
            rewrite_source[(block.id, port)] = boundary_source[port]
    for port in composite.inputs:
        if port in boundary_target:
            rewrite_target[(block.id, port)] = boundary_target[port]


def _inner_endpoint(endpoint, inner_id, nested, *, source):
    """An endpoint inside a composite, in outer terms."""
    if endpoint.block is None:
        return endpoint if source else [endpoint]
    renamed = inner_id.get(endpoint.block)
    if renamed is None:
        raise CompositeError(f"{endpoint} names a block the composite does not have")
    if source:
        return nested.get((renamed, endpoint.port), Endpoint(renamed, endpoint.port))
    return nested.get((renamed, endpoint.port), [Endpoint(renamed, endpoint.port)])


def _value(raw, env, composite, inner, key) -> float:
    """One inner parameter, with the instance's parameters in scope."""
    if not isinstance(raw, str):
        return float(raw)
    try:
        return float(expr.evaluate_source(raw, env))
    except expr.ExprError as error:
        raise CompositeError(
            f"composite {composite.name!r}, block {inner.id!r}, parameter "
            f"{key!r}: {raw!r} is not an expression over "
            f"{', '.join(composite.params) or 'no parameters'}: {error}") from None
    except KeyError as error:
        raise CompositeError(
            f"composite {composite.name!r}, block {inner.id!r}, parameter "
            f"{key!r}: {raw!r} refers to {error}, which is not one of its "
            f"parameters ({', '.join(composite.params) or 'none'})") from None
