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
        if self.stateful:
            if self.step_body is not None:
                raise BlockError(
                    f"block kind {self.name!r} is stateful; it supplies "
                    "output_body/update_body, not step_body"
                )
            if len(self.outputs) != 1:
                raise BlockError(
                    f"stateful block kind {self.name!r} must have exactly one output"
                )
        elif self.step_body is None:
            raise BlockError(
                f"block kind {self.name!r} must supply step_body (combinational) "
                "or output_body + update_body (stateful)"
            )

    @property
    def stateful(self) -> bool:
        """True when the kind has no direct feedthrough, so it can close a loop."""
        return self.output_body is not None or self.update_body is not None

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
            step_body="u * self.k",
        ),
        _kind(
            name="Sum",
            doc="y = a + b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_body="a + b",
        ),
        _kind(
            name="Sub",
            doc="y = a - b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_body="a - b",
        ),
        _kind(
            name="Product",
            doc="y = a * b",
            inputs=(Port("a"), Port("b")),
            outputs=(Port("y"),),
            step_body="a * b",
        ),
        _kind(
            name="Saturate",
            doc="clamp(u, lo, hi)",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("lo"), Port("hi")),
            step_body="if u < self.lo { self.lo } else if u > self.hi { self.hi } else { u }",
        ),
        _kind(
            name="Constant",
            doc="y = value",
            outputs=(Port("y"),),
            params=(Port("value"),),
            step_body="self.value",
        ),
        _kind(
            name="UnitDelay",
            doc="y = previous u; the loop breaker",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("initial"),),
            state_fields=("prev: f32",),
            output_body="self.prev",
            update_body="self.prev = u;",
        ),
        _kind(
            name="ZeroOrderHold",
            doc="crosses time domains: holds its input until its own rate ticks",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("initial"),),
            state_fields=("held: f32",),
            rate_transition=True,
            output_body="self.held",
            update_body="self.held = u;",
        ),
        _kind(
            name="Integrator",
            doc="discrete integrator, y accumulates u * dt",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            params=(Port("dt"), Port("initial")),
            state_fields=("acc: f32",),
            output_body="self.acc",
            update_body="self.acc += u * self.dt;",
        ),
    )
}


def catalogue(extra: dict[str, BlockKind] | None = None) -> dict[str, BlockKind]:
    """The builtin catalogue, optionally extended. Extras win on a name clash."""
    merged = dict(BUILTIN)
    if extra:
        merged.update(extra)
    return merged
