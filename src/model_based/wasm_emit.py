"""The model as a WebAssembly module, with no compiler in the way.

`codegen_wasm` already answers "what does the browser run": the generated
crate, built for `wasm32-unknown-unknown`. That answer costs a Rust toolchain,
a `wasm32` std, and about a minute. It is the right answer for CI and the
wrong one for a page, because the page is where somebody edits a gain and
wants to see the trace move -- and a minute of cargo, on a server, is not a
thing a slider can wait for.

So this module emits the WebAssembly binary DIRECTLY from the document. Pure
Python, no dependencies, and -- the constraint that shapes everything below --
NO FILESYSTEM AND NO SUBPROCESS, because it has to load under Pyodide in the
browser tab itself. `tests/test_wasm_direct.py` asserts that constraint by
parsing this file's own imports, since a module that quietly grows an
`import subprocess` would fail in the one place it is meant to run and nowhere
else.

WHAT IS DELIBERATELY ABSENT. No `wasm-bindgen`, no allocator, no generated
JavaScript, for the reasons `codegen_wasm` gives -- and on top of those, no
post-MVP WebAssembly. No bulk memory, no sign-extension operators, no
multi-value returns, no reference types, no non-trapping float-to-int. Every
one of those would shorten the emitter; all of them together are the
difference between "runs in wasm3 on a Cortex-M7" and "runs in a 2024
browser". A model-based tool that can only target this year's runtime is
making the same mistake as a generator that can only target one chip.

THIS IS A SECOND IMPLEMENTATION OF THE MODEL'S SEMANTICS, and that is the
uncomfortable part, said out loud. `codegen.py`, `codegen_sm.py`,
`codegen_app.py` and `codegen_channels.py` emit Rust; this emits machine code
for the same behaviour. Two implementations drift. The only defence that works
is to make the drift LOUD, so the acceptance test is byte-identity with
`sim --clock=stream`: not "the values agree", not "the digests agree after
decoding", but the same bytes in the same order out of the same input. A
divergence anywhere -- an off-by-one in COBS, a saturating cast that wraps, a
row tried out of order -- changes the bytes.

WHERE BIT-IDENTITY HOLDS, EXACTLY.

  - `sqrt`, `fabs`, `floor`, `ceil`, `trunc`, `copysign`, `isnan`, `isinf` and
    `isfinite` compile to native wasm operators. IEEE-754 pins every one of
    them, so these are bit-identical to the Rust build and to the oracle.
  - `+ - * /` are IEEE-754 too, in `f32` on all three sides.
  - Every TRANSCENDENTAL becomes an import from module `env`, named as `libm`
    names it (`sinf`, `powf`, `atan2f`, ...). The board binds `libm::sinf`, the
    page binds `Math.fround(Math.sin(x))`, and `host_math()` binds
    `expr.single(math.sin(x))` for wasmtime.

So a model is in one of two classes, and `imported_functions()` says which:

  - ARITHMETIC-ONLY (its imports list is empty): byte-identical to the oracle
    AND to the Rust build.
  - IMPORTED: bit-identical to the ORACLE, because the host binding IS the
    oracle's arithmetic; and within about 2 ulps of the Rust build, because
    `libm`'s `sinf` and the host's `sin` are not required to agree in the last
    place. That is a real difference and it is not hidden: it is the price of
    not shipping a software `libm` in the emitter, and shipping one would
    merely move the disagreement from "against Rust" to "against the oracle".

TWO PLACES WHERE THE ORACLE AND THE GENERATED RUST ALREADY DISAGREE. This
emitter follows the RUST, because byte-identity with `sim` is what it is
judged by, and because the Rust is what runs on the part.

  1. A stateful block kind with two or more `updates` runs them SEQUENTIALLY in
     Rust -- `_update_body` emits `self.a = ...; self.b = ...;`, so the second
     expression sees the first's new value -- while `graph.BlockRun` evaluates
     every update against one PRE-UPDATE environment and applies them at once.
     For a kind with a single update the two are the same, which is why nothing
     has noticed.
  2. `device.MachineRun` has no hierarchy. It runs only the leaving state's own
     `on_exit` and the target's own `on_entry`, does not walk to the common
     ancestor, and does not resolve a composite target to its initial leaf --
     all three of which `codegen_sm` does. So any nested machine already
     disagrees with the code generated from it.

NEITHER IS REACHABLE FROM ANYTHING SHIPPED. Every block kind in
`blocks.BUILTIN` and in `examples/*.json` and `src/model_based/example-system.json`
has at most one update, and no machine in any of them declares a `parent`.
The claim is checked, not assumed: see the cases in `tests/test_wasm_direct.py`.

WHAT IT REFUSES, BY NAME. An array-typed message field on a channel this
device touches, because the wire codec here writes scalars; and a block kind
whose body is raw Rust rather than an expression, because there is nothing to
compile. Both raise `WasmEmitError` naming the offending field or block, which
is the difference between a tool that cannot do something and a tool that
silently did something else.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from fractions import Fraction
from typing import Callable, Iterable, Iterator

from model_based import expr
from model_based.blocks import BlockKind
from model_based.channels import SCALARS, ChannelSystem, MessageType
from model_based.codegen import tunable_setter
from model_based.codegen_app import message_for
from model_based.codegen_wasm import ABI, output_capacity
from model_based.device import DeviceBinding, field_range
from model_based.graph import BlockGraph, Endpoint, decimation, resolve, step_order
from model_based.project import SystemDocument
from model_based.render import rust_float
from model_based.statemachine import StateMachine, parse_action


class WasmEmitError(ValueError):
    """Raised for a model this emitter will not pretend to have compiled."""


# --------------------------------------------------------------------------
# The maths boundary
# --------------------------------------------------------------------------

#: Functions that ARE a wasm instruction, so no import is needed and the
#: result is bit-identical to what rustc emits for the same call. IEEE-754
#: pins each of these to a single answer, which is why they can be here and
#: `sin` cannot: there is no correctly-rounded `sinf` in the standard.
_NATIVE: dict[str, str] = {
    "sqrt": "f32.sqrt", "fabs": "f32.abs", "floor": "f32.floor",
    "ceil": "f32.ceil", "trunc": "f32.trunc", "copysign": "f32.copysign",
    "isnan": "x != x", "isinf": "abs(x) == inf", "isfinite": "abs(x) < inf",
}


def _libm_name(fn: expr.Func) -> str:
    """`libm::atan2f({}, {})` -> `atan2f`. The C name, as `libm` spells it."""
    return fn.rust.split("libm::", 1)[1].split("(", 1)[0]


#: Every name this emitter may import from module `env`, in a stable order.
#:
#: Derived from `expr.FUNCTIONS` rather than written out, so a function added
#: to the language is importable the same day and nobody invents a spelling.
#: The three hosts that bind these -- the firmware's `libm`, the page's
#: `Math`, and `host_math()` for wasmtime -- all key off exactly this list.
ENV_IMPORTS: tuple[str, ...] = tuple(sorted(
    _libm_name(fn) for fn in expr.FUNCTIONS.values()
    if fn.needs_libm and fn.name not in _NATIVE
))

#: libm name -> the catalogue entry it came from, for `host_math`.
_BY_LIBM: dict[str, expr.Func] = {
    _libm_name(fn): fn for fn in expr.FUNCTIONS.values()
    if fn.needs_libm and fn.name not in _NATIVE
}

#: The one import whose second argument is an integer rather than a float.
#: `libm::ldexpf(x, n)` takes `n: i32`, so the call site casts, and the import
#: signature differs from every other one.
_INT_SECOND_ARG = "ldexpf"


def host_math() -> dict[str, Callable[..., float]]:
    """Python bindings for the `env` imports, for driving a module in wasmtime.

    Each one is the ORACLE's arithmetic -- `expr.single(math.sin(x))` -- and
    not an approximation of it, which is what makes an imported model
    bit-identical to `expr.evaluate(..., precision="single")` rather than
    merely close to it. The cost is the other direction: `libm`'s `sinf` on
    the part may differ from the host's `sin` in the last place, so the same
    model compared against the RUST build needs a tolerance.
    """
    bindings: dict[str, Callable[..., float]] = {}
    for name, fn in _BY_LIBM.items():
        if name == _INT_SECOND_ARG:
            bindings[name] = (
                lambda x, n: expr.single(math.ldexp(x, int(n)))
            )
            continue
        impl = expr._EVAL_FUNCS[fn.name]
        bindings[name] = (
            lambda *args, _impl=impl: expr.single(_impl(*args))
        )
    return bindings


# --------------------------------------------------------------------------
# Literals
# --------------------------------------------------------------------------

#: The three values `render.rust_float` spells as names rather than as digits,
#: because Rust has no literal syntax for any of them. NaN is the quiet one
#: rustc emits for `f32::NAN`; a signalling pattern here would be a different
#: number on the wire for the same source.
_SPECIAL_LITERALS = {
    "f32::NAN": 0x7FC00000,
    "f32::INFINITY": 0x7F800000,
    "f32::NEG_INFINITY": 0xFF800000,
}


def f32_bits(text: str) -> int:
    """A decimal literal as the `f32` bit pattern rustc would give it.

    CORRECTLY-ROUNDED DECIMAL TO `f32`, in one step. The obvious
    implementation -- `struct.pack("<f", float(text))` -- rounds twice, to
    `f64` and then to `f32`, and double rounding is not the same function: a
    decimal that sits a hair above an `f32` tie rounds UP when converted once
    and DOWN when the intermediate `f64` lands exactly on the tie and
    round-half-to-even takes over. Rare, and it is a whole ulp when it
    happens, which in a comparison that claims byte-identity is the difference
    between a green run and a mystery.

    Exact rational arithmetic rather than a clever float trick, because the
    thing being asserted is exactness and `Fraction` makes it obvious.
    """
    source = text.strip()
    if source in _SPECIAL_LITERALS:
        return _SPECIAL_LITERALS[source]
    negative = source.startswith("-")
    if source[:1] in "+-":
        source = source[1:]
    try:
        value = Fraction(source)
    except (ValueError, ZeroDivisionError):
        raise WasmEmitError(f"{text!r} is not a decimal literal") from None
    sign = 0x80000000 if negative else 0
    if value == 0:
        return sign

    # The binary exponent: the unique e with 2**e <= value < 2**(e+1). The
    # bit lengths put it within one, and the two loops below run at most once.
    exponent = value.numerator.bit_length() - value.denominator.bit_length()
    while _pow2(exponent) > value:
        exponent -= 1
    while _pow2(exponent + 1) <= value:
        exponent += 1

    if exponent < -126:                      # subnormal, or zero after rounding
        mantissa = _round_to_int(value * _pow2(149))
        return sign | mantissa               # 2**23 here is the smallest normal
    mantissa = _round_to_int(value * _pow2(23 - exponent))
    if mantissa == 1 << 24:                  # rounding carried into the exponent
        mantissa = 1 << 23
        exponent += 1
    if exponent > 127:
        return sign | 0x7F800000
    return sign | ((exponent + 127) << 23) | (mantissa - (1 << 23))


def _pow2(exponent: int) -> Fraction:
    return Fraction(1 << exponent) if exponent >= 0 else Fraction(1, 1 << -exponent)


def _round_to_int(value: Fraction) -> int:
    """Round half to even, which is what every IEEE-754 conversion does."""
    whole, remainder = divmod(value.numerator, value.denominator)
    twice = 2 * remainder
    if twice > value.denominator or (twice == value.denominator and whole & 1):
        whole += 1
    return whole


def _bits_of(value: float) -> int:
    """A Python float as the `f32` rustc would write for it.

    Routed through `render.rust_float` on purpose: that is the decimal the
    generated crate contains, so this is the same conversion rustc performs on
    the same characters, rather than a second opinion about the same number.
    """
    return f32_bits(rust_float(value))


# --------------------------------------------------------------------------
# The binary format: LEB128, sections, and an instruction buffer
# --------------------------------------------------------------------------

#: The eight bytes every module begins with: `\0asm` and version 1.
MAGIC = b"\0asm\x01\x00\x00\x00"

#: Value types, as the binary format spells them.
I32, I64, F32, F64 = 0x7F, 0x7E, 0x7D, 0x7C

#: An empty block type. Not `0x00`: the encoding is a negative signed LEB.
VOID = 0x40


def _uleb(value: int) -> bytes:
    if value < 0:
        raise WasmEmitError(f"{value} is not an unsigned LEB128 value")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _sleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        done = (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40)
        out.append(byte if done else byte | 0x80)
        if done:
            return bytes(out)


def _wrap(value: int, bits: int) -> int:
    """An unsigned bit pattern as the signed integer of the same width."""
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >= (1 << (bits - 1)) else value


def _vec(items: Iterable[bytes]) -> bytes:
    body = list(items)
    return _uleb(len(body)) + b"".join(body)


def _name(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _uleb(len(raw)) + raw


def _section(kind: int, payload: bytes) -> bytes:
    return bytes([kind]) + _uleb(len(payload)) + payload


class Code:
    """One function body, built instruction by instruction.

    Labels are tracked as a stack of names rather than as numbers, because a
    WebAssembly branch names a RELATIVE depth and every `if` shifts it. Getting
    that wrong produces a module that validates and jumps to the wrong place,
    which is the single most expensive bug available in this file.
    """

    def __init__(self, params: list[int], results: list[int]) -> None:
        self.params = params
        self.results = results
        self.extra: list[int] = []
        self.body = bytearray()
        self.labels: list[str] = []

    # -- locals ---------------------------------------------------------

    def local(self, ty: int) -> int:
        self.extra.append(ty)
        return len(self.params) + len(self.extra) - 1

    # -- raw ------------------------------------------------------------

    def op(self, *codes: int) -> "Code":
        self.body.extend(codes)
        return self

    def raw(self, data: bytes) -> "Code":
        self.body.extend(data)
        return self

    # -- constants ------------------------------------------------------

    def i32_const(self, value: int) -> "Code":
        """`i32.const` takes a SIGNED LEB128, so `u32::MAX` is spelled `-1`.

        The saturating casts reach this with unsigned upper bounds -- 4294967295
        for a `u32` field -- and encoding those as they read produces a module
        that fails validation with "integer too large" and no hint that the
        number came from a field range.
        """
        return self.op(0x41).raw(_sleb(_wrap(value, 32)))

    def i64_const(self, value: int) -> "Code":
        return self.op(0x42).raw(_sleb(_wrap(value, 64)))

    def f32_bits_const(self, bits: int) -> "Code":
        return self.op(0x43).raw(struct.pack("<I", bits & 0xFFFFFFFF))

    def f32_const(self, value: float) -> "Code":
        return self.f32_bits_const(_bits_of(value))

    # -- locals and memory ----------------------------------------------

    def get(self, index: int) -> "Code":
        return self.op(0x20).raw(_uleb(index))

    def set(self, index: int) -> "Code":
        return self.op(0x21).raw(_uleb(index))

    def tee(self, index: int) -> "Code":
        return self.op(0x22).raw(_uleb(index))

    def memop(self, opcode: int, align: int, offset: int = 0) -> "Code":
        """Any load or store: both carry the same `(alignment, offset)` pair.

        One method for both because the immediates are identical, and naming
        it after the operand shape rather than the direction is what keeps a
        store from being spelled `load` at forty call sites.
        """
        return self.op(opcode).raw(_uleb(align)).raw(_uleb(offset))

    def load_f32(self, address: int) -> "Code":
        return self.i32_const(address).memop(0x2A, 2)

    def store_f32(self, address: int, value: Callable[[], None]) -> "Code":
        self.i32_const(address)
        value()
        return self.memop(0x38, 2)

    def load_i32(self, address: int) -> "Code":
        return self.i32_const(address).memop(0x28, 2)

    def store_i32(self, address: int, value: Callable[[], None]) -> "Code":
        self.i32_const(address)
        value()
        return self.memop(0x36, 2)

    # -- control --------------------------------------------------------

    def block(self, label: str, result: int = VOID) -> "Code":
        """A block type is one byte: `0x40` for none, else the value type.

        Not a LEB128 index -- `0x7F` and friends are already the signed-LEB
        spelling of a negative number, and encoding them again produces a
        module that fails validation with a message about a missing type.
        """
        self.op(0x02, result)
        self.labels.append(label)
        return self

    def loop(self, label: str, result: int = VOID) -> "Code":
        self.op(0x03, result)
        self.labels.append(label)
        return self

    def if_(self, result: int = VOID, label: str = "") -> "Code":
        self.op(0x04, result)
        self.labels.append(label)
        return self

    def else_(self) -> "Code":
        return self.op(0x05)

    def end(self) -> "Code":
        self.labels.pop()
        return self.op(0x0B)

    def depth(self, label: str) -> int:
        for back, name in enumerate(reversed(self.labels)):
            if name == label:
                return back
        raise WasmEmitError(f"no enclosing label {label!r}")

    def br(self, label: str) -> "Code":
        return self.op(0x0C).raw(_uleb(self.depth(label)))

    def br_if(self, label: str) -> "Code":
        return self.op(0x0D).raw(_uleb(self.depth(label)))

    def ret(self) -> "Code":
        return self.op(0x0F)

    def call(self, index: int) -> "Code":
        return self.op(0x10).raw(_uleb(index))

    # -- assembly -------------------------------------------------------

    def encode(self) -> bytes:
        groups: list[bytes] = []
        for ty in self.extra:
            if groups and groups[-1][-1] == ty:
                count = _decode_count(groups[-1])
                groups[-1] = _uleb(count + 1) + bytes([ty])
            else:
                groups.append(_uleb(1) + bytes([ty]))
        body = _vec(groups) + bytes(self.body) + bytes([0x0B])
        return _uleb(len(body)) + body


def _decode_count(group: bytes) -> int:
    value = shift = 0
    for byte in group[:-1]:
        value |= (byte & 0x7F) << shift
        shift += 7
    return value


# --------------------------------------------------------------------------
# Memory layout
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Layout:
    """Where everything lives in the module's one linear memory.

    Fixed and computed at emit time rather than allocated at run time, which
    is the same decision the generated crate makes when it says every block is
    a struct field: no allocator, nothing to initialise beyond one data
    segment, and every address in the emitted code is a constant the optimiser
    in the host runtime can see through.
    """

    #: Where the output buffer starts. NOT zero, so that `out_ptr()` can never
    #: be confused with a null pointer by a driver that checks -- and the
    #: kilobyte below it is left unused on purpose, as a landing pad for the
    #: off-by-one that would otherwise scribble on live state.
    output: int
    #: How much one call may emit before `overflowed()` goes true. From
    #: `codegen_wasm.output_capacity`, so the module and the Rust build size
    #: this the same way and a burst that fits one fits the other.
    capacity: int
    #: Bytes written by the call in progress. Reset by every exported entry
    #: point, exactly as the Rust `USED` is.
    used: int
    #: Sticky: set once any call produced more than `capacity`. Recorded rather
    #: than hidden, because a truncated capture reads as a model that stopped.
    overflowed: int
    #: The COBS decoder's accumulator, its length, and its own overflow flag --
    #: the three fields of the generated `framing::Decoder`, in that order.
    raw: int
    raw_len: int
    raw_overflow: int
    #: The decoder's completed frame. `App::push` copies this to its stack
    #: before calling `on_frame`; nothing here writes it during `on_frame`, so
    #: the copy is elided and `on_frame` reads this buffer directly.
    frame: int
    #: Scratch for one outbound message and its COBS encoding, matching the
    #: two stack arrays in the generated `publish`.
    payload: int
    encoded: int
    #: The last message to arrive on the channel the control law reads from,
    #: held as WIRE BYTES rather than as decoded fields. A zeroed struct and a
    #: zeroed byte range decode alike, so this needs no initialiser and
    #: reproduces `channels::X::zeroed()` for free.
    retained: int
    retained_size: int
    #: The published sequence counter, kept as an `i64` whatever width the
    #: telemetry field is, and wrapped to that width on every increment.
    seq: int
    #: Milliseconds since start, accumulated one timer period at a time in
    #: `f32` -- as the device does, not as a clock would.
    uptime_ms: int
    #: The graph's outputs, which are `App`'s public fields.
    outputs: dict[str, int]
    #: The machine's current state, as the ordinal of `state_names()`.
    state: int
    #: The machine's own variables, and the graph outputs handed to it. Held
    #: apart because the table may write the first and only ever reads the
    #: second.
    variables: dict[str, int]
    inputs: dict[str, int]
    #: One slot per `(block, parameter)`. Mutable, because that is what a
    #: tuning frame writes.
    params: dict[tuple[str, str], int]
    #: One slot per `(block, state field)`.
    block_state: dict[tuple[str, str], int]
    #: The held output of a combinational block that runs slower than the base
    #: clock. A stateful block already holds its own.
    held: dict[str, int]
    #: Ticks of the base clock, present only when some block is decimated.
    graph_tick: int
    #: The largest frame and its COBS worst case, as `framing.rs` computes them.
    max_frame: int
    max_encoded: int
    #: Where the initialised region starts, and how far memory has to reach.
    #: One data segment covers `state_start .. total`, so the module is valid
    #: before `start()` is called -- which is what `static APP: App = App::new()`
    #: buys the Rust build, and for the same reason.
    state_start: int
    total: int

    @property
    def pages(self) -> int:
        return max(1, (self.total + 0xFFFF) // 0x10000)


class _Cursor:
    """Hands out aligned offsets in declaration order. Deterministic output."""

    def __init__(self, at: int) -> None:
        self.at = at

    def take(self, size: int, align: int = 4) -> int:
        self.at = (self.at + align - 1) // align * align
        start = self.at
        self.at += size
        return start


def _layout(document: SystemDocument, binding: DeviceBinding | None) -> Layout:
    channels = document.channels
    largest = 0
    if channels is not None:
        largest = max(
            (channels.types_by_name()[c.type].wire_size for c in channels.channels),
            default=0,
        )
    max_frame = largest + 1 if channels is not None else 0
    max_encoded = max_frame + max_frame // 254 + 2

    output = 1024
    capacity = output_capacity(largest)
    cursor = _Cursor(output + capacity)
    used = cursor.take(4)
    overflowed = cursor.take(4)
    state_start = cursor.at

    raw = cursor.take(max_encoded, 1)
    raw_len = cursor.take(4)
    raw_overflow = cursor.take(4)
    frame = cursor.take(max_frame, 1)
    payload = cursor.take(max_frame, 1)
    encoded = cursor.take(max_encoded, 1)

    retained_size = 0
    if binding is not None and channels is not None:
        keep = _retained_channel(document, binding)
        if keep is not None:
            retained_size = message_for(channels, keep).wire_size
    retained = cursor.take(retained_size, 1) if retained_size else cursor.at

    seq = cursor.take(8, 8)
    uptime_ms = cursor.take(4)

    graph = document.blocks
    runs_graph = (binding is not None and binding.compute is not None
                  and graph is not None and graph.blocks)
    outputs: dict[str, int] = {}
    params: dict[tuple[str, str], int] = {}
    block_state: dict[tuple[str, str], int] = {}
    held: dict[str, int] = {}
    graph_tick = cursor.at
    if graph is not None and graph.blocks and (runs_graph or binding is None):
        kinds = resolve(graph, document.catalogue())
        factors, _base, _findings = decimation(graph, kinds)
        for name in graph.outputs:
            outputs[name] = cursor.take(4)
        for block in graph.blocks:
            kind = kinds[block.id]
            for port in kind.params:
                params[(block.id, port.name)] = cursor.take(4)
            for declared in kind.state_fields:
                block_state[(block.id, declared.split(":")[0].strip())] = cursor.take(4)
        for block in graph.blocks:
            if factors[block.id] > 1 and not kinds[block.id].stateful:
                held[block.id] = cursor.take(4)
        if any(factors[b.id] > 1 for b in graph.blocks):
            graph_tick = cursor.take(4)

    state = cursor.at
    variables: dict[str, int] = {}
    inputs: dict[str, int] = {}
    if binding is not None:
        machine = _machine_of(document, binding)
        state = cursor.take(4)
        for variable in machine.variables:
            variables[variable.name] = cursor.take(4)
        for name in machine.inputs:
            inputs[name] = cursor.take(4)

    return Layout(
        output=output, capacity=capacity, used=used, overflowed=overflowed,
        raw=raw, raw_len=raw_len, raw_overflow=raw_overflow, frame=frame,
        payload=payload, encoded=encoded, retained=retained,
        retained_size=retained_size, seq=seq, uptime_ms=uptime_ms,
        outputs=outputs, state=state, variables=variables, inputs=inputs,
        params=params, block_state=block_state, held=held,
        graph_tick=graph_tick, max_frame=max_frame, max_encoded=max_encoded,
        state_start=state_start, total=cursor.at,
    )


def _machine_of(document: SystemDocument, binding: DeviceBinding) -> StateMachine:
    for machine in document.machines:
        if machine.name == binding.machine:
            return machine
    raise WasmEmitError(
        f"the device binds machine {binding.machine!r}, which this document "
        f"does not define; it has "
        f"{', '.join(m.name for m in document.machines) or 'none'}")


def _retained_channel(document: SystemDocument, binding: DeviceBinding) -> str | None:
    """The channel whose last message a timer-driven graph reads from.

    The same choice `codegen_app` makes, and it has to be: the retained struct
    is what `on_<timer>` substitutes for the message that never arrived.
    """
    channels = document.channels
    if channels is None or binding.compute is None or not binding.timers:
        return None
    if not any(t.event == binding.compute.on for t in binding.timers):
        return None
    wanted = set(binding.compute.inputs.values())
    for item in binding.inputs:
        names = {f.name for f in message_for(channels, item.channel).fields}
        if names & wanted:
            return item.channel
    return None


# --------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------


def _check_message(message: MessageType, why: str) -> None:
    for entry in message.fields:
        if entry.count > 1:
            raise WasmEmitError(
                f"message type {message.name!r} field {entry.name!r} is an "
                f"array ({entry.ty}[{entry.count}]), and the direct WebAssembly "
                f"emitter writes scalars only. It is reached because {why}. "
                "Split it into scalar fields, or build through cargo, which "
                "generates the array codec."
            )


def _check_kinds(graph: BlockGraph, kinds: dict[str, BlockKind]) -> None:
    opaque = [b.id for b in graph.blocks if not kinds[b.id].symbolic]
    if opaque:
        named = ", ".join(f"{bid} ({kinds[bid].name})" for bid in opaque)
        raise WasmEmitError(
            f"block(s) {named} are implemented as raw Rust (step_body / "
            "output_body / update_body), and the direct WebAssembly emitter "
            "compiles expressions. Give the kind a step_expr or an "
            "output_expr + updates, or build through cargo."
        )


# --------------------------------------------------------------------------
# Which expressions the module contains
# --------------------------------------------------------------------------


def _expressions(
    document: SystemDocument, binding: DeviceBinding | None
) -> Iterator[expr.Node]:
    """Every expression this emitter will compile, once each.

    Shared between `imported_functions` and the emitter so the reported import
    list and the emitted import section cannot disagree -- a module whose
    imports a caller did not expect fails at instantiation with a message
    about a missing function and nothing about the model.
    """
    graph = document.blocks
    if graph is not None and graph.blocks:
        kinds = resolve(graph, document.catalogue())
        for block in graph.blocks:
            for source in kinds[block.id].expressions():
                yield expr.parse(source)
    if binding is None:
        return
    machine = _machine_of(document, binding)
    for state in machine.states:
        for action in (*state.on_entry, *state.on_exit):
            yield machine.read(parse_action(action).expression)
    for row in machine.transitions:
        if row.guard:
            yield machine.read(row.guard)
        for action in row.actions:
            yield machine.read(parse_action(action).expression)
    for item in binding.inputs:
        if item.when:
            yield expr.parse(item.when)
    if binding.telemetry is not None and document.channels is not None:
        message = message_for(document.channels, binding.telemetry.channel)
        for entry in message.fields:
            yield expr.parse(binding.telemetry.fields.get(entry.name, "0"))


def _needed_imports(
    document: SystemDocument, binding: DeviceBinding | None
) -> list[str]:
    """The imports for exactly this binding, with no default applied.

    Separate from the public function because `emit_graph_module` really does
    mean "no binding", and a `None` that quietly became `document.device` there
    would emit an import section for expressions the module does not contain.
    """
    needed: set[str] = set()
    for node in _expressions(document, binding):
        for name in expr.functions_used(node):
            fn = expr.FUNCTIONS[name]
            if fn.needs_libm and name not in _NATIVE:
                needed.add(_libm_name(fn))
    return [name for name in ENV_IMPORTS if name in needed]


def imported_functions(
    document: SystemDocument, binding: DeviceBinding | None = None
) -> list[str]:
    """The `env` functions this document's module will import, in ABI order.

    The answer is also a claim about precision, which is why a caller wants it
    before running anything: an empty list means the module is byte-identical
    to both the oracle and the Rust build, and a non-empty one means it is
    bit-identical to the oracle and within a couple of ulps of the build.
    """
    return _needed_imports(
        document, binding if binding is not None else document.device)


# --------------------------------------------------------------------------
# Compiling one expression
# --------------------------------------------------------------------------

#: The four arithmetic operators, as their wasm opcodes. IEEE-754 pins all of
#: them, which is why an arithmetic-only model can be byte-identical to both
#: the interpreter and the Rust build rather than merely close to them.
_BINARY_F32 = {"+": 0x92, "-": 0x93, "*": 0x94, "/": 0x95}

#: The comparisons. Each yields `i32` 0 or 1, which is also how a boolean is
#: represented everywhere below, so nothing has to convert between the two.
_COMPARE_F32 = {"==": 0x5B, "!=": 0x5C, "<": 0x5D, ">": 0x5E, "<=": 0x5F, ">=": 0x60}

#: `f32::INFINITY`, used to spell `isinf` and `isfinite` as comparisons rather
#: than as imports.
_INFINITY_BITS = 0x7F800000


class ExprCompiler:
    """One `expr` AST into WebAssembly, `f32` for numbers and `i32` for booleans.

    ``resolve`` emits the instructions that push a named value. Keeping it a
    callback rather than a table is what lets the same compiler serve a block
    body (whose names are locals, parameters and state fields), a guard (whose
    names are machine variables in memory) and a telemetry field (whose names
    include `seq` and `uptime_ms`) without any of them knowing about the
    others.
    """

    def __init__(
        self,
        code: Code,
        resolve_name: Callable[[str], None],
        imports: dict[str, int],
        sat_i32: Callable[[], None] | None = None,
    ) -> None:
        self.code = code
        self.resolve_name = resolve_name
        self.imports = imports
        self.sat_i32 = sat_i32
        self._scratch: int | None = None

    def scratch(self) -> int:
        """One reusable `f32` local, for the operators that need an operand twice.

        `isnan(x)` is `x != x`, and MVP WebAssembly has no `dup`. A local is
        the sanctioned spelling; reusing ONE is safe because nothing between
        the tee and the second read can touch it.
        """
        if self._scratch is None:
            self._scratch = self.code.local(F32)
        return self._scratch

    def compile(self, node: expr.Node) -> None:
        code = self.code
        if isinstance(node, expr.Num):
            code.f32_const(node.value)
            return
        if isinstance(node, expr.Const):
            code.f32_bits_const(_constant_bits(node.name))
            return
        if isinstance(node, expr.Var):
            self.resolve_name(node.name)
            return
        if isinstance(node, expr.Unary):
            self.compile(node.operand)
            code.op(0x8C if node.op == "-" else 0x45)   # f32.neg | i32.eqz
            return
        if isinstance(node, expr.Binary):
            self._binary(node)
            return
        if isinstance(node, expr.Call):
            self._call(node)
            return
        if isinstance(node, expr.Cond):
            self.compile(node.test)
            code.if_(F32 if expr.typecheck(node.then) == "float" else I32)
            self.compile(node.then)
            code.else_()
            self.compile(node.other)
            code.end()
            return
        raise WasmEmitError(f"cannot compile {node!r}")

    def _binary(self, node: expr.Binary) -> None:
        code = self.code
        if node.op in ("&&", "||"):
            # Short-circuit, as an `if`/`else` rather than `i32.and`. The
            # difference is not academic: `pos > 0 && 1 / pos < 5` divides by
            # zero on the eager form, and `expr.evaluate` short-circuits, so
            # an eager module would disagree with the oracle on exactly the
            # guards people write to avoid that.
            self.compile(node.left)
            code.if_(I32)
            if node.op == "&&":
                self.compile(node.right)
                code.else_()
                code.i32_const(0)
            else:
                code.i32_const(1)
                code.else_()
                self.compile(node.right)
            code.end()
            return
        self.compile(node.left)
        self.compile(node.right)
        if node.op in _BINARY_F32:
            code.op(_BINARY_F32[node.op])
        else:
            code.op(_COMPARE_F32[node.op])

    def _call(self, node: expr.Call) -> None:
        code = self.code
        name = node.name
        if name in _NATIVE:
            for argument in node.args:
                self.compile(argument)
            if name == "sqrt":
                code.op(0x91)
            elif name == "fabs":
                code.op(0x8B)
            elif name == "floor":
                code.op(0x8E)
            elif name == "ceil":
                code.op(0x8D)
            elif name == "trunc":
                code.op(0x8F)
            elif name == "copysign":
                code.op(0x98)
            elif name == "isnan":
                slot = self.scratch()
                code.tee(slot).get(slot).op(0x5C)            # x != x
            elif name == "isinf":
                code.op(0x8B).f32_bits_const(_INFINITY_BITS).op(0x5B)
            elif name == "isfinite":
                code.op(0x8B).f32_bits_const(_INFINITY_BITS).op(0x5D)
            return
        libm = _libm_name(expr.FUNCTIONS[name])
        if libm not in self.imports:
            raise WasmEmitError(f"{libm} is used but was not imported")
        self.compile(node.args[0])
        if len(node.args) > 1:
            self.compile(node.args[1])
            if libm == _INT_SECOND_ARG:
                if self.sat_i32 is None:
                    raise WasmEmitError("ldexp needs the i32 saturating cast")
                self.sat_i32()
        code.call(self.imports[libm])


def _constant_bits(name: str) -> int:
    """`pi` and friends, at the width the generated Rust uses for them."""
    if name == "nan":
        return 0x7FC00000
    if name == "inf":
        return _INFINITY_BITS
    return struct.unpack("<I", struct.pack("<f", expr.CONSTANTS[name].value))[0]


# --------------------------------------------------------------------------
# The emitter
# --------------------------------------------------------------------------

#: Per scalar, the instructions that read it and write it: the load opcode and
#: its natural alignment, the store opcode, and how the value is converted to
#: and from the `f32` the expression language works in.
_LOAD = {
    "bool": (0x2D, 0), "u8": (0x2D, 0), "i8": (0x2C, 0),
    "u16": (0x2F, 1), "i16": (0x2E, 1),
    "u32": (0x28, 2), "i32": (0x28, 2),
    "u64": (0x29, 3), "i64": (0x29, 3),
    "f32": (0x2A, 2), "f64": (0x2B, 3),
}
_STORE = {
    "bool": (0x3A, 0), "u8": (0x3A, 0), "i8": (0x3A, 0),
    "u16": (0x3B, 1), "i16": (0x3B, 1),
    "u32": (0x36, 2), "i32": (0x36, 2),
    "u64": (0x37, 3), "i64": (0x37, 3),
    "f32": (0x38, 2), "f64": (0x39, 3),
}


class _Emitter:
    """Builds one module. One instance per call; nothing here is reusable."""

    def __init__(self, document: SystemDocument, binding: DeviceBinding | None) -> None:
        self.document = document
        self.binding = binding
        self.channels: ChannelSystem | None = document.channels
        self.layout = _layout(document, binding)
        self.graph = document.blocks
        self.kinds: dict[str, BlockKind] = {}
        self.factors: dict[str, int] = {}
        if self.graph is not None and self.graph.blocks:
            self.kinds = resolve(self.graph, document.catalogue())
            _check_kinds(self.graph, self.kinds)
            self.factors, _base, _f = decimation(self.graph, self.kinds)
        self.machine = _machine_of(document, binding) if binding is not None else None

        self.types: list[bytes] = []
        self.type_index: dict[bytes, int] = {}
        self.imports: list[tuple[str, str, int]] = []
        self.functions: list[tuple[int, Code]] = []
        self.exports: list[tuple[str, int, int]] = []
        self.import_index: dict[str, int] = {}
        self._sat: dict[str, int] = {}

        for name in _needed_imports(document, binding):
            signature = ([F32, I32] if name == _INT_SECOND_ARG else
                         [F32] * _BY_LIBM[name].arity)
            self.import_index[name] = len(self.imports)
            self.imports.append(("env", name, self.type_of(signature, [F32])))

    # -- module scaffolding ---------------------------------------------

    def type_of(self, params: list[int], results: list[int]) -> int:
        key = bytes([0x60]) + _vec(bytes([t]) for t in params) + _vec(
            bytes([t]) for t in results)
        if key not in self.type_index:
            self.type_index[key] = len(self.types)
            self.types.append(key)
        return self.type_index[key]

    def add(self, code: Code, export: str = "") -> int:
        index = len(self.imports) + len(self.functions)
        self.functions.append((self.type_of(code.params, code.results), code))
        if export:
            self.exports.append((export, 0x00, index))
        return index

    def assemble(self, initial: bytes) -> bytes:
        layout = self.layout
        module = bytearray(MAGIC)
        module += _section(1, _vec(self.types))
        if self.imports:
            module += _section(2, _vec(
                _name(mod) + _name(name) + bytes([0x00]) + _uleb(ty)
                for mod, name, ty in self.imports))
        module += _section(3, _vec(_uleb(ty) for ty, _code in self.functions))
        module += _section(5, _vec([bytes([0x00]) + _uleb(layout.pages)]))
        module += _section(7, _vec(
            _name(name) + bytes([kind]) + _uleb(index)
            for name, kind, index in self.exports))
        module += _section(10, _vec(code.encode() for _ty, code in self.functions))
        if initial.strip(b"\0"):
            module += _section(11, _vec([
                _uleb(0)
                + bytes([0x41]) + _sleb(layout.state_start) + bytes([0x0B])
                + _uleb(len(initial)) + initial
            ]))
        return bytes(module)

    def initial_image(self) -> bytes:
        """The one data segment: every non-zero value the module starts with.

        A segment rather than a `start` function, so the module is correct the
        instant it is instantiated -- which is what `static APP: App =
        App::new()` gives the Rust build. A module that needed a call before
        its state was sane would put the burden on every driver, and one of
        them would forget.
        """
        layout = self.layout
        image = bytearray(layout.total - layout.state_start)

        def put(address: int, data: bytes) -> None:
            start = address - layout.state_start
            image[start:start + len(data)] = data

        blocks = self.graph.by_id() if self.graph is not None else {}
        for (block_id, name), address in layout.params.items():
            put(address, struct.pack("<I", _bits_of(blocks[block_id].params[name])))
        for (block_id, name), address in layout.block_state.items():
            kind = self.kinds[block_id]
            seed = (blocks[block_id].params["initial"]
                    if any(p.name == "initial" for p in kind.params) else 0.0)
            put(address, struct.pack("<I", _bits_of(seed)))
        if self.machine is not None:
            names = self.machine.state_names()
            put(layout.state, struct.pack("<i", names.index(
                self.machine.initial_state() or self.machine.initial)))
            for variable in self.machine.variables:
                put(layout.variables[variable.name],
                    struct.pack("<I", _bits_of(variable.initial)))
        return bytes(image)

    # -- small helpers over memory --------------------------------------

    def read_field(self, code: Code, base: Callable[[], None], offset: int,
                   ty: str) -> None:
        """One wire field, as the `f32` the expression language works in.

        The same conversions `codegen_app._field_as_float` writes in Rust, in
        the same order, including `bool as u8 as f32` -- which is why a `true`
        reads as exactly `1.0` and not as "some non-zero".
        """
        opcode, align = _LOAD[ty]
        base()
        code.memop(opcode, align, offset)
        if ty == "bool":
            code.i32_const(0).op(0x47)                  # i32.ne -> 0 or 1
            code.op(0xB3)                               # f32.convert_i32_u
        elif ty in ("u8", "u16", "u32"):
            code.op(0xB3)
        elif ty in ("i8", "i16", "i32"):
            code.op(0xB2)                               # f32.convert_i32_s
        elif ty == "u64":
            code.op(0xB5)
        elif ty == "i64":
            code.op(0xB4)
        elif ty == "f64":
            code.op(0xB6)                               # f32.demote_f64

    def write_field(self, code: Code, base: Callable[[], None], offset: int,
                    ty: str, value: Callable[[], None]) -> None:
        """One `f32` into a wire field, with Rust's saturating `as` semantics."""
        opcode, align = _STORE[ty]
        base()
        value()
        if ty == "bool":
            code.f32_const(0.0).op(0x5C)                # != 0.0
        elif ty == "f64":
            code.op(0xBB)                               # f64.promote_f32
        elif ty != "f32":
            code.call(self.saturating(ty))
        code.memop(opcode, align, offset)

    def saturating(self, ty: str) -> int:
        """Rust's `f32 as <integer>`: clamp to the range, and NaN becomes zero.

        MVP WebAssembly's `trunc` TRAPS outside the range and on NaN, and the
        non-trapping form is a post-MVP proposal. So the guard chain is written
        out. It is also the semantics `device._coerce` implements for the
        oracle -- verified against rustc in `tests/test_wire_conversion.py` --
        so this is the third place one rule is written and the reason all three
        are compared byte for byte.
        """
        if ty in self._sat:
            return self._sat[ty]
        wide = SCALARS[ty] == 8
        result = I64 if wide else I32
        low, high = field_range(ty)
        code = Code([F32], [result])
        x = 0

        def literal(value: int) -> None:
            if wide:
                code.i64_const(value)
            else:
                code.i32_const(value)

        code.block("out", result)
        code.get(x).get(x).op(0x5C)                     # x != x, i.e. NaN
        code.if_()
        literal(0)
        code.br("out")
        code.end()
        code.get(x).f32_bits_const(_bits_of(float(low))).op(0x5F)   # x <= low
        code.if_()
        literal(low)
        code.br("out")
        code.end()
        code.get(x).f32_bits_const(_bits_of(float(high))).op(0x60)  # x >= high
        code.if_()
        literal(high)
        code.br("out")
        code.end()
        code.get(x)
        if ty.startswith("u"):
            code.op(0xAF if wide else 0xA9)             # trunc_f32_u
        else:
            code.op(0xAE if wide else 0xA8)             # trunc_f32_s
        code.end()
        self._sat[ty] = self.add(code)
        return self._sat[ty]


