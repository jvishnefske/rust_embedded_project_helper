"""The payload container: a wasm module in a flash slot, that names its model.

A part running the model-independent host firmware is a wasm interpreter with a
UART. What makes it *this* model's node rather than a generic one is a blob in a
flash slot, and this module is the format of that blob. It is the smallest thing
that can honestly answer the question the rest of this project exists to keep
askable -- "which document is this board running?" -- from the board itself,
without a build, a toolchain, or a serial number written on a sticker.

WHY A CONTAINER AT ALL, rather than the bare wasm bytes. Three facts have to
survive the trip into flash and be readable back out of it: how long the payload
is (flash has no end-of-file), whether it arrived intact (a serial link has no
integrity guarantee, and a half-written slot is worse than an empty one), and
which document it was generated from (`verify.document_digest`, so the chain of
evidence `verify.py` builds does not stop at the host's own claim). Everything
else in the header is there because the interpreter needs it before it can
instantiate anything: how many linear-memory pages to reserve, how many timers
`tick` will accept, how many channels the model declares, and whether the clock
is the wall or the stream.

THE MAGIC IS WRITTEN LAST, AND THAT IS THE WHOLE VALIDITY SCHEME. NOR flash is
erased to 0xFF a sector at a time and programmed by clearing bits, so there is
no atomic "this slot is now good" write available -- except a single word that
was deliberately left erased. So the loader writes bytes 4..64, the timer table
and the payload; reads it all back and checks both CRCs; and only then programs
bytes 0..4 with ``MBWP``. A slot whose first word is not ``MBWP`` is empty, full
stop. An interrupted transfer leaves a slot that reads as empty rather than as a
payload that traps, and no second sector, no A/B pair and no journal is needed
to get there.

For that to work the header CRC must not depend on whether the magic has landed,
so ``header_crc32`` is computed over bytes 0..60 WITH THE MAGIC FIELD ZEROED.
The CRC the host computes before it sends anything is therefore the same CRC the
device computes over a slot whose first word is still 0xFFFFFFFF, and the same
one it computes a moment later over a slot that says ``MBWP``. Nothing has to be
recomputed, and the validity marker cannot be a CRC over itself.

WHAT IS DELIBERATELY NOT HERE. No compression: the loader's bottleneck is a
115200-baud UART and a deflate decoder in the host firmware is more no_std code
than the seconds it would save are worth. No signature: this container says what
a payload IS, not who is allowed to send one, and a MAC without key storage and
a secure-boot story would be decoration. No relocation or linking information:
the payload is a complete wasm module and the interpreter is the loader. No
second slot: see the paragraph above -- the magic-last discipline is what an A/B
scheme would have bought, at a quarter of the flash.

THE HONEST LIMIT. A CRC-32 catches a link that dropped bytes and a flash that
did not take; it catches nothing a deliberate attacker does. ``document_sha256``
is a *name*, not a proof: it says which document the host that packed this blob
believed it was packing, and it is only as good as the host that computed it.
What makes it worth carrying is that the same digest appears at the top of
``verify.py``'s chain, so a deployed part and a report can be lined up by
something stronger than a filename.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Any

from model_based.device import DeviceBinding
from model_based.expr import FUNCTIONS
from model_based.project import SystemDocument

#: The four bytes that mean "a payload lives here". Written last; see above.
MAGIC = b"MBWP"

#: The header is a fixed 64 bytes so that an interpreter with no allocator can
#: read it into a stack buffer of a size it knows at compile time. The timer
#: table that follows is variable, which is why it is not in the header.
HEADER_LEN = 64

#: Bumped when the layout below changes in a way an older host cannot read.
#: A host that does not recognise the version must refuse rather than guess:
#: a field that moved is a timer period read as a channel count.
VERSION = 1

#: Where ``header_crc32`` lives, and therefore how much of the header it covers.
#: Everything before it, with the magic masked to zero.
HEADER_CRC_OFFSET = 60

#: The explicit hole between the last field and the CRC. Zeroed on write and
#: CHECKED on read: padding nobody checks is padding a future field cannot use,
#: because there is no way to tell a zero somebody meant from a byte that was
#: never written.
PAD_OFFSET = 54
PAD_LEN = HEADER_CRC_OFFSET - PAD_OFFSET

#: How the payload is clocked, as it appears in the header. ``stream`` makes the
#: frame delimiter the clock -- the rule `codegen_wasm` puts in the generated
#: Rust -- which is what makes a comparison against the oracle byte-exact.
#: ``wall`` is what a deployed node actually does and what cannot be compared.
CLOCK_MODES = {"wall": 0, "stream": 1}
CLOCK_NAMES = {value: name for name, value in CLOCK_MODES.items()}

#: 0xFF is the loader's channel index (see `payload_loader`), so a model with
#: 255 channels would have one the loader eats. Enforced here rather than in
#: the loader because this is where a model becomes bytes.
MAX_CHANNELS = 0xFF


class PayloadError(ValueError):
    """Raised for a payload this refuses to build, or refuses to believe."""


def _libm_symbols() -> frozenset[str]:
    """The libm symbol names, read out of `expr`'s own Rust renderings.

    Derived rather than listed. The catalogue in `expr.py` is where somebody
    adds a function, and a hard-coded copy here would be correct until the day
    it was not -- at which point a payload would import ``env.erff``, the host
    firmware would refuse an import it had never heard of, and the failure
    would point at the loader instead of at the two lists that disagreed.
    """
    names = set()
    for fn in FUNCTIONS.values():
        if not fn.needs_libm:
            continue
        _before, _sep, rest = fn.rust.partition("libm::")
        names.add(rest.split("(", 1)[0])
    return frozenset(names)


#: Every name a payload is allowed to import from the ``env`` module.
#:
#: A `#![no_std]` build of the generated crate links `libm` in Rust and imports
#: nothing at all, which is the shape this project produces today. The set
#: exists for the OTHER shape -- a toolchain that leaves the transcendentals as
#: imports -- so that the host firmware has a bounded, known list of functions
#: to provide, and so that a module wanting anything else is refused HERE, by a
#: tool with a good error message, rather than on a part by an interpreter with
#: none.
HOST_MATH_IMPORTS: frozenset[str] = _libm_symbols()


def crc32(data: bytes) -> int:
    """CRC-32, the ordinary one: IEEE 802.3, reflected, polynomial 0xEDB88320.

    Named in full because the other half of this protocol is Rust on a part,
    and "CRC-32" alone is a family rather than an algorithm. This is what
    `zlib.crc32`, `crc32fast` and every bootloader in the world compute.
    """
    return zlib.crc32(data) & 0xFFFFFFFF


# --------------------------------------------------------------------------
# Reading the wasm binary format
#
# Siblings of `codegen_wasm.wasm_exports`, and written the same way for the
# same reason: thirty lines of a stable, documented binary format rather than
# a dependency that a `#![no_std]` project would then have to justify twice.
# --------------------------------------------------------------------------

_WASM_PREAMBLE = b"\0asm\x01\x00\x00\x00"


def _leb(module: bytes, at: int) -> tuple[int, int]:
    """One unsigned LEB128, and where it ended."""
    value = shift = 0
    while True:
        byte = module[at]
        at += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, at


def _sleb(module: bytes, at: int) -> tuple[int, int]:
    """One signed LEB128. Constants in a wasm body are signed."""
    value = shift = 0
    while True:
        byte = module[at]
        at += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            if byte & 0x40 and shift < 64:
                value -= 1 << shift
            return value, at


def _sections(module: bytes):
    """Yields ``(id, start, end)`` for each section. The loop every reader has."""
    if module[:8] != _WASM_PREAMBLE:
        raise ValueError("not a WebAssembly module")
    at = 8
    while at < len(module):
        section = module[at]
        at += 1
        size, at = _leb(module, at)
        yield section, at, at + size
        at += size


def _limits(module: bytes, at: int) -> tuple[int, int]:
    """A limits record: a flag byte, a minimum, and sometimes a maximum."""
    flags = module[at]
    at += 1
    minimum, at = _leb(module, at)
    if flags & 0x01:
        _maximum, at = _leb(module, at)
    return minimum, at


def _name(module: bytes, at: int) -> tuple[str, int]:
    length, at = _leb(module, at)
    return module[at:at + length].decode("utf-8"), at + length


def wasm_imports(module: bytes) -> list[tuple[str, str]]:
    """Every ``(module, name)`` a compiled module imports, in declared order.

    Section 2 of the binary format: a count, then that many records of two
    names, a kind byte, and a kind-specific descriptor. The descriptors have to
    be parsed even though nothing here wants them, because they are what says
    where the next record starts.

    Worth having outside a test: an unexpected import is the failure mode that
    presents on a part as "the module would not instantiate" with no name
    attached, and the name is the entire diagnosis.
    """
    imports: list[tuple[str, str]] = []
    for section, start, end in _sections(module):
        if section != 2:
            continue
        count, at = _leb(module, start)
        for _ in range(count):
            mod, at = _name(module, at)
            field, at = _name(module, at)
            kind = module[at]
            at += 1
            if kind == 0x00:                       # a function: a type index
                _type, at = _leb(module, at)
            elif kind == 0x01:                     # a table: element type, limits
                at += 1
                _min, at = _limits(module, at)
            elif kind == 0x02:                     # a memory: limits
                _min, at = _limits(module, at)
            elif kind == 0x03:                     # a global: value type, mutability
                at += 2
            else:
                raise ValueError(f"unknown import kind 0x{kind:02x}")
            imports.append((mod, field))
        if at > end:                               # pragma: no cover - malformed
            raise ValueError("the import section overran its own length")
    return imports


def wasm_memory_pages(module: bytes) -> int:
    """How many 64 KiB pages of linear memory the module asks for at startup.

    Section 5, or section 2 when the memory is imported rather than defined --
    both are checked, because "which one" is a property of the toolchain and
    not of the model, and an interpreter that reserved nothing for an imported
    memory would fail at the first `out_ptr` read.

    Zero is a real answer and means the module declares no memory at all, which
    for this ABI means it cannot pass a byte in either direction.
    """
    for section, start, _end in _sections(module):
        if section == 2:
            count, at = _leb(module, start)
            for _ in range(count):
                _mod, at = _name(module, at)
                _field, at = _name(module, at)
                kind = module[at]
                at += 1
                if kind == 0x00:
                    _type, at = _leb(module, at)
                elif kind == 0x01:
                    at += 1
                    _min, at = _limits(module, at)
                elif kind == 0x02:
                    pages, at = _limits(module, at)
                    return pages
                elif kind == 0x03:
                    at += 2
        elif section == 5:
            count, at = _leb(module, start)
            if count:
                pages, _at = _limits(module, at)
                return pages
    return 0


def wasm_timer_count(module: bytes) -> int | None:
    """What the module's ``timers()`` export returns, read out of its body.

    The generated `timers()` is a single constant -- `codegen_wasm` emits the
    binding's timer count as a literal -- so it can be read without a runtime,
    and reading it is what lets `pack_payload` refuse a module built from a
    different binding than the one it is being packed with. That mismatch is
    otherwise invisible until a part instantiates the payload and finds it has
    three timers to fire and a header that promised one.

    ``None`` means "not a bare constant", which is not an error: a future
    toolchain is entitled to emit something else, and a refusal this cannot
    justify is worse than a check it did not make.
    """
    imported_functions = 0
    index: int | None = None
    code: tuple[int, int] | None = None
    for section, start, end in _sections(module):
        if section == 2:
            # Only the COUNT of imported functions matters here: the function
            # index space puts every imported function before every defined one.
            count, at = _leb(module, start)
            for _ in range(count):
                _mod, at = _name(module, at)
                _field, at = _name(module, at)
                kind = module[at]
                at += 1
                if kind == 0x00:
                    imported_functions += 1
                    _type, at = _leb(module, at)
                elif kind == 0x01:
                    at += 1
                    _min, at = _limits(module, at)
                elif kind == 0x02:
                    _min, at = _limits(module, at)
                elif kind == 0x03:
                    at += 2
        elif section == 7:
            count, at = _leb(module, start)
            for _ in range(count):
                name, at = _name(module, at)
                kind = module[at]
                at += 1
                target, at = _leb(module, at)
                if name == "timers" and kind == 0x00:
                    index = target
        elif section == 10:
            code = (start, end)
    if index is None or code is None:
        return None
    defined = index - imported_functions
    if defined < 0:
        return None                # `timers` is imported: nothing to read
    count, at = _leb(module, code[0])
    if defined >= count:
        return None                # pragma: no cover - malformed
    for _ in range(defined):
        size, at = _leb(module, at)
        at += size
    size, at = _leb(module, at)
    body_end = at + size
    locals_, at = _leb(module, at)
    if locals_ != 0 or at >= body_end or module[at] != 0x41:   # i32.const
        return None
    value, at = _sleb(module, at + 1)
    if at != body_end - 1 or module[at] != 0x0B:               # end
        return None
    return value


# --------------------------------------------------------------------------
# The header
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PayloadHeader:
    """The 64 bytes at the top of a slot, plus the timer table that follows.

    | offset | size | field             |
    |--------|------|-------------------|
    | 0      | 4    | magic ``MBWP``    |
    | 4      | 2    | version           |
    | 6      | 2    | header_len (64)   |
    | 8      | 4    | payload_len       |
    | 12     | 4    | payload_crc32     |
    | 16     | 32   | document_sha256   |
    | 48     | 2    | timer_count       |
    | 50     | 1    | clock_mode        |
    | 51     | 1    | channel_count     |
    | 52     | 2    | memory_pages      |
    | 54     | 6    | padding, zeroed   |
    | 60     | 4    | header_crc32      |

    Little-endian throughout, because both targets are and a byte order nobody
    has to convert is a byte order nobody gets wrong.
    """

    #: Layout version. A host that does not know it must refuse.
    version: int
    #: Always `HEADER_LEN` today. Carried so a later version can grow the
    #: header and an older reader can say "64, and this says 72" rather than
    #: reading the timer table out of the middle of a field it does not know.
    header_len: int
    #: Bytes of wasm following the timer table. Flash has no end-of-file.
    payload_len: int
    #: CRC-32 of exactly those bytes, as `crc32` computes it.
    payload_crc32: int
    #: `verify.document_digest` of the document this was generated from, as
    #: hex. The whole reason a deployed part can NAME what it is running.
    document_sha256: str
    #: How many entries the timer table has, and how many `tick` will accept.
    timer_count: int
    #: ``wall`` or ``stream``; see `CLOCK_MODES`.
    clock_mode: str
    #: How many channels the model declares. Below `MAX_CHANNELS` by
    #: construction, so index 0xFF stays the loader's.
    channel_count: int
    #: Pages of linear memory the module wants, so an interpreter with no
    #: allocator can decide whether it fits before it starts parsing.
    memory_pages: int
    #: Timer periods in MICROSECONDS, in `tick` index order. Microseconds
    #: rather than milliseconds because a 2 kHz control law is an ordinary
    #: thing to ask for and 0.5 ms is not an integer.
    timer_periods_us: tuple[int, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "header_len": self.header_len,
            "payload_len": self.payload_len,
            "payload_crc32": self.payload_crc32,
            "document_sha256": self.document_sha256,
            "timer_count": self.timer_count,
            "clock_mode": self.clock_mode,
            "channel_count": self.channel_count,
            "memory_pages": self.memory_pages,
            "timer_periods_us": list(self.timer_periods_us),
        }


def header_crc32(header: bytes) -> int:
    """The CRC of a header, over bytes 0..60 with the magic field zeroed.

    Masking the magic is what lets the same value be written before the magic
    is and checked after. Every reader of a slot must mask it the same way,
    including the one reading a slot whose first word is still 0xFFFFFFFF.
    """
    if len(header) < HEADER_CRC_OFFSET:
        raise PayloadError(
            f"a header is {HEADER_LEN} bytes; this is {len(header)}")
    return crc32(b"\x00\x00\x00\x00" + bytes(header[4:HEADER_CRC_OFFSET]))


def build_payload(
    module: bytes,
    *,
    document_sha256: str,
    timer_periods_us: tuple[int, ...] = (),
    channel_count: int = 0,
    memory_pages: int | None = None,
    clock_mode: str = "stream",
    version: int = VERSION,
) -> bytes:
    """The bytes, from values that have already been checked.

    Separate from `pack_payload` so that the wire vectors in
    `payload_loader.wire_vectors` can be built from fixed numbers rather than
    from a document whose serialisation is free to change -- vectors that
    churned every time an unrelated field was added to a document would be
    vectors nobody re-exported.
    """
    digest = bytes.fromhex(document_sha256)
    if len(digest) != 32:
        raise PayloadError(
            f"document_sha256 must be 32 bytes of sha256; got {len(digest)}")
    if clock_mode not in CLOCK_MODES:
        raise PayloadError(
            f"unknown clock mode {clock_mode!r}; known: "
            f"{', '.join(sorted(CLOCK_MODES))}")
    if memory_pages is None:
        memory_pages = wasm_memory_pages(module)

    header = bytearray(HEADER_LEN)
    header[0:4] = MAGIC
    struct.pack_into(
        "<HHII", header, 4, version, HEADER_LEN, len(module), crc32(module))
    header[16:48] = digest
    struct.pack_into(
        "<HBBH", header, 48, len(timer_periods_us),
        CLOCK_MODES[clock_mode], channel_count, memory_pages)
    # The padding is already zero; spelled out so that the one place it could
    # stop being zero is the one place it is written.
    header[PAD_OFFSET:HEADER_CRC_OFFSET] = bytes(PAD_LEN)
    struct.pack_into("<I", header, HEADER_CRC_OFFSET, header_crc32(header))

    table = b"".join(struct.pack("<I", period) for period in timer_periods_us)
    return bytes(header) + table + module


def pack_payload(
    document: SystemDocument,
    binding: DeviceBinding,
    module: bytes,
    *,
    clock_mode: str = "stream",
) -> bytes:
    """A document, a binding and a compiled module, as a slot's worth of bytes.

    Every refusal below names the thing it is refusing, because the audience is
    somebody holding a module they believe is fine, and "invalid payload" sends
    them to read this file instead of to fix their model.
    """
    # Imported here rather than at module scope: `verify` reaches into the
    # flasher, the image builder and cargo, and a container format should not
    # drag all of that in to be read. Deferring also keeps the direction of the
    # dependency free for `verify` to import this.
    from model_based.verify import document_digest

    if clock_mode not in CLOCK_MODES:
        raise PayloadError(
            f"unknown clock mode {clock_mode!r}; known: "
            f"{', '.join(sorted(CLOCK_MODES))}")
    if module[:8] != _WASM_PREAMBLE:
        raise PayloadError(
            "the payload is not a WebAssembly module: it does not begin with "
            "the wasm preamble. A native build of the crate is the usual cause.")

    for name, field in wasm_imports(module):
        if name != "env" or field not in HOST_MATH_IMPORTS:
            raise PayloadError(
                f"the module imports {name}.{field}, which the host firmware "
                f"does not provide. A payload may import only the {len(HOST_MATH_IMPORTS)} "
                f"libm names in HOST_MATH_IMPORTS from \"env\"; everything else "
                f"has to be in the module.")

    pages = wasm_memory_pages(module)
    if pages == 0:
        raise PayloadError(
            "the module declares no linear memory, so it can neither be given "
            "a byte nor hand one back: the ABI passes everything through "
            "`memory` and `out_ptr`.")

    declared = wasm_timer_count(module)
    if declared is not None and declared != len(binding.timers):
        events = ", ".join(t.event for t in binding.timers) or "none"
        raise PayloadError(
            f"the module's timers() returns {declared} but the binding "
            f"declares {len(binding.timers)} ({events}). The module was built "
            f"from a different binding than the one it is being packed with.")

    channels = list(document.channels.channels) if document.channels else []
    if len(channels) >= MAX_CHANNELS:
        raise PayloadError(
            f"{document.name} declares {len(channels)} channels, and index "
            f"0x{MAX_CHANNELS:02X} is the loader's own. A model may declare at "
            f"most {MAX_CHANNELS - 1}.")

    periods: list[int] = []
    for timer in binding.timers:
        micros = round(timer.period_ms * 1000)
        if micros <= 0:
            raise PayloadError(
                f"timer {timer.event!r} has a period of {timer.period_ms:g} ms, "
                f"which is not a period this can put in the table.")
        if micros > 0xFFFFFFFF:
            raise PayloadError(
                f"timer {timer.event!r} has a period of {micros} us, which does "
                f"not fit the table's u32 (the longest is about 71 minutes).")
        periods.append(micros)

    return build_payload(
        module,
        document_sha256=document_digest(document),
        timer_periods_us=tuple(periods),
        channel_count=len(channels),
        memory_pages=pages,
        clock_mode=clock_mode,
    )


def parse_payload(blob: bytes) -> tuple[PayloadHeader, bytes]:
    """A slot's bytes, as a header and the wasm that follows -- or a refusal.

    The order of the checks is the design. The magic is looked at FIRST, so a
    slot that was never written, or a transfer that was interrupted before its
    last word, reports "empty" rather than "corrupt": those are different facts
    and only one of them is a reason to worry. A slot that claims to hold a
    payload and then fails its CRC is the one that has actually gone wrong.
    """
    if len(blob) < HEADER_LEN:
        raise PayloadError(
            f"a payload is at least {HEADER_LEN} bytes of header; this is "
            f"{len(blob)}")
    header = blob[:HEADER_LEN]
    if header[0:4] != MAGIC:
        raise PayloadError(
            f"empty slot: the first word is {header[0:4].hex()} and a payload "
            f"begins with {MAGIC.decode('ascii')}. The magic is written last, "
            f"after the CRCs check out, so a slot that has never been written "
            f"and a transfer that did not finish look the same on purpose.")
    stored = struct.unpack_from("<I", header, HEADER_CRC_OFFSET)[0]
    if stored != header_crc32(header):
        raise PayloadError(
            f"the header CRC is 0x{stored:08x} and the bytes say "
            f"0x{header_crc32(header):08x}: the header is corrupt.")

    version, header_len, payload_len, payload_crc = struct.unpack_from(
        "<HHII", header, 4)
    if version != VERSION:
        raise PayloadError(
            f"payload format version {version}; this host reads version "
            f"{VERSION} and will not guess at a layout it does not know.")
    if header_len != HEADER_LEN:
        raise PayloadError(
            f"the header says it is {header_len} bytes; this host knows "
            f"{HEADER_LEN}.")
    digest = header[16:48].hex()
    timer_count, clock, channel_count, memory_pages = struct.unpack_from(
        "<HBBH", header, 48)
    if clock not in CLOCK_NAMES:
        raise PayloadError(
            f"clock mode {clock} is not one this knows: "
            f"{', '.join(f'{v}={k}' for k, v in sorted(CLOCK_MODES.items()))}")
    if header[PAD_OFFSET:HEADER_CRC_OFFSET] != bytes(PAD_LEN):
        raise PayloadError(
            "the header's reserved bytes are not zero. They are checked so "
            "that a later version can actually use them: a field nobody "
            "cleared is a field nobody can tell from one somebody set.")

    table_end = HEADER_LEN + 4 * timer_count
    if len(blob) < table_end + payload_len:
        raise PayloadError(
            f"the header promises {timer_count} timers and {payload_len} bytes "
            f"of payload, which needs {table_end + payload_len} bytes; the slot "
            f"holds {len(blob)}.")
    periods = struct.unpack_from(f"<{timer_count}I", blob, HEADER_LEN)
    module = bytes(blob[table_end:table_end + payload_len])
    if crc32(module) != payload_crc:
        raise PayloadError(
            f"the payload CRC is 0x{payload_crc:08x} and the {payload_len} "
            f"bytes in the slot make 0x{crc32(module):08x}.")

    return PayloadHeader(
        version=version,
        header_len=header_len,
        payload_len=payload_len,
        payload_crc32=payload_crc,
        document_sha256=digest,
        timer_count=timer_count,
        clock_mode=CLOCK_NAMES[clock],
        channel_count=channel_count,
        memory_pages=memory_pages,
        timer_periods_us=tuple(periods),
    ), module
