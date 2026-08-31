"""The block catalogue: block kinds as DATA, not as Rust crates.

THIS IS THE ARCHITECTURAL DECISION, and it is worth stating because the
alternatives are reasonable and widely used.

A generator that emits a whole cargo project already knows the complete block
set at the moment it writes the file. So the decoupling problem that motivates
a link-time registry (`linkme`/`inventory` distributed slices) does not exist
INSIDE a generated project -- the generator IS the manifest generator. What is
left is where contributed blocks live, and making them DATA rather than Rust
crates buys three things a distributed slice cannot:

  - No linker magic. `#[distributed_slice]` relies on section placement, which
    is exactly what goes wrong under a custom embedded linker script -- the
    Embassy/`no_std` case this is aimed at.
  - No recompile of the service to add a block. A catalogue entry is a row.
  - Static dispatch in the OUTPUT. The schedule is straight-line code, so the
    optimiser sees the whole graph; there are no trait objects and no `dyn`.

The cost is that a block's body is a Rust string this module cannot type-check.
That is paid back by the only oracle that matters: the service compiles what it
generates, so a malformed block fails with a real rustc diagnostic rather than
at runtime.

DIRECT FEEDTHROUGH is the other load-bearing concept. A combinational block's
outputs depend on its inputs in the SAME step, so a connection into one is an
ordering constraint. A stateful block's output is last step's value, so a
connection into it is NOT an ordering constraint -- which is precisely what
breaks a feedback loop into something schedulable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from model_based import expr


class BlockError(ValueError):
    """Raised for a malformed block kind or an unknown reference to one."""


@dataclass(frozen=True, slots=True)
class Port:
    name: str
    ty: str = "f32"


@dataclass(frozen=True, slots=True)
class BlockKind:
    """One kind of block, and the Rust it generates.

    A COMBINATIONAL kind supplies ``step_body`` and has direct feedthrough: its
    outputs are a function of its inputs this step.

    A STATEFUL kind supplies ``output_body`` and ``update_body`` instead. Its
    output is available BEFORE its inputs are computed, so it carries no
    ordering constraint and is the only thing that can legally close a loop.
    """

    name: str
    inputs: tuple[Port, ...] = ()
    outputs: tuple[Port, ...] = ()
    params: tuple[Port, ...] = ()
    state_fields: tuple[str, ...] = ()
    #: The block's arithmetic, in the model's own expression language, over its
    #: inputs, parameters and state fields by name.
    #:
    #: This is the single source of truth: the same expression is RENDERED into
    #: Rust for the device and EVALUATED in Python to predict what the device
    #: will do. A body written as raw Rust can only be rendered, which is why
    #: nothing could say in advance what a block graph would compute -- and why
    #: a control law generated into firmware could not be checked against the
    #: model the way a state machine can.
    #:
    #: It also means a block can be contributed by somebody who does not write
    #: Rust, which for a catalogue meant to be extended by control engineers is
    #: the difference between "a project adds a row" and "a project adds a row
    #: of Rust".
    step_expr: str | None = None
    output_expr: str | None = None
    #: ``(state field, expression)`` pairs, applied after the outputs are read.
    updates: tuple[tuple[str, str], ...] = ()
    #: True for a block that is ALLOWED to have a different rate on each side.
    #: Every other block runs in one time domain, and wiring two rates into one
    #: is an error; this is the sanctioned way across, and it is a block rather
    #: than an implicit conversion so that the crossing appears in the diagram.
    rate_transition: bool = False
    step_body: str | None = None
    output_body: str | None = None
    update_body: str | None = None
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise BlockError(f"block kind {self.name!r} is not a Rust identifier")
        if not self.outputs:
            raise BlockError(f"block kind {self.name!r} has no outputs")
        for source in self.expressions():
            try:
                expr.parse(source)
            except expr.ExprError as error:
                raise BlockError(
                    f"block kind {self.name!r}: {source!r} is not an expression: "
                    f"{error}"
                ) from None
        if self.stateful:
            if self.step_body is not None or self.step_expr is not None:
                raise BlockError(
                    f"block kind {self.name!r} is stateful; it supplies an "
                    "output and updates, not a step"
                )
            if len(self.outputs) != 1:
                raise BlockError(
                    f"stateful block kind {self.name!r} must have exactly one output"
                )
        elif self.step_body is None and self.step_expr is None:
            raise BlockError(
                f"block kind {self.name!r} must say what it computes: step_expr "
                "(combinational) or output_expr + updates (stateful). The raw "
                "Rust forms step_body/output_body/update_body remain as an "
                "escape hatch for arithmetic the expression language cannot say."
            )

    @property
    def stateful(self) -> bool:
        """True when the kind has no direct feedthrough, so it can close a loop."""
        return (
            self.output_body is not None
            or self.update_body is not None
            or self.output_expr is not None
        )

    def expressions(self) -> tuple[str, ...]:
        return tuple(
            source for source in
            (self.step_expr, self.output_expr, *(e for _, e in self.updates))
            if source
        )

    @property
    def symbolic(self) -> bool:
        """True when the arithmetic is an expression rather than raw Rust.

        A symbolic kind can be evaluated as well as generated, which is what
        lets a block graph be predicted rather than only compiled.
        """
        return bool(self.expressions())

    @property
    def rust_type(self) -> str:
        return self.name


def _kind(**kw) -> BlockKind:
    return BlockKind(**kw)


#: The stock catalogue. Deliberately small -- it exists to prove the shape, not
#: to be a component library. A project adds rows.
BUILTIN: dict[str, BlockKind] = {
    k.name: k
    for k in (
        _kind(
            name="Gain",
            doc="y = k * u",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("k"),),
            step_expr="u * k",
        ),
        _kind(
            name="Sum",
            doc="y = a + b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_expr="a + b",
        ),
        _kind(
            name="Sub",
            doc="y = a - b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_expr="a - b",
        ),
        _kind(
            name="Product",
            doc="y = a * b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_expr="a * b",
        ),
        _kind(
            name="Saturate",
            doc="clamp(u, lo, hi)",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("lo"), Port("hi")),
            step_expr="u < lo ? lo : (u > hi ? hi : u)",
        ),
        _kind(
            name="Constant",
            doc="y = value",
            outputs=(Port("y"),),
            params=(Port("value"),),
            step_expr="value",
        ),
        _kind(
            name="UnitDelay",
            doc="y = previous u; the loop breaker",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("initial"),),
            state_fields=("prev: f32",),
            output_expr="prev",
            updates=(("prev", "u"),),
        ),
        _kind(
            name="ZeroOrderHold",
            doc="crosses time domains: holds its input until its own rate ticks",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("initial"),),
            state_fields=("held: f32",),
            rate_transition=True,
            output_expr="held",
            updates=(("held", "u"),),
        ),
        _kind(
            name="Integrator",
            doc="discrete integrator, y accumulates u * dt",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("dt"), Port("initial")),
            state_fields=("acc: f32",),
            output_expr="acc",
            updates=(("acc", "acc + u * dt"),),
        ),
    )
}


def kind_from_dict(raw: dict) -> BlockKind:
    """A block kind as a document stores it.

    Narrower than the dataclass on purpose: a document may not carry
    ``step_body`` and the other raw-Rust escape hatches. Those exist for the
    stock catalogue, which is reviewed as source; a kind that arrives in a
    document is arithmetic somebody typed, and the whole value of it being an
    expression is that it can be EVALUATED as well as emitted. Accepting Rust
    here would mean a document could define a block the simulator cannot
    predict and the checks therefore cannot judge -- a block that is only ever
    true after it has been flashed.
    """
    name = raw.get("name", "")
    updates = tuple((u["field"], u["expr"]) for u in raw.get("updates", ()))
    return BlockKind(
        name=name,
        doc=raw.get("doc", ""),
        inputs=tuple(Port(n) for n in raw.get("inputs", ())),
        outputs=tuple(Port(n) for n in raw.get("outputs", ())),
        params=tuple(Port(n) for n in raw.get("params", ())),
        state_fields=tuple(f"{field}: f32" for field, _ in updates),
        step_expr=raw.get("step") or None,
        output_expr=raw.get("output") or None,
        updates=updates,
        rate_transition=bool(raw.get("rate_transition", False)),
    )


def kind_to_dict(kind: BlockKind) -> dict:
    """The document form. Defaults are omitted so the file stays readable."""
    out: dict = {"name": kind.name}
    if kind.doc:
        out["doc"] = kind.doc
    for key, ports in (("inputs", kind.inputs), ("outputs", kind.outputs),
                       ("params", kind.params)):
        if ports:
            out[key] = [p.name for p in ports]
    if kind.step_expr:
        out["step"] = kind.step_expr
    if kind.output_expr:
        out["output"] = kind.output_expr
    if kind.updates:
        out["updates"] = [{"field": f, "expr": e} for f, e in kind.updates]
    if kind.rate_transition:
        out["rate_transition"] = True
    return out


def catalogue(extra: dict[str, BlockKind] | None = None) -> dict[str, BlockKind]:
    """The builtin catalogue, optionally extended. Extras win on a name clash."""
    merged = dict(BUILTIN)
    if extra:
        merged.update(extra)
    return merged