# --------------------------------------------------------------------------
# The graph
# --------------------------------------------------------------------------


def _signal_key(end: Endpoint) -> str:
    """One signal's name, spelled the way `graph` spells a connection's ends.

    `Endpoint.__str__` is already the key `resolve` and `codegen` index
    connections by, so borrowing it is what keeps the local this emitter binds
    and the `let` the Rust binds the same signal rather than two signals that
    happen to line up.
    """
    return str(end)


class _GraphCompiler:
    """`Model::step`, as one wasm function over the layout's block slots."""

    def __init__(self, emitter: _Emitter) -> None:
        self.emitter = emitter
        self.graph = emitter.graph
        self.kinds = emitter.kinds
        self.factors = emitter.factors
        self.layout = emitter.layout

    def emit(self) -> int:
        assert self.graph is not None
        layout = self.layout
        graph = self.graph
        code = Code([F32] * len(graph.inputs), [])
        compiler_imports = self.emitter.import_index

        # A `let` per signal, exactly as the generated Rust has: one local for
        # each model input (already a parameter) and one for each block output.
        locals_by_signal: dict[str, int] = {
            _signal_key(Endpoint(None, name)): index
            for index, name in enumerate(graph.inputs)
        }
        for block in graph.blocks:
            for port in self.kinds[block.id].outputs:
                locals_by_signal[_signal_key(Endpoint(block.id, port.name))] = (
                    code.local(F32))

        bound = {str(c.target): _signal_key(c.source) for c in graph.connections}
        multi_rate = any(self.factors[b.id] > 1 for b in graph.blocks)

        def resolver(block_id: str, inputs: dict[str, int]):
            kind = self.kinds[block_id]
            names = {p.name for p in kind.params}
            fields = {f.split(":")[0].strip() for f in kind.state_fields}

            def resolve_name(name: str) -> None:
                if name in inputs:
                    code.get(inputs[name])
                elif name in names:
                    code.load_f32(layout.params[(block_id, name)])
                elif name in fields:
                    code.load_f32(layout.block_state[(block_id, name)])
                else:
                    raise WasmEmitError(
                        f"block kind {kind.name!r} refers to {name!r}, which is "
                        "not one of its inputs, parameters or state fields")
            return resolve_name

        def inputs_of(block_id: str) -> dict[str, int]:
            kind = self.kinds[block_id]
            return {
                port.name: locals_by_signal[bound[str(Endpoint(block_id, port.name))]]
                for port in kind.inputs
            }

        def divided(block_id: str) -> None:
            code.load_i32(layout.graph_tick)
            code.i32_const(self.factors[block_id]).op(0x70)      # i32.rem_u
            code.op(0x45)                                        # i32.eqz

        for block_id, phase in step_order(graph, self.kinds):
            kind = self.kinds[block_id]
            signal = locals_by_signal[
                _signal_key(Endpoint(block_id, kind.outputs[0].name))]
            if phase == "read":
                compiler = ExprCompiler(code, resolver(block_id, {}),
                                        compiler_imports,
                                        lambda: code.call(
                                            self.emitter.saturating("i32")))
                compiler.compile(expr.parse(kind.output_expr))
                code.set(signal)
            elif phase == "compute":
                inputs = inputs_of(block_id)
                compiler = ExprCompiler(code, resolver(block_id, inputs),
                                        compiler_imports,
                                        lambda: code.call(
                                            self.emitter.saturating("i32")))
                if self.factors[block_id] > 1:
                    divided(block_id)
                    code.if_()
                    code.i32_const(layout.held[block_id])
                    compiler.compile(expr.parse(kind.step_expr))
                    code.memop(0x38, 2)
                    code.end()
                    code.load_f32(layout.held[block_id])
                    code.set(signal)
                else:
                    compiler.compile(expr.parse(kind.step_expr))
                    code.set(signal)
            else:                                                # update
                inputs = inputs_of(block_id)
                if self.factors[block_id] > 1:
                    divided(block_id)
                    code.if_()
                self._updates(code, block_id, resolver(block_id, inputs))
                if self.factors[block_id] > 1:
                    code.end()

        if multi_rate:
            code.store_i32(layout.graph_tick, lambda: (
                code.load_i32(layout.graph_tick), code.i32_const(1), code.op(0x6A)))

        for name in graph.outputs:
            code.i32_const(layout.outputs[name])
            code.get(locals_by_signal[bound[str(Endpoint(None, name))]])
            code.memop(0x38, 2)
        return self.emitter.add(code)

    def _updates(self, code: Code, block_id: str, resolve_name) -> None:
        """A stateful block's updates, IN ORDER and each visible to the next.

        This is discrepancy 1 from the module docstring, resolved towards the
        Rust: `codegen._update_body` emits `self.a = ...; self.b = ...;`, so a
        second update reads the first's NEW value, while `graph.BlockRun`
        evaluates every update against one pre-update environment. No shipped
        kind has more than one update, so nothing observes the difference
        today -- and that is exactly the kind of agreement that stops being
        true the week somebody adds a second.
        """
        kind = self.kinds[block_id]
        for name, source in kind.updates:
            address = self.layout.block_state[(block_id, name)]
            code.i32_const(address)
            compiler = ExprCompiler(code, resolve_name, self.emitter.import_index,
                                    lambda: code.call(
                                        self.emitter.saturating("i32")))
            compiler.compile(expr.parse(source))
            code.memop(0x38, 2)


# --------------------------------------------------------------------------
# The machine
# --------------------------------------------------------------------------


class _MachineCompiler:
    """The generated table, unrolled: one `if` chain per (state, event)."""

    def __init__(self, emitter: _Emitter) -> None:
        self.emitter = emitter
        self.machine = emitter.machine
        self.layout = emitter.layout

    def resolver(self, code: Code):
        layout = self.layout

        def resolve_name(name: str) -> None:
            if name in layout.variables:
                code.load_f32(layout.variables[name])
            elif name in layout.inputs:
                code.load_f32(layout.inputs[name])
            else:
                raise WasmEmitError(
                    f"{name!r} is not a variable of {self.machine.name!r}")
        return resolve_name

    def compiler(self, code: Code) -> ExprCompiler:
        return ExprCompiler(code, self.resolver(code), self.emitter.import_index,
                            lambda: code.call(self.emitter.saturating("i32")))

    def actions(self, code: Code, actions: Iterable[str]) -> None:
        layout = self.layout
        for action in actions:
            assignment = parse_action(action)
            target = assignment.target
            if target in layout.variables:
                address = layout.variables[target]
            elif target in layout.inputs:
                address = layout.inputs[target]
            else:
                raise WasmEmitError(
                    f"{target!r} is not a variable of {self.machine.name!r}")
            code.i32_const(address)
            self.compiler(code).compile(
                self.machine.read(assignment.expression))
            code.memop(0x38, 2)

    def emit_start(self) -> int:
        """The initial state's entry actions, down the whole nesting path.

        `codegen_sm` emits `enter_from(initial, NO_PARENT)` for a nested
        machine and a single `on_entry` for a flat one. `machine.path` of a
        top-level state is one element long, so one walk serves both.
        """
        code = Code([], [])
        leaf = self.machine.initial_state() or self.machine.initial
        states = self.machine.by_name()
        for name in self.machine.path(leaf):
            self.actions(code, states[name].on_entry)
        return self.emitter.add(code)

    def emit_dispatch(self) -> int:
        machine = self.machine
        layout = self.layout
        states = machine.state_names()
        events = machine.event_names()
        leaves = set(machine.leaves())
        by_name = machine.by_name()
        code = Code([I32], [I32])
        event = 0

        code.block("done", I32)
        for index, state in enumerate(states):
            if state not in leaves:
                continue
            cells = [(e, machine.rows_for(state, e)) for e in events]
            cells = [(e, rows) for e, rows in cells if rows]
            if not cells:
                continue
            code.load_i32(layout.state).i32_const(index).op(0x46)   # i32.eq
            code.if_()
            for name, rows in cells:
                code.get(event).i32_const(events.index(name)).op(0x46)
                code.if_()
                for row in rows:
                    if row.guard:
                        self.compiler(code).compile(machine.read(row.guard))
                    else:
                        code.i32_const(1)
                    code.if_()
                    if row.internal:
                        self.actions(code, row.actions)
                    else:
                        target = machine.initial_leaf(row.target)
                        ancestor = machine.common_ancestor(state, target)
                        for leaving in _exit_path(machine, state, ancestor):
                            self.actions(code, by_name[leaving].on_exit)
                        self.actions(code, row.actions)
                        code.store_i32(
                            layout.state,
                            lambda t=target: code.i32_const(states.index(t)))
                        for entering in _entry_path(machine, target, ancestor):
                            self.actions(code, by_name[entering].on_entry)
                    code.i32_const(1)
                    code.br("done")
                    code.end()
                code.end()
            code.end()
        code.i32_const(0)
        code.end()
        return self.emitter.add(code)


def _exit_path(machine: StateMachine, leaving: str, ancestor: str | None) -> list[str]:
    """States left on the way out, innermost first, stopping BELOW `ancestor`.

    What `codegen_sm`'s `exit_to` walks. The enclosing state is not being left,
    so a move between two children of one composite must not run that
    composite's exit action -- otherwise every internal move tears down the
    context the nesting exists to hold.
    """
    out: list[str] = []
    for name in [leaving, *machine.ancestors(leaving)]:
        if name == ancestor:
            break
        out.append(name)
    return out


def _entry_path(machine: StateMachine, target: str, ancestor: str | None) -> list[str]:
    """States entered on the way in, OUTERMOST first: `enter_from`, reversed."""
    inwards = _exit_path(machine, target, ancestor)
    return list(reversed(inwards))


# --------------------------------------------------------------------------
# Framing, and the application over it
# --------------------------------------------------------------------------


class _AppCompiler:
    """`framing.rs` and `app.rs`, as the functions the ABI is built on."""

    def __init__(self, emitter: _Emitter) -> None:
        self.emitter = emitter
        self.layout = emitter.layout
        self.document = emitter.document
        self.binding = emitter.binding
        self.channels = emitter.channels
        self.machine = emitter.machine
        self.fn: dict[str, int] = {}

    # -- COBS -----------------------------------------------------------

    def emit_decode(self) -> int:
        """`framing::decode`, returning the length or -1 for `None`."""
        code = Code([I32, I32, I32, I32], [I32])
        src, src_len, dst, dst_cap = 0, 1, 2, 3
        read = code.local(I32)
        write = code.local(I32)
        run = code.local(I32)
        kind = code.local(I32)

        code.block("out")
        code.loop("again")
        code.get(read).get(src_len).op(0x4F).br_if("out")        # read >= len
        code.get(src).get(read).op(0x6A).memop(0x2D, 0).set(kind)
        code.get(kind).op(0x45).if_()
        code.i32_const(-1).ret()
        code.end()
        code.get(read).i32_const(1).op(0x6A).set(read)
        code.get(kind).i32_const(1).op(0x6B).set(run)
        code.get(read).get(run).op(0x6A).get(src_len).op(0x4B)   # read+run > len
        code.get(write).get(run).op(0x6A).get(dst_cap).op(0x4B)
        code.op(0x72).if_()                                      # i32.or
        code.i32_const(-1).ret()
        code.end()
        code.block("copied")
        code.loop("copy")
        code.get(run).op(0x45).br_if("copied")
        code.get(dst).get(write).op(0x6A)
        code.get(src).get(read).op(0x6A).memop(0x2D, 0)
        code.memop(0x3A, 0)
        code.get(read).i32_const(1).op(0x6A).set(read)
        code.get(write).i32_const(1).op(0x6A).set(write)
        code.get(run).i32_const(1).op(0x6B).set(run)
        code.br("copy")
        code.end()
        code.end()
        code.get(kind).i32_const(0xFF).op(0x47)
        code.get(read).get(src_len).op(0x49)
        code.op(0x71).if_()                                      # i32.and
        code.get(write).get(dst_cap).op(0x46).if_()
        code.i32_const(-1).ret()
        code.end()
        code.get(dst).get(write).op(0x6A).i32_const(0).memop(0x3A, 0)
        code.get(write).i32_const(1).op(0x6A).set(write)
        code.end()
        code.br("again")
        code.end()
        code.end()
        code.get(write)
        return self.emitter.add(code)

    def emit_encode(self) -> int:
        """`framing::encode`, returning the length written or -1."""
        code = Code([I32, I32, I32, I32], [I32])
        src, src_len, dst, dst_cap = 0, 1, 2, 3
        index = code.local(I32)
        write = code.local(I32)
        kind = code.local(I32)
        byte = code.local(I32)

        code.get(dst_cap)
        code.get(src_len).get(src_len).i32_const(254).op(0x6E).op(0x6A)
        code.i32_const(2).op(0x6A)
        code.op(0x49).if_()                                      # cap < needed
        code.i32_const(-1).ret()
        code.end()
        code.i32_const(0).set(index)                             # code_index
        code.i32_const(1).set(write)
        code.i32_const(1).set(kind)
        cursor = code.local(I32)
        code.i32_const(0).set(cursor)
        code.block("out")
        code.loop("again")
        code.get(cursor).get(src_len).op(0x4F).br_if("out")
        code.get(src).get(cursor).op(0x6A).memop(0x2D, 0).set(byte)
        code.get(byte).op(0x45).if_()
        code.get(dst).get(index).op(0x6A).get(kind).memop(0x3A, 0)
        code.get(write).set(index)
        code.get(write).i32_const(1).op(0x6A).set(write)
        code.i32_const(1).set(kind)
        code.else_()
        code.get(dst).get(write).op(0x6A).get(byte).memop(0x3A, 0)
        code.get(write).i32_const(1).op(0x6A).set(write)
        code.get(kind).i32_const(1).op(0x6A).set(kind)
        code.get(kind).i32_const(0xFF).op(0x46).if_()
        code.get(dst).get(index).op(0x6A).get(kind).memop(0x3A, 0)
        code.get(write).set(index)
        code.get(write).i32_const(1).op(0x6A).set(write)
        code.i32_const(1).set(kind)
        code.end()
        code.end()
        code.get(cursor).i32_const(1).op(0x6A).set(cursor)
        code.br("again")
        code.end()
        code.end()
        code.get(dst).get(index).op(0x6A).get(kind).memop(0x3A, 0)
        code.get(dst).get(write).op(0x6A).i32_const(0).memop(0x3A, 0)
        code.get(write).i32_const(1).op(0x6A)
        return self.emitter.add(code)

    def emit_decoder_push(self) -> int:
        """`Decoder::push`: one byte in, a frame length out, or -1 for none."""
        layout = self.layout
        code = Code([I32], [I32])
        byte = 0
        result = code.local(I32)

        code.get(byte).op(0x45).op(0x45).if_()                   # byte != 0
        code.load_i32(layout.raw_len).i32_const(layout.max_encoded).op(0x46)
        code.if_()
        code.store_i32(layout.raw_overflow, lambda: code.i32_const(1))
        code.else_()
        code.i32_const(layout.raw)
        code.load_i32(layout.raw_len).op(0x6A)
        code.get(byte).memop(0x3A, 0)
        code.store_i32(layout.raw_len, lambda: (
            code.load_i32(layout.raw_len), code.i32_const(1), code.op(0x6A)))
        code.end()
        code.i32_const(-1).ret()
        code.end()
        code.i32_const(-1).set(result)
        code.load_i32(layout.raw_overflow).op(0x45)
        code.load_i32(layout.raw_len).i32_const(0).op(0x4B)
        code.op(0x71).if_()
        code.i32_const(layout.raw)
        code.load_i32(layout.raw_len)
        code.i32_const(layout.frame)
        code.i32_const(layout.max_frame)
        code.call(self.fn["decode"]).set(result)
        code.end()
        code.store_i32(layout.raw_len, lambda: code.i32_const(0))
        code.store_i32(layout.raw_overflow, lambda: code.i32_const(0))
        code.get(result)
        return self.emitter.add(code)

    def emit_sink(self) -> int:
        """`Sink::write`: append to the output buffer, or record the truncation."""
        layout = self.layout
        code = Code([I32, I32], [])
        ptr, length = 0, 1
        used = code.local(I32)
        cursor = code.local(I32)

        code.load_i32(layout.used).set(used)
        code.get(used).get(length).op(0x6A).i32_const(layout.capacity).op(0x4B)
        code.if_()
        code.store_i32(layout.overflowed, lambda: code.i32_const(1))
        code.ret()
        code.end()
        code.i32_const(0).set(cursor)
        code.block("done")
        code.loop("again")
        code.get(cursor).get(length).op(0x4F).br_if("done")
        code.i32_const(layout.output).get(used).op(0x6A).get(cursor).op(0x6A)
        code.get(ptr).get(cursor).op(0x6A).memop(0x2D, 0)
        code.memop(0x3A, 0)
        code.get(cursor).i32_const(1).op(0x6A).set(cursor)
        code.br("again")
        code.end()
        code.end()
        code.store_i32(layout.used, lambda: (
            code.get(used), code.get(length), code.op(0x6A)))
        return self.emitter.add(code)

    # -- the application ------------------------------------------------

    def emit_react(self) -> int:
        """Hands the graph's outputs to the machine, then lets it react."""
        layout = self.layout
        code = Code([I32], [I32])
        for name, address in layout.inputs.items():
            code.i32_const(address)
            if name in layout.outputs:
                code.load_f32(layout.outputs[name])
            else:
                code.f32_const(0.0)
            code.memop(0x38, 2)
        code.get(0).call(self.fn["dispatch_machine"])
        return self.emitter.add(code)

    def emit_dispatch(self) -> int:
        """An event that ARRIVED: publish only if the machine actually moved."""
        code = Code([I32], [])
        code.get(0).call(self.fn["react"])
        code.if_()
        code.call(self.fn["publish"])
        code.end()
        return self.emitter.add(code)

    def emit_publish(self) -> int:
        layout = self.layout
        binding = self.binding
        code = Code([], [])
        if binding.telemetry is None or self.channels is None:
            return self.emitter.add(code)

        channel = self.channels.channels_by_name()[binding.telemetry.channel]
        message = self.channels.types_by_name()[channel.type]
        _check_message(message, f"{channel.name!r} carries this device's telemetry")
        index = [c.name for c in self.channels.channels].index(channel.name)
        ordinal = _node_ordinal(self.channels, binding)
        outputs = set(layout.outputs)
        seq_ty = _seq_type(self.document, binding)

        def resolve_name(name: str) -> None:
            if name == "state":
                code.load_i32(layout.state).op(0xB3)      # as u8 as f32
            elif name == "seq":
                code.i32_const(layout.seq).memop(0x29, 3)
                code.op(0xB5 if seq_ty.startswith("u") else 0xB4)
            elif name == "node":
                code.f32_const(float(ordinal))
            elif name == "uptime_ms":
                code.load_f32(layout.uptime_ms)
            elif name in outputs:
                code.load_f32(layout.outputs[name])
            elif name in layout.variables:
                code.load_f32(layout.variables[name])
            else:
                raise WasmEmitError(
                    f"telemetry refers to {name!r}, which is neither a variable "
                    f"of {self.machine.name!r} nor one of state, seq, node, "
                    "uptime_ms")

        code.i32_const(layout.payload).i32_const(index).memop(0x3A, 0)
        offset = 1
        for entry in message.fields:
            source = binding.telemetry.fields.get(entry.name, "0")
            node = expr.parse(source)
            self.emitter.write_field(
                code, lambda: code.i32_const(layout.payload), offset, entry.ty,
                lambda n=node: ExprCompiler(
                    code, resolve_name, self.emitter.import_index,
                    lambda: code.call(self.emitter.saturating("i32"))).compile(n))
            offset += entry.wire_size

        # The counter is read by the fields above and incremented here, which
        # is the order the generated `publish` has: the struct literal is
        # evaluated before `self.seq = self.seq.wrapping_add(1)`. The other
        # order is off by one for the life of the device.
        self._increment_seq(code, seq_ty)

        written = 1 + message.wire_size
        code.i32_const(layout.payload).i32_const(written)
        code.i32_const(layout.encoded).i32_const(layout.max_encoded)
        code.call(self.fn["encode"])
        count = code.local(I32)
        code.set(count)
        code.get(count).i32_const(0).op(0x4E).if_()               # >= 0
        code.i32_const(layout.encoded).get(count).call(self.fn["sink"])
        code.end()
        return self.emitter.add(code)

    def _increment_seq(self, code: Code, ty: str) -> None:
        """`self.seq = self.seq.wrapping_add(1)`, at the field's own width."""
        layout = self.layout
        bits = SCALARS[ty] * 8
        code.i32_const(layout.seq)
        code.i32_const(layout.seq).memop(0x29, 3).i64_const(1).op(0x7C)
        if bits < 64:
            code.i64_const((1 << bits) - 1).op(0x83)              # i64.and
            if ty.startswith("i"):
                # Signed wrap: subtract 2**bits when the sign bit is set, so
                # the stored value is the one Rust's `wrapping_add` leaves.
                masked = code.local(I64)
                code.tee(masked)
                code.get(masked).i64_const(1 << (bits - 1)).op(0x83)
                code.i64_const(1).op(0x86)                        # i64.shl
                code.op(0x7D)                                     # i64.sub
        code.memop(0x37, 3)

    def emit_graph_from(
        self, code: Code, base: Callable[[], None], message: MessageType
    ) -> None:
        """Runs the graph with its inputs read out of one message buffer.

        `base` rather than an address, because the two call sites differ in
        exactly this: the message arm reads the frame that just arrived, and
        the timer arm reads the retained copy. That is the whole of what
        `codegen_app` expresses by rewriting `message.` to `self.last.`.
        """
        binding = self.binding
        graph = self.document.blocks
        types = {f.name: f for f in message.fields}
        offsets = _offsets(message)
        for port in graph.inputs:
            source = binding.compute.inputs[port]
            if source not in types:
                raise WasmEmitError(
                    f"compute input {port!r} reads {source!r}, which "
                    f"{message.name!r} does not carry")
            self.emitter.read_field(code, base, offsets[source], types[source].ty)
        code.call(self.fn["graph"])

    def emit_on_frame(self) -> int:
        """One match arm per channel the binding names, in `codegen_app`'s order.

        An `if`/`else` chain rather than a `br_table`: the channel indices are
        not dense in general, the arm count is the number of channels a device
        binds rather than the number a model declares, and a chain is what the
        generated `match` compiles to anyway.
        """
        layout = self.layout
        binding = self.binding
        channels = self.channels
        code = Code([I32, I32], [])
        ptr, length = 0, 1
        machine = self.machine
        events = machine.event_names()
        order = {c.name: i for i, c in enumerate(channels.channels)}
        keep = _retained_channel(self.document, binding)

        code.get(length).op(0x45).if_()
        code.ret()
        code.end()
        channel_byte = code.local(I32)
        code.get(ptr).memop(0x2D, 0).set(channel_byte)
        payload = code.local(I32)
        code.get(ptr).i32_const(1).op(0x6A).set(payload)
        payload_len = code.local(I32)
        code.get(length).i32_const(1).op(0x6B).set(payload_len)

        def read_payload() -> None:
            code.get(payload)

        def tuning_arm(message: MessageType) -> None:
            # This channel writes parameters rather than raising events, so the
            # model changes and the machine is deliberately not told anything
            # happened. It is first here because it is first in the Rust.
            types = {f.name: f for f in message.fields}
            offsets = _offsets(message)
            for name, (block, param) in sorted(binding.tuning.targets().items()):
                if name not in types:
                    continue
                if (block, param) not in layout.params:
                    raise WasmEmitError(
                        f"tuning writes {block}.{param} -- the generated Rust "
                        f"calls {tunable_setter(block, param)} -- but this "
                        "graph has no such block parameter")
                code.i32_const(layout.params[(block, param)])
                self.emitter.read_field(
                    code, read_payload, offsets[name], types[name].ty)
                code.memop(0x38, 2)

        def input_arm(topic: str, message: MessageType) -> None:
            types = {f.name: f for f in message.fields}
            offsets = _offsets(message)
            if keep == topic:
                # `self.last = message`. A byte copy rather than field-by-field:
                # MVP WebAssembly has no `memory.copy`, and the retained struct
                # is held as wire bytes precisely so this stays a copy.
                for at in range(layout.retained_size):
                    code.i32_const(layout.retained + at)
                    code.get(payload).memop(0x2D, 0, at)
                    code.memop(0x3A, 0)

            def resolve_field(name: str) -> None:
                if name not in types:
                    raise WasmEmitError(
                        f"a binding on {topic!r} reads {name!r}, which "
                        f"{message.name!r} does not carry")
                self.emitter.read_field(
                    code, read_payload, offsets[name], types[name].ty)

            for item in binding.inputs:
                if item.channel != topic:
                    continue
                if item.when:
                    ExprCompiler(
                        code, resolve_field, self.emitter.import_index,
                        lambda: code.call(self.emitter.saturating("i32")),
                    ).compile(expr.parse(item.when))
                else:
                    code.i32_const(1)
                code.if_()
                if self._runs_graph(item.event):
                    # Graph, then machine, then telemetry: the only order in
                    # which a published sample is consistent with itself.
                    self.emit_graph_from(code, read_payload, message)
                code.i32_const(events.index(item.event))
                code.call(self.fn["dispatch"])
                code.end()

        arms: list[tuple[int, MessageType, Callable[[MessageType], None]]] = []
        tuning = binding.tuning
        if tuning is not None and tuning.channel in order:
            message = message_for(channels, tuning.channel)
            _check_message(message, f"the device tunes over {tuning.channel!r}")
            arms.append((order[tuning.channel], message, tuning_arm))
        for topic in dict.fromkeys(item.channel for item in binding.inputs):
            message = message_for(channels, topic)
            _check_message(message, f"the device binds {topic!r}")
            arms.append((order[topic], message,
                         lambda m, t=topic: input_arm(t, m)))

        def chain(index: int) -> None:
            if index == len(arms):
                return
            number, message, body = arms[index]
            code.get(channel_byte).i32_const(number).op(0x46)
            code.if_()
            # `Message::decode` refuses a short payload, and the arm then does
            # nothing at all -- not a partial decode, which is the one thing a
            # framing layer must never hand upwards.
            code.get(payload_len).i32_const(message.wire_size).op(0x4E)
            code.if_()
            body(message)
            code.end()
            code.else_()
            chain(index + 1)
            code.end()

        chain(0)
        return self.emitter.add(code)

    def _runs_graph(self, event: str) -> bool:
        binding = self.binding
        graph = self.document.blocks
        return (binding.compute is not None and graph is not None
                and bool(graph.blocks) and event == binding.compute.on)

    def emit_timer(self, timer) -> int:
        layout = self.layout
        binding = self.binding
        code = Code([], [])
        machine = self.machine
        code.store_f32(layout.uptime_ms, lambda: (
            code.load_f32(layout.uptime_ms),
            code.f32_const(timer.period_ms),
            code.op(0x92)))
        if self._runs_graph(timer.event):
            keep = _retained_channel(self.document, binding)
            if keep is None:
                raise WasmEmitError(
                    f"timer {timer.event!r} runs the graph but no inbound "
                    "channel carries the fields it reads")
            self.emit_graph_from(code, lambda: code.i32_const(layout.retained),
                                 message_for(self.channels, keep))
        code.i32_const(machine.event_names().index(timer.event))
        code.call(self.fn["react"]).op(0x1A)                      # drop
        code.call(self.fn["publish"])
        return self.emitter.add(code)


def _offsets(message: MessageType) -> dict[str, int]:
    out: dict[str, int] = {}
    at = 0
    for entry in message.fields:
        out[entry.name] = at
        at += entry.wire_size
    return out


def _node_ordinal(channels: ChannelSystem, binding: DeviceBinding) -> int:
    names = [n.name for n in channels.nodes]
    return names.index(binding.node) if binding.node in names else 0


def _seq_type(document: SystemDocument, binding: DeviceBinding) -> str:
    """The width the sequence counter wraps at: whichever field publishes it."""
    if binding.telemetry is None or document.channels is None:
        return "u32"
    carrier = message_for(document.channels, binding.telemetry.channel)
    widths = {f.name: f.ty for f in carrier.fields}
    for name, source in binding.telemetry.fields.items():
        if source.strip() == "seq" and widths.get(name, "")[:1] in ("u", "i"):
            return widths[name]
    return "u32"


# --------------------------------------------------------------------------
# The two entry points
# --------------------------------------------------------------------------


def emit_module(
    document: SystemDocument, binding: DeviceBinding | None = None
) -> bytes:
    """One document as a WebAssembly module exporting `codegen_wasm.ABI`.

    `binding=None` means `document.device`, which is what every caller but a
    test wants and is the same default the rest of the pipeline uses.
    """
    binding = binding if binding is not None else document.device
    if binding is None:
        raise WasmEmitError(
            "this document has no `device` section, so there is no ABI to "
            "emit; a model without a binding has no timers, no framing and "
            "nothing to publish")
    if document.channels is None:
        raise WasmEmitError(
            "this document declares no channels, so there is no wire format "
            "to frame against")

    emitter = _Emitter(document, binding)
    layout = emitter.layout
    app = _AppCompiler(emitter)
    machine = _MachineCompiler(emitter)

    app.fn["decode"] = app.emit_decode()
    app.fn["encode"] = app.emit_encode()
    app.fn["sink"] = app.emit_sink()
    app.fn["decoder_push"] = app.emit_decoder_push()
    if (document.blocks is not None and document.blocks.blocks
            and binding.compute is not None):
        app.fn["graph"] = _GraphCompiler(emitter).emit()
    app.fn["dispatch_machine"] = machine.emit_dispatch()
    app.fn["machine_start"] = machine.emit_start()
    app.fn["react"] = app.emit_react()
    app.fn["publish"] = app.emit_publish()
    app.fn["dispatch"] = app.emit_dispatch()
    app.fn["on_frame"] = app.emit_on_frame()
    timers = [app.emit_timer(timer) for timer in binding.timers]

    # The ABI. Seven names, fixed, model-independent, and in the order
    # `codegen_wasm.ABI` declares them, so a reader can line the two up.
    def reset(code: Code) -> None:
        """Every entry point clears the output cursor before it does anything.

        So the caller reads `out_ptr()[..n]` after each call and never has to
        track one -- which is the whole reason this ABI needs no buffer in the
        inbound direction.
        """
        code.store_i32(layout.used, lambda: code.i32_const(0))

    start = Code([], [I32])
    reset(start)
    start.call(app.fn["machine_start"])
    start.load_i32(layout.used)
    emitter.add(start, "start")

    def push_body(code: Code) -> None:
        length = code.local(I32)
        code.get(0).call(app.fn["decoder_push"]).set(length)
        code.get(length).i32_const(0).op(0x4E).if_()
        code.i32_const(layout.frame).get(length).call(app.fn["on_frame"])
        code.end()

    push = Code([I32], [I32])
    reset(push)
    push_body(push)
    push.load_i32(layout.used)
    emitter.add(push, "push")

    stream = Code([I32], [I32])
    reset(stream)
    push_body(stream)
    if timers:
        # The delimiter is the clock, implemented here for the same reason the
        # generated `wasm.rs` implements it in Rust: a rule spelled out at two
        # call sites is a rule that drifts.
        stream.get(0).op(0x45).if_()
        for index in timers:
            stream.call(index)
        stream.end()
    stream.load_i32(layout.used)
    emitter.add(stream, "push_stream")

    tick = Code([I32], [I32])
    reset(tick)
    for ordinal, index in enumerate(timers):
        tick.get(0).i32_const(ordinal).op(0x46).if_()
        tick.call(index)
        tick.end()
    tick.load_i32(layout.used)
    emitter.add(tick, "tick")

    count = Code([], [I32])
    count.i32_const(len(timers))
    emitter.add(count, "timers")

    pointer = Code([], [I32])
    pointer.i32_const(layout.output)
    emitter.add(pointer, "out_ptr")

    overflowed = Code([], [I32])
    overflowed.load_i32(layout.overflowed)
    emitter.add(overflowed, "overflowed")

    emitter.exports.append(("memory", 0x02, 0))
    exported = {name for name, _kind, _index in emitter.exports}
    missing = set(ABI) - exported
    if missing:
        raise WasmEmitError(f"the emitter did not export {sorted(missing)}")
    return emitter.assemble(emitter.initial_image())


def emit_graph_module(document: SystemDocument) -> bytes:
    """The block graph alone, exporting `step` and `memory`. For tests.

    Narrower than `emit_module` on purpose: no framing, no machine, no
    telemetry, so a disagreement it finds is about the ARITHMETIC and nothing
    else. `step` takes the model's inputs in declaration order; it writes every
    model output into linear memory and returns the first one, because MVP
    WebAssembly has no multi-value return and inventing an out-parameter
    convention for a test-only export would be a second ABI to remember.
    """
    graph = document.blocks
    if graph is None or not graph.blocks:
        raise WasmEmitError("this document has no block graph to emit")
    emitter = _Emitter(document, None)
    inner = _GraphCompiler(emitter).emit()
    layout = emitter.layout

    code = Code([F32] * len(graph.inputs), [F32])
    for index in range(len(graph.inputs)):
        code.get(index)
    code.call(inner)
    code.load_f32(layout.outputs[graph.outputs[0]])
    emitter.add(code, "step")
    emitter.exports.append(("memory", 0x02, 0))
    return emitter.assemble(emitter.initial_image())


def graph_layout(document: SystemDocument) -> Layout:
    """The memory map `emit_graph_module` uses.

    Public because a caller that reads what the graph left behind -- a test
    comparing block state against `graph.BlockRun`, or a page plotting an
    internal signal -- needs the addresses, and the alternative is a second
    copy of the allocation rules that drifts the first time one changes.
    """
    return _layout(document, None)
