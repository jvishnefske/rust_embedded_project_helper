"""The host firmware: one image per part, and every model it will ever run.

Everything else this project generates is a crate FOR A DOCUMENT. This one is
not, and that is the whole of its reason to exist. A node running it is a wasm
interpreter with a serial link and a slot in flash; what makes it *this* model's
node is a blob in that slot, put there over the link its telemetry already uses.
So a team deploys a model without a toolchain, without a rebuild, and without
resetting the part -- and two nodes running two different models are running the
SAME image, which is a thing a report can check rather than assume.

WHY THE CRATE IS GENERATED AND NOT CHECKED IN. It has no model in it, so the
obvious thing would be to write it once by hand. It is generated anyway, for the
same reason every other Rust file here is: the protocol, the container layout and
the status codes are defined in Python, and a hand-written Rust copy of them
drifts. Here the constants are emitted from `payload.py` and `payload_loader.py`
themselves, and the crate's own unit tests replay
`tests/vectors/loader_vectors.json` -- so the two implementations cannot disagree
without a test going red. Generation also keeps the build content-addressed: the
crate is keyed by ITS OWN sources digest rather than by a document, which is the
mechanical statement of "one firmware, any model".

WHICH INTERPRETER, AND WHY NOT THE OBVIOUS ONE. `tinywasm`, not `wasmi`. This
reverses what the design expected, for a hard reason rather than a preference:
wasmi 2.0 does not compile for `riscv32imc-unknown-none-elf` AT ALL. It reaches
for `alloc::sync::Arc` and atomic read-modify-write; the part has no
compare-and-swap; and wasmi exposes no `portable-atomic` feature to route around
it. `-Ctarget-feature=+forced-atomics` does not help, and neither does `+a`.
tinywasm ships `portable-atomic` as a first-class feature and builds. It is
slower, and that is the trade that was actually available.

TWO CONSTRAINTS THAT SHAPE EVERYTHING BELOW.

The first is linear memory. A cargo-built wasm module declares SEVENTEEN pages --
1,114,112 bytes -- because that is LLD's default wasm stack, and it fits nowhere
on either part. `wasm_emit.emit_module` already declares one page, so the real
deployment path is fine; this host does not take that on trust. It caps linear
memory at a single 64 KiB page, refuses a header that asks for more with
`E_WASM(W_MEMORY)`, and installs tinywasm's `ResourceLimiter` as the runtime
backstop for a module that tries to grow past it.

The second is the F407's heap. There is no slack in it. The numbers are reported
by `build_host` rather than asserted here, because a heap size in a docstring is
a claim and a heap size out of a linker is a measurement.

WHAT IS DELIBERATELY NOT HERE. No fuel by default: tinywasm's only fuel path is
the separate resumable-execution API, which costs 30-45 KiB of flash, so it is
used -- a wedged model must not wedge the loader -- but the budget is a round
count rather than a scheduler, and a model that overruns it is stopped rather
than preempted. No partition-table writer: the host CHECKS that nothing overlaps
its slot and refuses BEGIN if something does, and writing a corrected table is a
job for the flasher, not for the part. No validation of the module before it is
parsed: `tinywasm` is built with `validate` off, so a malformed module is a
memory-safety question and not merely a refusal. That is a deliberate decision
and not an oversight -- payloads come from this project's own emitter, checked by
`payload.pack_payload` before they are ever sent, and the container's CRC covers
the bytes in the slot -- but it is the one place where "the part refuses bad
input" stops being true, and it is written here rather than discovered.

WHAT THE PART DOES NOT ATTEST TO. `HELLO` reports a firmware digest of thirty-two
zero bytes, exactly as `payload_loader.VirtualHost` does, because the part does
not hash its own image. A digest baked in at build time would be a digest of
something other than what is running, which is the one kind of dishonesty a chain
of evidence cannot survive. `build_host` returns the real ELF digest to the host
side, where it can be compared with what was flashed; closing the last gap needs
the part to hash its own flash extent, and nobody has written that.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from model_based import payload as _payload
from model_based import payload_loader as _loader
from model_based.codegen_app import generate_framing_rs
from model_based.device import CHIPS, Chip, PayloadSlot
from model_based.expr import FUNCTIONS

#: The parts a host firmware is generated for. One per family, deliberately:
#: the point of the exercise is that the second family costs a `main.rs` and a
#: flash driver, and a third that is neither would prove nothing a second does
#: not already.
HOST_CHIPS: tuple[str, ...] = ("esp32c3", "stm32f407vg")

#: The crate's package and library names. Fixed rather than derived from a
#: document, which is the whole claim this module makes.
CRATE_NAME = "mb-host"
LIB_NAME = "mb_host"
BIN_NAME = "host"

_HEADER = "// @generated by model-based. Do not edit; regenerate from the model.\n"

#: The interpreter. Pinned rather than floated, like every other dependency
#: here. 0.11 has an MSRV of 1.98, which is the stable this project builds with;
#: an older toolchain fails in the dependency rather than in this crate, which
#: is a confusing place to be told.
TINYWASM_VERSION = "~0.11"
#: SHA-256 for the DIGEST command. A cryptographic hash is the one thing in this
#: crate not worth hand-rolling, and the wire vectors check the result.
SHA2_VERSION = "~0.10"
#: The transcendentals a payload is allowed to import; see `payload.py`.
LIBM_VERSION = "~0.2"

#: The allocator and the flash driver, per family. Pinned like everything else.
#:
#: `esp-alloc` is 0.10 rather than 0.9 for a reason worth writing down: 0.9
#: depends on an `esp-sync` that `esp-hal` 1.1 has moved past, so the graph ends
#: up with two of them and the chip feature reaches only one. What you see is
#: esp-sync's build script saying "expected exactly one of the following
#: features to be enabled", naming neither the crate that asked for it nor the
#: one that did not.
ESP_ALLOC_VERSION = "0.10"
ESP_STORAGE_VERSION = "0.9"
EMBEDDED_ALLOC_VERSION = "0.6"
EMBEDDED_STORAGE_VERSION = "0.3"
EMBEDDED_IO_VERSION = "0.7"

#: The largest COBS-decoded frame either direction. A DATA request is four
#: offset bytes plus `payload_loader.CHUNK`, plus the channel and command
#: bytes, and one vector deliberately sends a chunk one byte over the cap -- so
#: the buffer has to be big enough to DECODE the frame that gets refused, or
#: the refusal never happens and the vector fails for the wrong reason.
#:
#: The slack above that is the greeting `start()` returns, which travels in the
#: END reply. A model whose entry actions publish more than fits is truncated;
#: see the note in `loader.rs`.
MAX_FRAME = 1088

#: Pages of linear memory a payload may declare. See the module docstring: this
#: is the constraint, not a tuning knob.
MAX_MEMORY_PAGES = 1

#: Timers the wall clock can hold. The header's `timer_count` is a u16 and this
#: is not, so a payload declaring more is refused with `E_TIMERS`. Sixteen is
#: past anything the models here declare and costs 192 bytes of state.
MAX_TIMERS = 16

#: Fuel per resume, and how many resumes one ABI call may take before the host
#: gives up and calls it a trap. 128 instructions is tinywasm's own checking
#: granularity, so the budget overshoots slightly and the numbers are round
#: rather than exact.
FUEL_PER_RESUME = 20_000
FUEL_ROUNDS = 64

#: Heap for the interpreter, per part. STARTING POINTS, not conclusions --
#: `build_host` reports what the linker actually produced and the F407's figure
#: is the one with no slack in it. See the module docstring.
#: MEASURED, not chosen. Under QEMU on a Cortex-M4F, with `embedded-alloc`'s
#: reusing allocator and the allocator's OWN accounting rather than the sum of
#: the requests, a one-page payload built by this project's emitter peaks at
#: 83,404 bytes: 65,536 of linear memory, the fixed value stacks `engine.rs`
#: configures, and about 10 KiB of interpreter structures. Parsing costs a
#: transient of roughly four bytes per byte of module, freed before
#: instantiation finishes.
#:
#: TWO instances peak at 166,032, measured the same way. That is the C3's case
#: and not the F407's; see below.
#:
#: THE F407 FIGURE IS NOT THE 88 KiB THE DESIGN ASSUMED. 88 KiB does hold --
#: 83,404 of 90,112, with 6,708 to spare -- but only for the ~1.7 KB modules
#: this project emits today, and parsing costs roughly four bytes of heap per
#: byte of module. Seven percent of headroom is one slightly larger model away
#: from an allocation that fails on a bench. 108 KiB is what the part's RAM
#: actually allows once 2 KiB of statics and a generous 18 KiB of stack are
#: set aside, and it leaves 27 KiB -- room for a model several times the size
#: of anything here.
#:
#: The C3 keeps a suspended instance alive across a deploy, because its slot is
#: not in the address space and a failed transfer must be able to put the old
#: model straight back. Its peak is therefore the measured two-instance figure,
#: 166,032, plus a RAM copy of the module it is about to parse; 192 KiB leaves
#: about 30 KiB over that. The F407 never pays it: its slot IS in the address
#: space, so the instance cannot outlive BEGIN and is torn down there.
HEAP_BYTES = {
    "esp32c3": 192 * 1024,
    "stm32f407vg": 108 * 1024,
}

#: Bytes of the serial link buffered per poll. One DATA frame is about 520
#: bytes on the wire, so this drains a frame in two passes and leaves the
#: peripheral's own FIFO the job of not overflowing between them.
POLL_BYTES = 256

# --------------------------------------------------------------------------
# The header layout, derived from `payload.py` rather than copied out of it
#
# Every offset below is computed from the same constants and the same struct
# formats `payload.build_payload` writes with, so a field that moves there
# moves here. The assertion at the end is what turns that from a claim into a
# check: it fires at import time, which is the earliest anything can.
# --------------------------------------------------------------------------

_OFF_MAGIC = 0
_OFF_VERSION = len(_payload.MAGIC)
_OFF_HEADER_LEN = _OFF_VERSION + struct.calcsize("<H")
_OFF_PAYLOAD_LEN = _OFF_HEADER_LEN + struct.calcsize("<H")
_OFF_PAYLOAD_CRC32 = _OFF_PAYLOAD_LEN + struct.calcsize("<I")
_OFF_DOCUMENT_SHA256 = _OFF_PAYLOAD_CRC32 + struct.calcsize("<I")
_OFF_TIMER_COUNT = _OFF_DOCUMENT_SHA256 + 32
_OFF_CLOCK_MODE = _OFF_TIMER_COUNT + struct.calcsize("<H")
_OFF_CHANNEL_COUNT = _OFF_CLOCK_MODE + struct.calcsize("<B")
_OFF_MEMORY_PAGES = _OFF_CHANNEL_COUNT + struct.calcsize("<B")

assert _OFF_MEMORY_PAGES + struct.calcsize("<H") == _payload.PAD_OFFSET, (
    "the header layout derived here no longer reaches payload.PAD_OFFSET; "
    "payload.py grew or moved a field and this module has not followed")

#: The offsets, as the generated Rust names them. Exported so a test can check
#: the Rust against `payload.py` by parsing rather than by eye.
HEADER_OFFSETS: dict[str, int] = {
    "OFF_MAGIC": _OFF_MAGIC,
    "OFF_VERSION": _OFF_VERSION,
    "OFF_HEADER_LEN": _OFF_HEADER_LEN,
    "OFF_PAYLOAD_LEN": _OFF_PAYLOAD_LEN,
    "OFF_PAYLOAD_CRC32": _OFF_PAYLOAD_CRC32,
    "OFF_DOCUMENT_SHA256": _OFF_DOCUMENT_SHA256,
    "OFF_TIMER_COUNT": _OFF_TIMER_COUNT,
    "OFF_CLOCK_MODE": _OFF_CLOCK_MODE,
    "OFF_CHANNEL_COUNT": _OFF_CHANNEL_COUNT,
    "OFF_MEMORY_PAGES": _OFF_MEMORY_PAGES,
    "OFF_PADDING": _payload.PAD_OFFSET,
    "OFF_HEADER_CRC32": _payload.HEADER_CRC_OFFSET,
}


class HostError(RuntimeError):
    """Raised when a host firmware cannot be generated or cannot be built."""


@dataclass(frozen=True, slots=True)
class HostBuild:
    """What came out of a build, and how big it is.

    Sizes are read out of the ELF's section headers rather than out of a
    tool's stdout, so the numbers are the same on a machine with no binutils.
    `flash` and `ram` are the two that decide whether the image fits: what the
    loader must write, and what is gone before the allocator starts.
    """

    #: Which part this was built for, and its target triple.
    chip: str
    target: str
    #: The linked ELF. Copied out of the shared target directory, as `verify`
    #: does, so a second chip's build cannot overwrite it.
    elf: Path
    #: Section sizes, in bytes, straight from the section headers.
    text: int
    rodata: int
    data: int
    bss: int
    #: `text + rodata + data`: what occupies flash. `.data` counts because its
    #: initialisers are stored in flash and copied to RAM at reset.
    flash: int
    #: Address space the linker held that is neither code nor data: the
    #: reserved stack, and alignment placeholders. See `_grouped`.
    reserved: int
    #: `data + bss + reserved`: RAM that is gone before `main` allocates
    #: anything. The heap is part of it.
    ram: int
    #: Every allocated section, as `(name, size)`, largest first. The raw
    #: material for the two rollups above, so a surprising total can be read
    #: rather than re-derived.
    sections: tuple[tuple[str, int], ...]
    #: The heap the binary reserves for the interpreter. Part of `bss`.
    heap: int
    #: Where the payload lives on this part.
    slot: PayloadSlot
    #: The digest the build is keyed on, and the digest of what came out.
    sources_sha256: str
    elf_sha256: str

    def as_dict(self) -> dict[str, object]:
        return {
            "chip": self.chip,
            "target": self.target,
            "elf": str(self.elf),
            "text": self.text,
            "rodata": self.rodata,
            "data": self.data,
            "bss": self.bss,
            "reserved": self.reserved,
            "flash": self.flash,
            "ram": self.ram,
            "heap": self.heap,
            "sections": {name: size for name, size in self.sections},
            "sources_sha256": self.sources_sha256,
            "elf_sha256": self.elf_sha256,
        }


def _chip_spec(chip: str) -> Chip:
    if chip not in HOST_CHIPS:
        raise HostError(
            f"there is no host firmware for {chip!r}; this generates one for "
            f"{', '.join(HOST_CHIPS)} and a third family is a `main.rs` and a "
            f"flash driver rather than a flag")
    return CHIPS[chip]


def _slot(chip: str) -> PayloadSlot:
    spec = _chip_spec(chip)
    if spec.payload_slot is None:                # pragma: no cover - table-checked
        raise HostError(
            f"{chip} has no payload slot in the chip table, so a host firmware "
            f"for it would have nowhere to put a model")
    return spec.payload_slot


# --------------------------------------------------------------------------
# The model-independent Rust: everything that is the same on every part
# --------------------------------------------------------------------------


def _crc_rs() -> str:
    """CRC-32, streaming, with a sixteen-entry table.

    Streaming rather than one-shot because the payload is read back out of
    flash a few hundred bytes at a time -- a device that had to hold the whole
    module in RAM to check it would have a RAM limit set by the CRC rather
    than by the interpreter, which is the wrong thing to be limited by.
    """
    return _HEADER + '''//! CRC-32: IEEE 802.3, reflected, polynomial 0xEDB88320.
//!
//! Named in full because the other half of this protocol is Python, and
//! "CRC-32" alone is a family rather than an algorithm. This is what
//! `zlib.crc32` computes, and the wire vectors check that it is.
//!
//! Streaming, because the bytes being checked are in flash and are read back
//! a few hundred at a time. A nibble table rather than a byte table: 64 bytes
//! of rodata instead of 1 KiB, for two shifts per byte instead of one.

const TABLE: [u32; 16] = [
    0x0000_0000, 0x1DB7_1064, 0x3B6E_20C8, 0x26D9_30AC,
    0x76DC_4190, 0x6B6B_51F4, 0x4DB2_6158, 0x5005_713C,
    0xEDB8_8320, 0xF00F_9344, 0xD6D6_A3E8, 0xCB61_B38C,
    0x9B64_C2B0, 0x86D3_D2D4, 0xA00A_E278, 0xBDBD_F21C,
];

/// The state a fresh CRC starts from.
pub const fn begin() -> u32 {
    0xFFFF_FFFF
}

/// Folds more bytes into a running CRC.
pub fn feed(mut state: u32, data: &[u8]) -> u32 {
    for &byte in data {
        state ^= byte as u32;
        state = (state >> 4) ^ TABLE[(state & 0x0F) as usize];
        state = (state >> 4) ^ TABLE[(state & 0x0F) as usize];
    }
    state
}

/// The value a running CRC has reached.
pub const fn finish(state: u32) -> u32 {
    !state
}

/// The CRC of one contiguous slice.
pub fn crc32(data: &[u8]) -> u32 {
    finish(feed(begin(), data))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_check_value_every_implementation_agrees_on() {
        // The standard CRC-32 check value: "123456789" is 0xCBF43926 in every
        // reference implementation there is. If this fails the polynomial or
        // the reflection is wrong, and nothing downstream is worth debugging.
        assert_eq!(crc32(b"123456789"), 0xCBF4_3926);
    }

    #[test]
    fn streaming_and_one_shot_agree() {
        let data: [u8; 300] = core::array::from_fn(|i| (i * 7) as u8);
        let split = finish(feed(feed(begin(), &data[..17]), &data[17..]));
        assert_eq!(split, crc32(&data));
    }
}
'''


def _payload_rs() -> str:
    """The container header, as the part reads it.

    Every offset comes from `HEADER_OFFSETS`, which is derived from
    `payload.py`'s own constants and struct formats. Nothing here is typed by
    hand, which is the only way two readers of one layout stay honest.
    """
    offsets = "".join(
        f"/// Offset of `{name[4:].lower()}` in the header.\n"
        f"pub const {name}: usize = {value};\n"
        for name, value in HEADER_OFFSETS.items()
    )
    return _HEADER + f'''//! The 64 bytes at the top of a slot, and the timer table behind them.
//!
//! A mirror of `payload.py`, generated from its constants rather than copied
//! out of them. The layout, the CRC masking and the order of the checks are
//! all argued for there; what matters here is that the two agree, which the
//! wire vectors and a structural test both hold to.
//!
//! THE MAGIC IS READ FIRST AND WRITTEN LAST. A slot whose first word is not
//! `MBWP` is EMPTY, full stop -- never "corrupt". That is the whole validity
//! scheme: bytes 4.. are written, read back and checked, and only then is the
//! first word programmed. An interrupted transfer therefore reads as an empty
//! slot rather than as a payload that traps, and no second sector, no A/B pair
//! and no journal is needed to get there.
//!
//! For that to work the header CRC must not depend on whether the magic has
//! landed, so it is computed with the magic field MASKED TO ZERO. The value is
//! the same before the magic is programmed and after.

use crate::crc;

/// The four bytes that mean "a payload lives here".
pub const MAGIC: [u8; 4] = *b"{_payload.MAGIC.decode('ascii')}";
/// The layout version this host reads. It refuses any other rather than guess.
pub const VERSION: u16 = {_payload.VERSION};
/// Fixed, so a host with no allocator can read a header into a stack buffer.
pub const HEADER_LEN: usize = {_payload.HEADER_LEN};

{offsets}/// The explicit hole between the last field and the CRC. Zeroed on write and
/// CHECKED on read, so that a later version can actually use it.
pub const PAD_LEN: usize = OFF_HEADER_CRC32 - OFF_PADDING;

/// The header, once it has been believed.
#[derive(Clone, Copy)]
pub struct Header {{
    pub version: u16,
    pub header_len: u16,
    pub payload_len: u32,
    pub payload_crc32: u32,
    pub document_sha256: [u8; 32],
    pub timer_count: u16,
    pub clock_mode: u8,
    pub channel_count: u8,
    pub memory_pages: u16,
}}

impl Header {{
    /// Where the wasm starts, counting from the top of the slot.
    pub const fn table_end(&self) -> usize {{
        HEADER_LEN + 4 * self.timer_count as usize
    }}
}}

/// The CRC of a header, over bytes 0..60 with the magic field zeroed.
///
/// Every reader of a slot must mask it the same way, including the one reading
/// a slot whose first word is still 0xFFFFFFFF.
pub fn header_crc32(header: &[u8]) -> u32 {{
    let state = crc::feed(crc::begin(), &[0u8; 4]);
    crc::finish(crc::feed(state, &header[OFF_MAGIC + 4..OFF_HEADER_CRC32]))
}}

/// Whether the slot's first word says a payload finished landing.
pub fn has_magic(header: &[u8]) -> bool {{
    header.len() >= MAGIC.len() && header[..MAGIC.len()] == MAGIC
}}

fn u16_at(header: &[u8], at: usize) -> u16 {{
    u16::from_le_bytes([header[at], header[at + 1]])
}}

fn u32_at(header: &[u8], at: usize) -> u32 {{
    u32::from_le_bytes([header[at], header[at + 1], header[at + 2], header[at + 3]])
}}

/// One little-endian u32 out of the timer table.
pub fn timer_period_us(table: &[u8], index: usize) -> u32 {{
    u32_at(table, 4 * index)
}}

/// Reads a header, in the order `payload.parse_payload` reads one.
///
/// `None` covers every structural refusal the loader reports as `E_HEADER`:
/// a CRC that does not match, a version this does not know, a header length
/// that disagrees with this one, a clock mode outside the two that exist, and
/// reserved bytes somebody did not clear. It does NOT cover the magic, which
/// the caller looks at first so that "empty" and "corrupt" stay different
/// answers.
pub fn parse_header(header: &[u8]) -> Option<Header> {{
    if header.len() < HEADER_LEN {{
        return None;
    }}
    if u32_at(header, OFF_HEADER_CRC32) != header_crc32(header) {{
        return None;
    }}
    let parsed = Header {{
        version: u16_at(header, OFF_VERSION),
        header_len: u16_at(header, OFF_HEADER_LEN),
        payload_len: u32_at(header, OFF_PAYLOAD_LEN),
        payload_crc32: u32_at(header, OFF_PAYLOAD_CRC32),
        document_sha256: {{
            let mut out = [0u8; 32];
            out.copy_from_slice(&header[OFF_DOCUMENT_SHA256..OFF_DOCUMENT_SHA256 + 32]);
            out
        }},
        timer_count: u16_at(header, OFF_TIMER_COUNT),
        clock_mode: header[OFF_CLOCK_MODE],
        channel_count: header[OFF_CHANNEL_COUNT],
        memory_pages: u16_at(header, OFF_MEMORY_PAGES),
    }};
    if parsed.version != VERSION || parsed.header_len as usize != HEADER_LEN {{
        return None;
    }}
    if parsed.clock_mode != crate::clock::WALL && parsed.clock_mode != crate::clock::STREAM {{
        return None;
    }}
    if header[OFF_PADDING..OFF_HEADER_CRC32].iter().any(|&b| b != 0) {{
        return None;
    }}
    Some(parsed)
}}
'''


def _clock_rs() -> str:
    """Wall versus stream, and nothing else.

    The stream clock is not implemented here at all, which is the point worth
    reading twice: the frame delimiter fires the timers INSIDE the module,
    because `codegen_wasm` puts that rule in the generated Rust. The host's
    only part in it is calling `push_stream` instead of `push`. A second
    implementation of the rule out here would be a second answer.
    """
    return _HEADER + f'''//! How a payload is clocked.
//!
//! Two modes, and only one of them is code. `stream` makes the frame
//! delimiter the clock, and that rule lives in the MODULE -- `push_stream`
//! fires every timer once per delimiter, in the generated Rust. All this host
//! does for `stream` is call `push_stream` instead of `push`. A copy of the
//! rule out here would be a second answer to a question with one.
//!
//! `wall` is what a deployed node actually does and what cannot be compared
//! against an oracle: the number of timer frames between two received messages
//! is then a fact about how fast the part happened to run. It is implemented
//! here, against whatever microsecond counter the board hands in.

/// The wall clock: periods out of the payload's timer table.
pub const WALL: u8 = {_payload.CLOCK_MODES['wall']};
/// The deterministic clock: the frame delimiter fires every timer.
pub const STREAM: u8 = {_payload.CLOCK_MODES['stream']};

/// How many timers the wall clock can hold. A payload declaring more is
/// refused rather than run with some of its control laws silently dead.
pub const MAX_TIMERS: usize = {MAX_TIMERS};

pub struct Clock {{
    mode: u8,
    count: usize,
    period_us: [u32; MAX_TIMERS],
    due_us: [u64; MAX_TIMERS],
}}

impl Clock {{
    pub const fn new() -> Self {{
        Self {{
            // `stream` is the default because it is the mode a comparison
            // against the oracle needs, and because a part that has just
            // booted has nothing to be late for yet.
            mode: STREAM,
            count: 0,
            period_us: [0; MAX_TIMERS],
            due_us: [0; MAX_TIMERS],
        }}
    }}

    pub fn mode(&self) -> u8 {{
        self.mode
    }}

    pub fn set_mode(&mut self, mode: u8, now_us: u64) {{
        self.mode = mode;
        // Re-arm from now: a clock that had been stopped for a minute would
        // otherwise fire every missed period back to back the moment it was
        // switched on, which looks exactly like a model that went haywire.
        for index in 0..self.count {{
            self.due_us[index] = now_us.wrapping_add(self.period_us[index] as u64);
        }}
    }}

    pub fn stream(&self) -> bool {{
        self.mode == STREAM
    }}

    /// Loads a payload's timer table. `false` if it declares more than fit.
    pub fn arm(&mut self, periods: &[u32], now_us: u64) -> bool {{
        if periods.len() > MAX_TIMERS {{
            return false;
        }}
        self.count = periods.len();
        for (index, &period) in periods.iter().enumerate() {{
            self.period_us[index] = period;
            self.due_us[index] = now_us.wrapping_add(period as u64);
        }}
        true
    }}

    pub fn disarm(&mut self) {{
        self.count = 0;
    }}

    /// The next timer due at `now_us`, or `None`.
    ///
    /// Advances by exactly ONE period rather than from now, so a late tick
    /// does not push the whole schedule back and the model's own count of
    /// elapsed time stays right. Call it in a loop: a tick that is two periods
    /// late is two calls, not one.
    pub fn due(&mut self, now_us: u64) -> Option<usize> {{
        if self.mode != WALL {{
            return None;
        }}
        for index in 0..self.count {{
            if self.period_us[index] == 0 {{
                continue;
            }}
            if now_us.wrapping_sub(self.due_us[index]) as i64 >= 0 {{
                self.due_us[index] =
                    self.due_us[index].wrapping_add(self.period_us[index] as u64);
                return Some(index);
            }}
        }}
        None
    }}
}}

impl Default for Clock {{
    fn default() -> Self {{
        Self::new()
    }}
}}

#[cfg(test)]
mod tests {{
    use super::*;

    #[test]
    fn a_stream_clock_never_reports_a_timer_as_due() {{
        let mut clock = Clock::new();
        assert!(clock.arm(&[1000], 0));
        // The delimiter fires them, inside the module. If this ever returns
        // something the timers fire twice and every comparison against the
        // oracle drifts by a frame per delimiter.
        assert_eq!(clock.due(10_000_000), None);
    }}

    #[test]
    fn a_late_tick_does_not_push_the_schedule_back() {{
        let mut clock = Clock::new();
        clock.set_mode(WALL, 0);
        assert!(clock.arm(&[1000], 0));
        // Two and a half periods late: two ticks are owed, and the third is
        // still due at 3000 rather than at 2500 + 1000.
        assert_eq!(clock.due(2500), Some(0));
        assert_eq!(clock.due(2500), Some(0));
        assert_eq!(clock.due(2500), None);
        assert_eq!(clock.due(3000), Some(0));
    }}

    #[test]
    fn more_timers_than_fit_are_refused_rather_than_truncated(){{
        let mut clock = Clock::new();
        assert!(!clock.arm(&[1000; MAX_TIMERS + 1], 0));
    }}
}}
'''


def _demux_rs() -> str:
    """The rule about which frames are the loader's, on the part's side.

    The lone 0x00 is the case that catches a careless implementation, and it
    has its own test here for that reason: it is an empty frame, it decodes to
    nothing, and it is the stream clock's tick.
    """
    return _HEADER + f'''//! Separating the loader's frames from the model's.
//!
//! Both ends of this link decode every frame far enough to read its first
//! byte. A frame beginning with 0x{_loader.CHANNEL:02X} is the loader's.
//! EVERYTHING ELSE is handed to the module AS ITS RAW ENCODED BYTES -- not
//! decoded and re-encoded, not reassembled, byte for byte as it came off the
//! wire, with the delimiter put back.
//!
//! That is not fussiness. It means the COBS decoder actually running on the
//! part is the PAYLOAD'S OWN, so a bug in the generated framing shows up here
//! instead of being papered over by a host that already decoded the frame.
//!
//! THE CASE THAT CATCHES A CARELESS IMPLEMENTATION IS THE LONE 0x00. It is an
//! empty frame, it decodes to nothing, and it is the stream clock's tick. A
//! demultiplexer that skips empty frames silently stops the model's timers and
//! produces a comparison that fails for a reason nowhere near the bug.

use crate::framing;
use crate::loader::CHANNEL;

/// The longest run of non-zero bytes this will hold before giving up on the
/// frame. One byte over `framing::MAX_ENCODED`, for the delimiter this puts
/// back.
pub const MAX_SEGMENT: usize = framing::MAX_ENCODED + 1;

/// What a completed frame turned out to be.
pub struct Segment {{
    /// Whether the decoded frame begins with the loader's channel index.
    pub loader: bool,
}}

pub struct Demux {{
    raw: [u8; MAX_SEGMENT],
    raw_len: usize,
    ready_len: usize,
    decoded: [u8; framing::MAX_FRAME],
    decoded_len: usize,
    overflowed: bool,
}}

impl Demux {{
    pub const fn new() -> Self {{
        Self {{
            raw: [0; MAX_SEGMENT],
            raw_len: 0,
            ready_len: 0,
            decoded: [0; framing::MAX_FRAME],
            decoded_len: 0,
            overflowed: false,
        }}
    }}

    /// Feeds one byte. `Some` when a frame completed.
    ///
    /// An oversized frame is DROPPED rather than truncated, for the reason the
    /// generated `framing::Decoder` gives: half a message decoded into a
    /// valid-looking struct is worse than no message. The honest limit is that
    /// a model whose frames are longer than `MAX_SEGMENT` never reaches its
    /// own decoder, and nothing here can tell that apart from a quiet link.
    pub fn push(&mut self, byte: u8) -> Option<Segment> {{
        if byte != 0 {{
            if self.raw_len + 1 >= MAX_SEGMENT {{
                self.overflowed = true;
            }} else {{
                self.raw[self.raw_len] = byte;
                self.raw_len += 1;
            }}
            return None;
        }}
        // The delimiter belongs to the frame as far as the module is
        // concerned: what it gets handed is what came off the wire.
        self.raw[self.raw_len] = 0;
        self.ready_len = self.raw_len + 1;
        let segment_len = self.raw_len;
        self.raw_len = 0;
        if self.overflowed {{
            self.overflowed = false;
            self.ready_len = 0;
            return None;
        }}
        self.decoded_len = framing::decode(&self.raw[..segment_len], &mut self.decoded)
            .unwrap_or(0);
        Some(Segment {{
            loader: self.decoded_len >= 2 && self.decoded[0] == CHANNEL,
        }})
    }}

    /// The decoded frame. Meaningful only for the segment just reported.
    pub fn decoded(&self) -> &[u8] {{
        &self.decoded[..self.decoded_len]
    }}

    /// The frame exactly as it arrived, delimiter included.
    pub fn raw(&self) -> &[u8] {{
        &self.raw[..self.ready_len]
    }}
}}

impl Default for Demux {{
    fn default() -> Self {{
        Self::new()
    }}
}}

#[cfg(test)]
mod tests {{
    use super::*;

    fn feed(demux: &mut Demux, bytes: &[u8]) -> Option<(bool, alloc::vec::Vec<u8>, alloc::vec::Vec<u8>)> {{
        let mut out = None;
        for &byte in bytes {{
            if let Some(segment) = demux.push(byte) {{
                out = Some((segment.loader, demux.decoded().to_vec(), demux.raw().to_vec()));
            }}
        }}
        out
    }}

    #[test]
    fn a_lone_zero_is_an_empty_frame_and_reaches_the_module() {{
        let mut demux = Demux::new();
        let (loader, decoded, raw) = feed(&mut demux, &[0x00]).expect("a frame completed");
        assert!(!loader);
        assert!(decoded.is_empty());
        // The tick, byte for byte. If this is ever empty the model's timers
        // stop and the failure appears nowhere near here.
        assert_eq!(raw, alloc::vec![0x00]);
    }}

    #[test]
    fn a_loader_frame_is_recognised_and_decoded() {{
        let mut demux = Demux::new();
        // COBS(0xFF 0x01) with its delimiter.
        let (loader, decoded, _raw) =
            feed(&mut demux, &[0x03, CHANNEL, 0x01, 0x00]).expect("a frame completed");
        assert!(loader);
        assert_eq!(decoded, alloc::vec![CHANNEL, 0x01]);
    }}

    #[test]
    fn a_model_frame_is_handed_over_exactly_as_it_arrived() {{
        let mut demux = Demux::new();
        let wire = [0x03u8, 0x00u8.wrapping_add(2), 0x07, 0x00];
        let (loader, _decoded, raw) = feed(&mut demux, &wire).expect("a frame completed");
        assert!(!loader);
        assert_eq!(raw, wire.to_vec());
    }}

    #[test]
    fn an_oversized_frame_is_dropped_rather_than_truncated() {{
        let mut demux = Demux::new();
        for _ in 0..MAX_SEGMENT + 16 {{
            assert!(demux.push(0x41).is_none());
        }}
        assert!(demux.push(0x00).is_none());
        // And the next frame is clean: the overflow does not poison the state.
        assert!(feed(&mut demux, &[0x03, CHANNEL, 0x01, 0x00]).is_some());
    }}
}}
'''


#: Substituted into the Rust templates below. A plain table rather than an
#: f-string, because the bodies are several hundred lines of Rust braces and
#: doubling every one of them is how a generator grows a typo nobody can see.
def _substitutions() -> dict[str, str]:
    return {
        "CHANNEL": f"0x{_loader.CHANNEL:02X}",
        "PROTOCOL_VERSION": str(_loader.PROTOCOL_VERSION),
        "REPLY_BIT": f"0x{_loader.REPLY_BIT:02X}",
        "CHUNK": str(_loader.CHUNK),
        "MAX_FRAME": str(MAX_FRAME),
        "MAX_MEMORY_PAGES": str(MAX_MEMORY_PAGES),
        "MAX_TIMERS": str(MAX_TIMERS),
        "HEADER_LEN": str(_payload.HEADER_LEN),
        "COMMANDS": "".join(
            f"pub const CMD_{name}: u8 = 0x{value:02X};\n"
            for value, name in sorted(_loader.COMMAND_NAMES.items())
        ),
        "STATUSES": "".join(
            f"/// {_loader.LOADER_ERRORS[value]}\n"
            f"pub const E_{name}: u8 = 0x{value:02X};\n"
            for name, value in sorted(
                ((n[2:], v) for n, v in vars(_loader).items()
                 if n.startswith("E_") and isinstance(v, int)),
                key=lambda pair: pair[1])
        ),
        "WASM_REASONS": "".join(
            f"/// {_loader.WASM_REASONS[value]}\n"
            f"pub const W_{name}: u8 = 0x{value:02X};\n"
            for name, value in sorted(
                ((n[2:], v) for n, v in vars(_loader).items()
                 if n.startswith("W_") and isinstance(v, int)),
                key=lambda pair: pair[1])
        ),
        "PAYLOAD_STATUSES": "".join(
            f"/// The slot is {_loader.PAYLOAD_STATUS[value]}.\n"
            f"pub const P_{_loader.PAYLOAD_STATUS[value].upper()}: u8 = 0x{value:02X};\n"
            for value in sorted(_loader.PAYLOAD_STATUS)
        ),
        "FUEL_PER_RESUME": str(FUEL_PER_RESUME),
        "FUEL_ROUNDS": str(FUEL_ROUNDS),
        "POLL_BYTES": str(POLL_BYTES),
        "LIB_NAME": LIB_NAME,
    }


def _fill(template: str) -> str:
    out = template
    for name, value in _substitutions().items():
        out = out.replace(f"@@{name}@@", value)
    left = re.findall(r"@@([A-Z_]+)@@", out)
    if left:                                      # pragma: no cover - generator bug
        raise HostError(
            f"the template still has unfilled placeholders: {sorted(set(left))}")
    return out


_LOADER_RS = r'''//! The serial loader, as a state machine over two traits.
//!
//! This is the part's half of the protocol `payload_loader.py` documents, and
//! it is written against `Slot` and `Engine` rather than against a flash
//! driver and an interpreter so that ALL of it -- sequencing, alignment, both
//! CRCs and every status code -- runs on a developer's machine under
//! `cargo test --lib`, against a slot backed by a `Vec`.
//!
//! THAT VEC-BACKED SLOT PROGRAMS BY CLEARING BITS, like the NOR cell it stands
//! for. A loader that wrote twice without erasing would work perfectly against
//! a buffer that assigned, and would produce a slot full of bitwise-ANDed
//! garbage on a bench. Here it produces exactly that garbage, END fails the
//! CRC, and the bug is found in a test. An emulator will not catch this: it
//! models the bus, not the cell.
//!
//! WHAT IS DELIBERATELY NOT HERE. No retransmission, no sequence numbers, no
//! windowing: DATA is strictly sequential and a gap is an error, because a
//! loader that recovers from a lost chunk is a loader whose failures are
//! invisible. No partial update: a payload is written whole or not at all.
//!
//! THE ONE PLACE THIS IS NARROWER THAN THE PYTHON. A greeting longer than
//! `OUT_CAPACITY` is truncated, because the reply has to fit one frame and one
//! frame has to fit a buffer chosen at compile time. `VirtualHost` has a heap
//! and does not truncate. Models whose entry actions publish that much do not
//! exist here, and if one ever does the symptom is a short greeting rather
//! than a wedged part.

use alloc::vec::Vec;

use crate::clock::{self, Clock};
use crate::crc;
use crate::framing;
use crate::payload::{self, Header};

/// The channel index the loader owns. Free because a generated `App` numbers
/// its channels densely from zero and ignores the rest.
pub const CHANNEL: u8 = @@CHANNEL@@;
/// Carried by HELLO so a host talking to an older part finds out in one round
/// trip rather than by misreading a field.
pub const PROTOCOL_VERSION: u8 = @@PROTOCOL_VERSION@@;
/// Set in the `cmd` byte of every reply.
pub const REPLY_BIT: u8 = @@REPLY_BIT@@;
/// The largest DATA chunk this part will take, and what BEGIN reports.
pub const CHUNK: usize = @@CHUNK@@;

@@COMMANDS@@
@@STATUSES@@
@@WASM_REASONS@@
@@PAYLOAD_STATUSES@@
/// Pages of linear memory a payload may declare. See the crate docs: a
/// cargo-built module asks for seventeen and fits nowhere.
pub const MAX_MEMORY_PAGES: u16 = @@MAX_MEMORY_PAGES@@;

/// Room for what one ABI call produces, which is also the greeting's room in
/// an END reply: one frame, less the channel byte, the command byte, the
/// status byte and the two-byte length.
pub const OUT_CAPACITY: usize = framing::MAX_FRAME - 5;

/// The flash refused an erase or a program. Reported as `E_FLASH`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct FlashError;

/// The module trapped, or overran its fuel. Reported as `E_TRAP`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Trap;

/// Where a payload lives on this part, and what may be done to it.
///
/// `mapped` is the one method that changes a design rather than a constant.
/// Where the slot is in the CPU's address space the interpreter parses the
/// module straight out of flash and never needs a RAM copy; where it is not,
/// the module is read into the heap first and the payload has to fit there as
/// well as in flash.
pub trait Slot {
    fn offset(&self) -> u32;
    fn size(&self) -> usize;
    fn erase_size(&self) -> usize;
    fn max_payload(&self) -> usize;
    fn memory_mapped(&self) -> bool;

    /// Whether this region is one the loader may erase.
    ///
    /// False when something else on the part claims the same flash -- see
    /// `board`. BEGIN refuses with `E_SLOT_UNSAFE` rather than erasing a
    /// filesystem somebody put there, which is a failure no CRC would catch
    /// and no reply would mention.
    fn safe(&self) -> bool {
        true
    }

    fn erase(&mut self, length: usize) -> Result<(), FlashError>;
    fn program(&mut self, offset: usize, data: &[u8]) -> Result<(), FlashError>;
    fn read(&self, offset: usize, into: &mut [u8]) -> Result<(), FlashError>;

    /// The slot as a slice of the address space, when there is one.
    fn mapped(&self) -> Option<&'static [u8]> {
        None
    }

    /// Bytes that must be erased to make room for `length`.
    ///
    /// Rounded up to a whole erase unit, because that is the only thing flash
    /// can be asked to forget. Erasing only what is needed is worth the
    /// arithmetic: on a 256 KiB slot it is the difference between a deploy
    /// that pauses and one that pauses long enough to look hung.
    fn erase_span(&self, length: usize) -> usize {
        let unit = self.erase_size();
        core::cmp::min(self.size(), length.div_ceil(unit) * unit)
    }
}

/// What a host needs of a wasm runtime, and nothing else.
///
/// The mirror of `payload_loader.PayloadRunner`, plus the two methods a part
/// needs and a Python host does not: an instance has to be able to survive a
/// deploy that fails, and it has to be able to NOT survive one where the slot
/// it was parsed from is about to be erased underneath it.
pub trait Engine {
    /// Parses and instantiates. `Err` carries a `W_*` reason.
    ///
    /// A failure must leave any previously suspended instance untouched: END
    /// puts the old model back when a new one will not run.
    fn instantiate(&mut self, module: &[u8], pages: u16) -> Result<(), u8>;
    fn timers(&mut self) -> u32;
    fn start(&mut self, out: &mut [u8]) -> Result<usize, Trap>;
    fn push(&mut self, byte: u8, stream: bool, out: &mut [u8]) -> Result<usize, Trap>;
    fn tick(&mut self, index: u32, out: &mut [u8]) -> Result<usize, Trap>;

    /// Stops routing to the instance. `keep` is false when the slot is in the
    /// address space and is about to be erased, in which case the instance
    /// cannot outlive the erase and pretending otherwise would run the model
    /// off erased flash.
    fn suspend(&mut self, keep: bool);
    /// Puts a suspended instance back. `true` if there was one.
    fn resume(&mut self) -> bool;
    fn teardown(&mut self);
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum State {
    Idle,
    Receiving,
    Running,
}

/// Reads a span of the slot in aligned pieces, without a buffer for all of it.
///
/// The scratch is `align(4)` and every read is a whole number of words at a
/// word-aligned offset, because one of the two flash drivers behind this trait
/// bounces a misaligned request through a 4 KiB stack buffer and the other
/// refuses it outright. The final read may fetch up to three bytes past
/// `len`; that cannot leave the slot, whose size is a multiple of the erase
/// unit and therefore of four.
fn read_span<S: Slot, F: FnMut(&[u8])>(
    slot: &S,
    from: usize,
    len: usize,
    mut sink: F,
) -> Result<(), FlashError> {
    #[repr(align(4))]
    struct Scratch([u8; 256]);
    let mut scratch = Scratch([0u8; 256]);
    let mut done = 0usize;
    while done < len {
        let want = core::cmp::min(scratch.0.len(), len - done);
        let aligned = (want + 3) & !3;
        slot.read(from + done, &mut scratch.0[..aligned])?;
        sink(&scratch.0[..want]);
        done += want;
    }
    Ok(())
}

/// Builds an instance from what is in the slot, copying the module only when
/// the slot cannot be read through the address space.
fn instantiate_from<S: Slot, E: Engine>(
    slot: &S,
    engine: &mut E,
    head: &Header,
) -> Result<(), u8> {
    let from = head.table_end();
    let len = head.payload_len as usize;
    if let Some(mapped) = slot.mapped() {
        if from + len > mapped.len() {
            return Err(W_MEMORY);
        }
        return engine.instantiate(&mapped[from..from + len], head.memory_pages);
    }
    let mut module: Vec<u8> = Vec::new();
    if module.try_reserve_exact(len).is_err() {
        // Out of heap before the interpreter has even seen the module. Not a
        // parse failure and not a memory-limit failure by the module's own
        // declaration, so it is the unclassified one rather than a guess.
        return Err(W_RUNTIME);
    }
    if read_span(slot, from, len, |part| module.extend_from_slice(part)).is_err() {
        return Err(W_RUNTIME);
    }
    engine.instantiate(&module, head.memory_pages)
}

/// A little-endian cursor. Every reply body in this protocol is a fixed
/// sequence of these, and writing them by index is how an offset goes wrong.
struct Writer<'a> {
    buf: &'a mut [u8],
    at: usize,
}

impl<'a> Writer<'a> {
    fn new(buf: &'a mut [u8]) -> Self {
        Self { buf, at: 0 }
    }

    fn u8(&mut self, value: u8) -> &mut Self {
        self.buf[self.at] = value;
        self.at += 1;
        self
    }

    fn u16(&mut self, value: u16) -> &mut Self {
        self.bytes(&value.to_le_bytes())
    }

    fn u32(&mut self, value: u32) -> &mut Self {
        self.bytes(&value.to_le_bytes())
    }

    fn bytes(&mut self, value: &[u8]) -> &mut Self {
        self.buf[self.at..self.at + value.len()].copy_from_slice(value);
        self.at += value.len();
        self
    }

    fn len(&self) -> usize {
        self.at
    }
}

/// The part, as far as the protocol is concerned.
pub struct Host<S: Slot, E: Engine> {
    slot: Option<S>,
    engine: E,
    chip: &'static str,
    firmware_sha256: [u8; 32],
    state: State,
    clock: Clock,
    expected: u32,
    next_offset: u32,
    suspended: bool,
    now_us: u64,
    body: [u8; framing::MAX_FRAME],
    reply: [u8; framing::MAX_ENCODED],
    out: [u8; OUT_CAPACITY],
}

impl<S: Slot, E: Engine> Host<S, E> {
    pub fn new(
        slot: Option<S>,
        engine: E,
        chip: &'static str,
        firmware_sha256: [u8; 32],
    ) -> Self {
        Self {
            slot,
            engine,
            chip,
            firmware_sha256,
            state: State::Idle,
            clock: Clock::new(),
            expected: 0,
            next_offset: 0,
            suspended: false,
            now_us: 0,
            body: [0; framing::MAX_FRAME],
            reply: [0; framing::MAX_ENCODED],
            out: [0; OUT_CAPACITY],
        }
    }

    pub fn running(&self) -> bool {
        self.state == State::Running
    }

    pub fn clock_mode(&self) -> u8 {
        self.clock.mode()
    }

    /// Instantiates whatever is in the slot, as a reset does.
    ///
    /// Anything that goes wrong leaves the part idle and silent. There is
    /// nowhere to report to at boot: this link is the model's channel, and a
    /// diagnostic on it would be indistinguishable from telemetry. HELLO says
    /// what the slot holds, and RESET says why it will not run.
    pub fn boot(&mut self, now_us: u64, sink: &mut dyn FnMut(&[u8])) {
        self.now_us = now_us;
        if let Ok(produced) = self.launch() {
            if produced > 0 {
                sink(&self.out[..produced]);
            }
        }
    }

    /// One decoded loader frame in, one encoded reply frame out.
    pub fn on_loader_frame(&mut self, decoded: &[u8], now_us: u64) -> &[u8] {
        self.now_us = now_us;
        let cmd = decoded[1];
        let body = &decoded[2..];
        let len = match cmd {
            CMD_HELLO => self.hello(),
            CMD_BEGIN => self.begin(body),
            CMD_DATA => self.data(body),
            CMD_END => self.end(),
            CMD_DIGEST => self.digest(),
            CMD_CLOCK => self.set_clock(body),
            CMD_RESET => self.reset(),
            CMD_STOP => self.stop(),
            CMD_ABORT => self.abort(),
            // A command byte no version of this defines. `E_ARG` rather than a
            // tenth status code: the body was the wrong shape for a command
            // that does not exist, which is the same sentence.
            _ => self.refuse(E_ARG),
        };
        self.body[0] = CHANNEL;
        self.body[1] = cmd | REPLY_BIT;
        let encoded =
            framing::encode(&self.body[..2 + len], &mut self.reply).unwrap_or(0);
        &self.reply[..encoded]
    }

    /// Bytes that are not the loader's, handed to the module as they arrived.
    pub fn to_module(&mut self, raw: &[u8], now_us: u64, sink: &mut dyn FnMut(&[u8])) {
        self.now_us = now_us;
        if self.state != State::Running {
            return;
        }
        let stream = self.clock.stream();
        for &byte in raw {
            match self.engine.push(byte, stream, &mut self.out) {
                Ok(produced) => {
                    if produced > 0 {
                        sink(&self.out[..produced]);
                    }
                }
                Err(Trap) => {
                    // A trap while running is not a reply to anything: there is
                    // no request outstanding. The model stops, and the next
                    // command finds out about it.
                    self.engine.teardown();
                    self.state = State::Idle;
                    self.clock.disarm();
                    break;
                }
            }
        }
    }

    /// Fires every timer the wall clock says is due.
    pub fn poll_clock(&mut self, now_us: u64, sink: &mut dyn FnMut(&[u8])) {
        self.now_us = now_us;
        if self.state != State::Running {
            return;
        }
        while let Some(index) = self.clock.due(now_us) {
            match self.engine.tick(index as u32, &mut self.out) {
                Ok(produced) => {
                    if produced > 0 {
                        sink(&self.out[..produced]);
                    }
                }
                Err(Trap) => {
                    self.engine.teardown();
                    self.state = State::Idle;
                    self.clock.disarm();
                    break;
                }
            }
        }
    }

    // -- the flash ------------------------------------------------------

    /// The header in the slot, if the slot holds a payload this can believe.
    ///
    /// The order is `payload.parse_payload`'s: the magic first, so a slot that
    /// was never written and a transfer that did not finish report EMPTY
    /// rather than CORRUPT. Those are different facts and only one of them is
    /// a reason to worry.
    fn stored(&self) -> Option<Header> {
        let slot = self.slot.as_ref()?;
        let mut header = [0u8; payload::HEADER_LEN];
        slot.read(0, &mut header).ok()?;
        if !payload::has_magic(&header) {
            return None;
        }
        let head = payload::parse_header(&header)?;
        let from = head.table_end();
        let len = head.payload_len as usize;
        if from + len > slot.size() {
            return None;
        }
        let mut state = crc::begin();
        read_span(slot, from, len, |part| state = crc::feed(state, part)).ok()?;
        if crc::finish(state) != head.payload_crc32 {
            return None;
        }
        Some(head)
    }

    fn timer_table(&self, head: &Header, into: &mut [u32]) -> bool {
        let Some(slot) = self.slot.as_ref() else {
            return false;
        };
        let count = head.timer_count as usize;
        if count > into.len() {
            return false;
        }
        let mut table = [0u8; 4 * clock::MAX_TIMERS];
        if count > 0 && slot.read(payload::HEADER_LEN, &mut table[..4 * count]).is_err() {
            return false;
        }
        for (index, slot_us) in into.iter_mut().enumerate().take(count) {
            *slot_us = payload::timer_period_us(&table, index);
        }
        true
    }

    // -- running a payload ----------------------------------------------

    /// Instantiates from the slot and runs `start()`. The body of RESET, and
    /// of the boot path. Leaves the greeting in `self.out`.
    fn launch(&mut self) -> Result<usize, (u8, u8)> {
        if self.slot.is_none() {
            return Err((E_SLOT_UNSAFE, 0));
        }
        if self.state == State::Receiving {
            return Err((E_STATE, 0));
        }
        let Some(head) = self.stored() else {
            return Err((E_NO_PAYLOAD, 0));
        };
        self.instantiate(&head)
    }

    /// The tail shared by RESET and END: instantiate, check `timers()`, arm the
    /// clock and run the entry actions.
    fn instantiate(&mut self, head: &Header) -> Result<usize, (u8, u8)> {
        if head.memory_pages > MAX_MEMORY_PAGES {
            // Refused HERE rather than by the limiter, so the reply names the
            // reason. A cargo-built module asks for seventeen pages because
            // that is the linker's default stack, and no part here has it.
            return Err((E_WASM, W_MEMORY));
        }
        let mut periods = [0u32; clock::MAX_TIMERS];
        if !self.timer_table(head, &mut periods) {
            return Err((E_TIMERS, 0));
        }
        {
            let Some(slot) = self.slot.as_ref() else {
                return Err((E_SLOT_UNSAFE, 0));
            };
            if let Err(reason) = instantiate_from(slot, &mut self.engine, head) {
                return Err((E_WASM, reason));
            }
        }
        if self.engine.timers() != head.timer_count as u32 {
            return Err((E_TIMERS, 0));
        }
        if !self.clock.arm(&periods[..head.timer_count as usize], self.now_us) {
            return Err((E_TIMERS, 0));
        }
        let produced = match self.engine.start(&mut self.out) {
            Ok(produced) => produced,
            Err(Trap) => return Err((E_TRAP, 0)),
        };
        self.suspended = false;
        self.state = State::Running;
        Ok(produced)
    }

    /// Puts the previous payload back after a deploy that did not land.
    fn recover(&mut self) {
        let restored = self.engine.resume();
        self.state = if restored { State::Running } else { State::Idle };
        self.suspended = false;
    }

    // -- the commands ---------------------------------------------------

    fn refuse(&mut self, status: u8) -> usize {
        self.body[2] = status;
        1
    }

    fn refuse_wasm(&mut self, status: u8, reason: u8) -> usize {
        self.body[2] = status;
        if status == E_WASM {
            self.body[3] = reason;
            return 2;
        }
        1
    }

    fn hello(&mut self) -> usize {
        let stored = self.stored();
        let magic_present = self
            .slot
            .as_ref()
            .map(|slot| {
                let mut head = [0u8; 4];
                slot.read(0, &mut head).is_ok() && payload::has_magic(&head)
            })
            .unwrap_or(false);
        let (status, payload_crc, document, timers) = match stored {
            Some(head) => (P_VALID, head.payload_crc32, head.document_sha256, head.timer_count),
            None if magic_present => (P_INVALID, 0, [0u8; 32], 0),
            None => (P_EMPTY, 0, [0u8; 32], 0),
        };
        let (offset, size, max_payload, erase_size) = match self.slot.as_ref() {
            Some(slot) => (
                slot.offset(),
                slot.size() as u32,
                slot.max_payload() as u32,
                slot.erase_size() as u32,
            ),
            None => (0, 0, 0, 0),
        };
        let firmware = self.firmware_sha256;
        let chip = self.chip.as_bytes();
        let mode = self.clock.mode();
        let mut writer = Writer::new(&mut self.body[2..]);
        writer
            .u8(E_OK)
            .u8(PROTOCOL_VERSION)
            .u32(offset)
            .u32(size)
            .u32(max_payload)
            .u32(erase_size)
            .bytes(&firmware)
            .u8(status)
            .u32(payload_crc)
            .bytes(&document)
            .u16(timers)
            .u8(mode)
            .u8(chip.len() as u8)
            .bytes(chip);
        writer.len()
    }

    fn begin(&mut self, body: &[u8]) -> usize {
        // Every property of the slot is read up front and the borrow dropped,
        // so that a refusal below -- which needs `&mut self` to write a reply
        // -- is not fighting a live reference into the same struct.
        let Some((cap, keep, safe)) = self.slot.as_ref().map(|slot| {
            (
                core::cmp::min(slot.size(), slot.max_payload()),
                !slot.memory_mapped(),
                slot.safe(),
            )
        }) else {
            return self.refuse(E_SLOT_UNSAFE);
        };
        if !safe {
            return self.refuse(E_SLOT_UNSAFE);
        }
        if self.state == State::Receiving {
            return self.refuse(E_STATE);
        }
        if body.len() != 4 {
            return self.refuse(E_ARG);
        }
        let size = u32::from_le_bytes([body[0], body[1], body[2], body[3]]);
        if (size as usize) < payload::HEADER_LEN {
            return self.refuse(E_ARG);
        }
        if size as usize > cap {
            return self.refuse(E_TOO_BIG);
        }
        let span = self
            .slot
            .as_ref()
            .map(|slot| slot.erase_span(size as usize))
            .unwrap_or(0);
        // Stop the model. The instance survives only where the slot is NOT in
        // the address space: there the interpreter holds its own copy in RAM
        // and a deploy that fails its CRC can put the old model straight back.
        // Where the slot IS mapped the instance cannot outlive the erase, and
        // keeping it would run the model off erased flash.
        self.engine.suspend(keep);
        self.suspended = keep && self.state == State::Running;
        self.clock.disarm();
        let erased = self
            .slot
            .as_mut()
            .map(|slot| slot.erase(span))
            .unwrap_or(Err(FlashError));
        if erased.is_err() {
            self.recover();
            return self.refuse(E_FLASH);
        }
        self.expected = size;
        self.next_offset = payload::MAGIC.len() as u32;
        self.state = State::Receiving;
        let mut writer = Writer::new(&mut self.body[2..]);
        writer.u8(E_OK).u32(span as u32).u16(CHUNK as u16);
        writer.len()
    }

    fn data(&mut self, body: &[u8]) -> usize {
        if self.state != State::Receiving || self.slot.is_none() {
            return self.refuse(E_STATE);
        }
        if body.len() < 4 {
            return self.refuse(E_ARG);
        }
        let offset = u32::from_le_bytes([body[0], body[1], body[2], body[3]]);
        let chunk = &body[4..];
        if offset % 4 != 0 || chunk.is_empty() {
            return self.refuse(E_ARG);
        }
        if chunk.len() > CHUNK {
            return self.refuse(E_TOO_BIG);
        }
        if offset != self.next_offset {
            return self.refuse(E_STATE);
        }
        // A last chunk is padded up to a word, so the end may sit a few bytes
        // past the declared size; three bytes of slack, never a fourth.
        if offset as usize + chunk.len() > ((self.expected as usize + 3) & !3) {
            return self.refuse(E_TOO_BIG);
        }
        let capacity = self.slot.as_ref().map(|slot| slot.size()).unwrap_or(0);
        if offset as usize + chunk.len() > capacity {
            return self.refuse(E_FLASH);
        }
        let written = self
            .slot
            .as_mut()
            .map(|slot| slot.program(offset as usize, chunk))
            .unwrap_or(Err(FlashError));
        if written.is_err() {
            return self.refuse(E_FLASH);
        }
        self.next_offset = offset + chunk.len() as u32;
        let next = self.next_offset;
        let mut writer = Writer::new(&mut self.body[2..]);
        writer.u8(E_OK).u32(next);
        writer.len()
    }

    fn end(&mut self) -> usize {
        if self.state != State::Receiving || self.slot.is_none() {
            return self.refuse(E_STATE);
        }
        let mut header = [0u8; payload::HEADER_LEN];
        if self
            .slot
            .as_ref()
            .map(|slot| slot.read(0, &mut header))
            .unwrap_or(Err(FlashError))
            .is_err()
        {
            self.recover();
            return self.refuse(E_FLASH);
        }
        // The header is checked WITHOUT the magic, which has not been written
        // yet and will not be until everything below passes.
        let Some(head) = payload::parse_header(&header) else {
            self.recover();
            return self.refuse(E_HEADER);
        };
        let end = head.table_end() + head.payload_len as usize;
        if end > self.next_offset as usize {
            self.recover();
            return self.refuse(E_HEADER);
        }
        let mut state = crc::begin();
        let read = self
            .slot
            .as_ref()
            .map(|slot| {
                read_span(slot, head.table_end(), head.payload_len as usize, |part| {
                    state = crc::feed(state, part)
                })
            })
            .unwrap_or(Err(FlashError));
        if read.is_err() {
            self.recover();
            return self.refuse(E_FLASH);
        }
        if crc::finish(state) != head.payload_crc32 {
            self.recover();
            return self.refuse(E_CRC);
        }

        // Only now: the magic, which is the validity marker and the last thing
        // written. Programmed rather than assigned, like every other write --
        // and read back, because a program that silently did nothing is
        // exactly the failure this whole scheme exists to make visible.
        let magic = payload::MAGIC;
        if self
            .slot
            .as_mut()
            .map(|slot| slot.program(0, &magic))
            .unwrap_or(Err(FlashError))
            .is_err()
        {
            self.recover();
            return self.refuse(E_FLASH);
        }
        let mut check = [0u8; 4];
        if self
            .slot
            .as_ref()
            .map(|slot| slot.read(0, &mut check))
            .unwrap_or(Err(FlashError))
            .is_err()
            || check != magic
        {
            self.recover();
            return self.refuse(E_FLASH);
        }

        match self.instantiate(&head) {
            Ok(produced) => {
                let greeting = core::cmp::min(produced, OUT_CAPACITY);
                let mut staged = [0u8; 2];
                staged.copy_from_slice(&(greeting as u16).to_le_bytes());
                self.body[2] = E_OK;
                self.body[3] = staged[0];
                self.body[4] = staged[1];
                for index in 0..greeting {
                    self.body[5 + index] = self.out[index];
                }
                3 + greeting
            }
            Err((status, reason)) => {
                self.recover();
                self.refuse_wasm(status, reason)
            }
        }
    }

    /// The attestation, computed FROM FLASH rather than from what was sent.
    ///
    /// Split out from the reply so that the slot's borrow ends before the
    /// body is written, which is the difference between this compiling and a
    /// `&self` fighting a `&mut self` three lines apart.
    fn attest(&self) -> Result<(u32, u32, [u8; 32], [u8; 32]), u8> {
        let slot = self.slot.as_ref().ok_or(E_SLOT_UNSAFE)?;
        let mut head = [0u8; 4];
        slot.read(0, &mut head).map_err(|_| E_FLASH)?;
        if !payload::has_magic(&head) {
            return Err(E_NO_PAYLOAD);
        }
        let header = self.stored().ok_or(E_CRC)?;
        let mut hasher = crate::sha256::Sha256::new();
        let mut state = crc::begin();
        read_span(slot, header.table_end(), header.payload_len as usize, |part| {
            state = crc::feed(state, part);
            hasher.update(part);
        })
        .map_err(|_| E_FLASH)?;
        Ok((
            header.payload_len,
            crc::finish(state),
            hasher.finish(),
            header.document_sha256,
        ))
    }

    fn digest(&mut self) -> usize {
        let (length, computed, sha, document) = match self.attest() {
            Ok(values) => values,
            Err(status) => return self.refuse(status),
        };
        let mut writer = Writer::new(&mut self.body[2..]);
        writer
            .u8(E_OK)
            .u32(length)
            .u32(computed)
            .bytes(&sha)
            .bytes(&document);
        writer.len()
    }

    fn set_clock(&mut self, body: &[u8]) -> usize {
        if body.len() != 1 || (body[0] != clock::WALL && body[0] != clock::STREAM) {
            return self.refuse(E_ARG);
        }
        let now = self.now_us;
        self.clock.set_mode(body[0], now);
        self.body[2] = E_OK;
        self.body[3] = body[0];
        2
    }

    fn reset(&mut self) -> usize {
        match self.launch() {
            Ok(produced) => {
                let greeting = core::cmp::min(produced, OUT_CAPACITY);
                self.body[2] = E_OK;
                let length = (greeting as u16).to_le_bytes();
                self.body[3] = length[0];
                self.body[4] = length[1];
                for index in 0..greeting {
                    self.body[5 + index] = self.out[index];
                }
                3 + greeting
            }
            Err((status, reason)) => self.refuse_wasm(status, reason),
        }
    }

    fn stop(&mut self) -> usize {
        if self.state == State::Receiving {
            return self.refuse(E_STATE);
        }
        self.engine.teardown();
        self.clock.disarm();
        self.state = State::Idle;
        self.refuse(E_OK)
    }

    fn abort(&mut self) -> usize {
        if self.state != State::Receiving {
            return self.refuse(E_STATE);
        }
        self.recover();
        self.refuse(E_OK)
    }
}
'''


def _loader_rs() -> str:
    return _HEADER + _fill(_LOADER_RS)


def _sha256_rs() -> str:
    """One name for the digest, so nothing else has to know which crate.

    A cryptographic hash is the one thing in this crate not worth hand-rolling,
    and it is also the one thing whose result a wire vector checks exactly --
    so a wrong implementation would be caught, and there is still no reason to
    write one.
    """
    return _HEADER + '''//! SHA-256, for the DIGEST command.
//!
//! A thin name over a reviewed implementation. The wrapper exists so that
//! `loader.rs` -- which is the file a reader goes to for the protocol -- names
//! a hash rather than a dependency, and so that swapping the implementation is
//! one file rather than a search.

use sha2::{Digest, Sha256 as Inner};

pub struct Sha256(Inner);

impl Sha256 {
    pub fn new() -> Self {
        Self(Inner::new())
    }

    pub fn update(&mut self, data: &[u8]) {
        self.0.update(data);
    }

    pub fn finish(self) -> [u8; 32] {
        let mut out = [0u8; 32];
        out.copy_from_slice(&self.0.finalize());
        out
    }
}

impl Default for Sha256 {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_digest_of_nothing() {
        // The SHA-256 of the empty string, which every implementation agrees
        // on and a wrong wiring of the wrapper would not produce.
        let empty = Sha256::new().finish();
        assert_eq!(
            empty[..4],
            [0xE3, 0xB0, 0xC4, 0x42],
        );
    }
}
'''


def _math_imports_rs() -> str:
    """Every libm name a payload may import, bound to the same function.

    Derived from `expr.FUNCTIONS` rather than listed, for the reason
    `payload._libm_symbols` gives: a hard-coded copy here would be correct
    until the day it was not, and the failure would present as a module that
    imports `env.erff` and a host firmware that has never heard of it.
    """
    lines = []
    for name, fn in sorted(FUNCTIONS.items()):
        if not fn.needs_libm:
            continue
        symbol = fn.rust.partition("libm::")[2].split("(", 1)[0]
        if name == "ldexp":
            # The one signature in the catalogue that is not f32 all the way
            # through: the exponent is an integer, and binding it as a float
            # would produce a module that links and answers wrongly.
            call = "libm::ldexpf(value, exponent as i32)"
            args = "(value, exponent): (f32, f32)"
        elif fn.arity == 2:
            call = f"libm::{symbol}(left, right)"
            args = "(left, right): (f32, f32)"
        else:
            call = f"libm::{symbol}(value)"
            args = "value: f32"
        lines.append(
            f'    imports.define("env", "{symbol}",\n'
            f'        HostFunction::from(|_ctx: FuncContext<\'_>, {args}| Ok({call})));\n'
        )
    return "".join(lines)


_ENGINE_RS = r'''//! The interpreter, behind the four calls a host actually makes.
//!
//! `tinywasm`, and the crate docs say why it is not `wasmi`. What is worth
//! knowing here is the configuration, because every default in it is wrong for
//! a part: the value stacks default to 36k and 32k SLOTS, the call stack to a
//! thousand frames, and the garbage collector to a megabyte before it bothers.
//! On a board that is not a slow configuration, it is a configuration that
//! will not allocate. All of them are overridden below.
//!
//! FUEL, AND WHY IT IS NOT FREE. tinywasm meters only through its resumable
//! execution API, which costs 30-45 KiB of flash over a plain call. It is used
//! anyway: a payload with a `loop br 0` in it would otherwise take the link
//! down with it, and a node that stops answering its loader is a node somebody
//! has to walk to. Fuel is checked every 128 instructions, so the budget
//! overshoots slightly; a call that exhausts every round is reported as a trap,
//! because from the protocol's point of view a model that will not finish and
//! a model that faulted are the same event.
//!
//! LINEAR MEMORY IS CAPPED TWICE, on purpose. The header's `memory_pages` is
//! refused in `loader.rs` before anything is parsed, which is where a good
//! error message can still be produced. The `ResourceLimiter` here is the
//! backstop for a module that grows at runtime, where the only available
//! answer is a trap.
//!
//! WHAT IS NOT CHECKED. `validate` is off, so `parse_bytes` on a malformed
//! module is a memory-safety question rather than a refusal. See the crate
//! docs: that is a decision, and this is the file it applies to.

use tinywasm::engine::{Config, FuelPolicy, StackConfig};
use tinywasm::{
    Engine as TinyEngine, ExecProgress, FuncContext, HostFunction, Imports, Memory,
    ModuleInstance, ResourceLimiter, Store, Trap as TinyTrap,
};

use crate::loader::{Engine, Trap, W_EXPORT, W_IMPORT, W_MEMORY, W_PARSE, W_RUNTIME};

/// Bytes of linear memory a module may hold. One page, and the crate docs
/// explain why that is the constraint rather than a preference.
const MEMORY_LIMIT: usize = @@MAX_MEMORY_PAGES@@ * 64 * 1024;
/// Instructions charged per resume, and how many resumes one call may take.
const FUEL_PER_RESUME: u32 = @@FUEL_PER_RESUME@@;
const FUEL_ROUNDS: u32 = @@FUEL_ROUNDS@@;

struct OnePage;

impl ResourceLimiter for OnePage {
    fn memory_growing(
        &self,
        _current: usize,
        desired: usize,
        _maximum: Option<usize>,
    ) -> core::result::Result<bool, TinyTrap> {
        Ok(desired <= MEMORY_LIMIT)
    }
}

fn configured() -> Config {
    Config::new()
        .with_fuel_policy(FuelPolicy::PerInstruction)
        // Every one of these is an override of a desktop default, and every
        // one is FIXED rather than dynamic. A growing stack makes the heap's
        // ceiling a property of the model rather than of the build, and on a
        // part the only place that shows up is an allocation that fails at
        // three in the morning. Fixed, the peak is measurable before anything
        // is flashed, and a model that wants more gets `ValueStackOverflow` --
        // which the loader reports as a trap, with a status code, to a host
        // that can print it.
        .with_value_stack_32(StackConfig::fixed(1024))
        .with_value_stack_64(StackConfig::fixed(512))
        .with_value_stack_128(StackConfig::fixed(16))
        .with_call_stack(StackConfig::fixed(64))
        .with_resource_limiter(OnePage)
        .with_gc_collection_threshold(64 * 1024)
}

/// Every libm name a payload is allowed to import, and nothing else.
fn math_imports() -> Imports {
    let mut imports = Imports::new();
@@MATH_IMPORTS@@    imports
}

/// One instantiated payload: the store, the instance, and the five entry
/// points the ABI actually has. Looked up once, because a lookup per byte on a
/// 115200-baud link is a lookup per byte too many.
struct Live {
    store: Store,
    memory: Memory,
    out_ptr: usize,
    start: tinywasm::FunctionTyped<(), i32>,
    push: tinywasm::FunctionTyped<i32, i32>,
    push_stream: tinywasm::FunctionTyped<i32, i32>,
    tick: tinywasm::FunctionTyped<i32, i32>,
    timers: i32,
}

enum Call {
    Start,
    Push(i32),
    PushStream(i32),
    Tick(i32),
}

pub struct Interpreter {
    live: Option<Live>,
    suspended: Option<Live>,
}

impl Interpreter {
    pub const fn new() -> Self {
        Self { live: None, suspended: None }
    }

    fn build(module: &[u8]) -> Result<Live, u8> {
        let parsed = tinywasm::parse_bytes(module).map_err(|_| W_PARSE)?;
        let mut store = Store::new(TinyEngine::new(configured()));
        let imports = math_imports();
        let instance = ModuleInstance::instantiate(&mut store, &parsed, Some(&imports))
            .map_err(|error| match error {
                tinywasm::Error::Linker(_) => W_IMPORT,
                tinywasm::Error::Parser(_) => W_PARSE,
                _ => W_RUNTIME,
            })?;
        let memory = instance.memory("memory").map_err(|_| W_MEMORY)?;
        // Every one of the seven, or the payload is not this ABI. All of them
        // RETURN something: typing `start`, `push`, `push_stream` or `tick` as
        // returning nothing is a link error, not a warning.
        let start = instance.func::<(), i32>(&store, "start").map_err(|_| W_EXPORT)?;
        let push = instance.func::<i32, i32>(&store, "push").map_err(|_| W_EXPORT)?;
        let push_stream =
            instance.func::<i32, i32>(&store, "push_stream").map_err(|_| W_EXPORT)?;
        let tick = instance.func::<i32, i32>(&store, "tick").map_err(|_| W_EXPORT)?;
        let timers_fn = instance.func::<(), i32>(&store, "timers").map_err(|_| W_EXPORT)?;
        let out_ptr_fn = instance.func::<(), i32>(&store, "out_ptr").map_err(|_| W_EXPORT)?;
        let _overflowed =
            instance.func::<(), i32>(&store, "overflowed").map_err(|_| W_EXPORT)?;
        let timers = timers_fn.call(&mut store, ()).map_err(|_| W_RUNTIME)?;
        let out_ptr = out_ptr_fn.call(&mut store, ()).map_err(|_| W_RUNTIME)? as usize;
        Ok(Live { store, memory, out_ptr, start, push, push_stream, tick, timers })
    }

    fn invoke(&mut self, call: Call, out: &mut [u8]) -> Result<usize, Trap> {
        let Some(live) = self.live.as_mut() else {
            return Err(Trap);
        };
        let produced = {
            let mut execution = match call {
                Call::Start => live.start.call_resumable(&mut live.store, ()),
                Call::Push(byte) => live.push.call_resumable(&mut live.store, byte),
                Call::PushStream(byte) => {
                    live.push_stream.call_resumable(&mut live.store, byte)
                }
                Call::Tick(index) => live.tick.call_resumable(&mut live.store, index),
            }
            .map_err(|_| Trap)?;
            let mut rounds = 0u32;
            loop {
                match execution.resume_with_fuel(FUEL_PER_RESUME) {
                    Ok(ExecProgress::Completed(produced)) => break produced,
                    Ok(ExecProgress::Suspended) => {
                        rounds += 1;
                        if rounds >= FUEL_ROUNDS {
                            // Out of patience rather than out of instructions.
                            // Reported as a trap because that is what it means
                            // to the protocol: the model did not finish.
                            return Err(Trap);
                        }
                    }
                    Err(_) => return Err(Trap),
                }
            }
        };
        if produced <= 0 {
            return Ok(0);
        }
        let wanted = core::cmp::min(produced as usize, out.len());
        live.memory
            .read(&live.store, live.out_ptr, &mut out[..wanted])
            .map_err(|_| Trap)?;
        Ok(wanted)
    }
}

impl Default for Interpreter {
    fn default() -> Self {
        Self::new()
    }
}

impl Engine for Interpreter {
    fn instantiate(&mut self, module: &[u8], pages: u16) -> Result<(), u8> {
        if pages as usize * 64 * 1024 > MEMORY_LIMIT {
            return Err(W_MEMORY);
        }
        // Built into a local first. A failure must leave whatever was
        // suspended exactly where it was, because END puts the old model back
        // when a new one will not run.
        let built = Self::build(module)?;
        self.live = Some(built);
        self.suspended = None;
        Ok(())
    }

    fn timers(&mut self) -> u32 {
        self.live.as_ref().map(|live| live.timers.max(0) as u32).unwrap_or(0)
    }

    fn start(&mut self, out: &mut [u8]) -> Result<usize, Trap> {
        self.invoke(Call::Start, out)
    }

    fn push(&mut self, byte: u8, stream: bool, out: &mut [u8]) -> Result<usize, Trap> {
        let call = if stream {
            Call::PushStream(byte as i32)
        } else {
            Call::Push(byte as i32)
        };
        self.invoke(call, out)
    }

    fn tick(&mut self, index: u32, out: &mut [u8]) -> Result<usize, Trap> {
        self.invoke(Call::Tick(index as i32), out)
    }

    fn suspend(&mut self, keep: bool) {
        if keep {
            self.suspended = self.live.take();
        } else {
            self.live = None;
            self.suspended = None;
        }
    }

    fn resume(&mut self) -> bool {
        self.live = self.suspended.take();
        self.live.is_some()
    }

    fn teardown(&mut self) {
        self.live = None;
        self.suspended = None;
    }
}
'''


def _engine_rs() -> str:
    filled = _fill(_ENGINE_RS.replace("@@MATH_IMPORTS@@", _math_imports_rs()))
    return _HEADER + filled


# --------------------------------------------------------------------------
# The chip-specific Rust: `board.rs` and `main.rs`, and nothing else
#
# These two files are the only ones allowed to name a vendor, and a test holds
# them to it. Everything above is the same text on every part.
# --------------------------------------------------------------------------

_BOARD_ESP_RS = r'''//! The ESP32-C3's payload slot, and the check that it is safe to erase.
//!
//! THE SLOT IS NOT IN THE ADDRESS SPACE. It sits past the MMU's mapped window,
//! so `esp-storage` reads it into RAM and the interpreter needs a heap copy of
//! the module. That is why `max_payload` is smaller than the slot: the payload
//! has to fit in RAM as well as in flash.
//!
//! WHY THERE IS A PARTITION-TABLE CHECK AT ALL. espflash's default table gives
//! the `factory` partition the rest of the part, which INCLUDES this slot.
//! Nothing complains: the image boots, the loader answers, and the first
//! deploy erases four sectors of somebody's application data. So the host
//! reads the table at boot and refuses BEGIN with `E_SLOT_UNSAFE` if anything
//! claims the same flash. Writing a corrected table is explicitly not this
//! firmware's job -- a part cannot safely rewrite the table it booted from --
//! and the refusal names the problem rather than fixing it.
//!
//! The parser below is pure bytes and is unit-tested on the host. Everything
//! that touches the flash controller is behind `target_os = "none"`, so
//! `cargo test --lib` runs the half that has a wrong answer to get wrong.

/// Where the second-stage bootloader looks for the partition table.
pub const TABLE_OFFSET: u32 = 0x8000;
/// The most the table may occupy: 0xC00 bytes, ninety-five entries.
pub const TABLE_LEN: usize = 0xC00;
/// Every entry is 32 bytes and starts with this, little-endian.
pub const ENTRY_MAGIC: u16 = 0x50AA;
/// The trailing checksum entry, which is not a partition.
pub const MD5_MAGIC: u16 = 0xEBEB;
pub const ENTRY_LEN: usize = 32;

/// Whether the table leaves `[offset, offset + size)` alone.
///
/// A table that cannot be read at all -- no valid first entry -- returns
/// FALSE. That is the conservative answer and the right one: "I could not
/// check" and "it is fine" are different, and only one of them should let a
/// loader erase a quarter of a megabyte.
pub fn table_clear_of(table: &[u8], offset: u32, size: u32) -> bool {
    let mut at = 0usize;
    let mut entries = 0usize;
    while at + ENTRY_LEN <= table.len() {
        let magic = u16::from_le_bytes([table[at], table[at + 1]]);
        if magic == MD5_MAGIC {
            at += ENTRY_LEN;
            continue;
        }
        if magic != ENTRY_MAGIC {
            // The end of the table: erased flash, or padding.
            break;
        }
        entries += 1;
        let start = u32::from_le_bytes([
            table[at + 4], table[at + 5], table[at + 6], table[at + 7],
        ]);
        let length = u32::from_le_bytes([
            table[at + 8], table[at + 9], table[at + 10], table[at + 11],
        ]);
        let end = start.saturating_add(length);
        if start < offset.saturating_add(size) && offset < end {
            return false;
        }
        at += ENTRY_LEN;
    }
    entries > 0
}

#[cfg(target_os = "none")]
mod driver {
    use core::cell::UnsafeCell;

    use embedded_storage::{ReadStorage, Storage};
    use esp_storage::FlashStorage;

    use crate::loader::{FlashError, Slot};

    /// The slot, reached through the flash controller.
    ///
    /// `FlashStorage::new` is NOT a `const fn` and panics if it is called
    /// twice, so there is exactly one of these and `main` makes it.
    pub struct FlashSlot {
        /// `UnsafeCell` because `Slot::read` is `&self` -- reading flash is
        /// logically const -- while the driver's own `read` takes `&mut self`
        /// to talk to the controller. One accessor at a time, one thread, and
        /// the cell is what makes that sound rather than merely true.
        flash: UnsafeCell<FlashStorage<'static>>,
        offset: u32,
        size: usize,
        erase_size: usize,
        max_payload: usize,
        safe: bool,
    }

    impl FlashSlot {
        pub fn new(
            mut flash: FlashStorage<'static>,
            offset: u32,
            size: usize,
            max_payload: usize,
        ) -> Self {
            let mut table = [0u8; super::TABLE_LEN];
            // `ReadStorage::read` rather than `ReadNorFlash::read`: the latter
            // wants a word-aligned offset AND length and answers `NotAligned`
            // otherwise, and this one has neither requirement.
            let safe = flash.read(super::TABLE_OFFSET, &mut table).is_ok()
                && super::table_clear_of(&table, offset, size as u32);
            Self {
                flash: UnsafeCell::new(flash),
                offset,
                size,
                erase_size: FlashStorage::SECTOR_SIZE as usize,
                max_payload,
                safe,
            }
        }
    }

    impl Slot for FlashSlot {
        fn offset(&self) -> u32 {
            self.offset
        }

        fn size(&self) -> usize {
            self.size
        }

        fn erase_size(&self) -> usize {
            self.erase_size
        }

        fn max_payload(&self) -> usize {
            self.max_payload
        }

        fn memory_mapped(&self) -> bool {
            false
        }

        fn safe(&self) -> bool {
            self.safe
        }

        fn erase(&mut self, length: usize) -> Result<(), FlashError> {
            // There is no erase in the blocking `Storage` trait: writing 0xFF
            // over a sector is what puts the cells back, and the driver erases
            // underneath when it has to.
            let span = <Self as Slot>::erase_span(self, length);
            let blank = [0xFFu8; 256];
            let flash = self.flash.get_mut();
            let mut done = 0usize;
            while done < span {
                let want = core::cmp::min(blank.len(), span - done);
                flash
                    .write(self.offset + done as u32, &blank[..want])
                    .map_err(|_| FlashError)?;
                done += want;
            }
            Ok(())
        }

        fn program(&mut self, offset: usize, data: &[u8]) -> Result<(), FlashError> {
            let at = self.offset + offset as u32;
            self.flash
                .get_mut()
                .write(at, data)
                .map_err(|_| FlashError)
        }

        fn read(&self, offset: usize, into: &mut [u8]) -> Result<(), FlashError> {
            // SAFETY: one Host, one thread, and no other reference into the
            // cell is alive while this call runs. See the field's comment.
            let flash = unsafe { &mut *self.flash.get() };
            flash
                .read(self.offset + offset as u32, into)
                .map_err(|_| FlashError)
        }
    }
}

#[cfg(target_os = "none")]
pub use driver::FlashSlot;

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(magic: u16, offset: u32, size: u32) -> [u8; ENTRY_LEN] {
        let mut out = [0u8; ENTRY_LEN];
        out[0..2].copy_from_slice(&magic.to_le_bytes());
        out[4..8].copy_from_slice(&offset.to_le_bytes());
        out[8..12].copy_from_slice(&size.to_le_bytes());
        out
    }

    #[test]
    fn a_table_that_stops_short_of_the_slot_is_clear() {
        let mut table = alloc::vec![0xFFu8; TABLE_LEN];
        table[..ENTRY_LEN].copy_from_slice(&entry(ENTRY_MAGIC, 0x10000, 0x100000));
        assert!(table_clear_of(&table, 0x3C0000, 0x40000));
    }

    #[test]
    fn the_default_table_that_swallows_the_rest_of_the_part_is_not() {
        // This is the real failure: `factory` sized to the end of a 4 MiB
        // part, which covers the slot and would be erased without complaint.
        let mut table = alloc::vec![0xFFu8; TABLE_LEN];
        table[..ENTRY_LEN].copy_from_slice(&entry(ENTRY_MAGIC, 0x10000, 0x3F0000));
        assert!(!table_clear_of(&table, 0x3C0000, 0x40000));
    }

    #[test]
    fn a_table_that_cannot_be_read_is_not_a_table_that_is_fine() {
        assert!(!table_clear_of(&alloc::vec![0xFFu8; TABLE_LEN], 0x3C0000, 0x40000));
    }

    #[test]
    fn the_checksum_entry_is_not_a_partition() {
        let mut table = alloc::vec![0xFFu8; TABLE_LEN];
        table[..ENTRY_LEN].copy_from_slice(&entry(ENTRY_MAGIC, 0x10000, 0x100000));
        table[ENTRY_LEN..2 * ENTRY_LEN]
            .copy_from_slice(&entry(MD5_MAGIC, 0x3C0000, 0x40000));
        assert!(table_clear_of(&table, 0x3C0000, 0x40000));
    }
}
'''


_BOARD_STM32_RS = r'''//! The STM32F407's payload slot: sector 11, and the address it is visible at.
//!
//! THE SLOT IS IN THE ADDRESS SPACE, at 0x@@SLOT_ADDRESS@@. That is the one
//! fact that changes a design rather than a constant: the interpreter parses
//! the module straight out of flash and never needs a RAM copy of it, which on
//! a part with 128 KiB of SRAM is most of the reason a payload fits at all.
//!
//! It also has a cost, and `loader.rs` pays it: the instance CANNOT survive
//! BEGIN. The bytes it was parsed from are about to be erased, and a model
//! left running off erased flash would be a fault at an address nobody can
//! explain. So `suspend(false)` tears it down and a failed deploy leaves the
//! part idle rather than putting the old model back.
//!
//! The slot is exactly one erase unit -- sector 11 is the last of the part's
//! twelve and the only 128 KiB one -- so every erase is the whole slot and
//! `erase_span` has nothing to round.
//!
//! WHAT RENODE DOES NOT MODEL, and therefore what CI cannot check: the flash
//! controller's lock bits and its BSY flag. The programming sequence is the
//! one thing here that only a board can answer for.

/// Where the part's flash begins in the address space.
pub const FLASH_BASE: usize = 0x@@FLASH_BASE@@;
/// The slot, as an offset into flash and as a size.
pub const SLOT_OFFSET: usize = 0x@@SLOT_OFFSET@@;
pub const SLOT_SIZE: usize = @@SLOT_SIZE@@;

/// Where the slot is readable, as a plain address.
pub const fn slot_address() -> usize {
    FLASH_BASE + SLOT_OFFSET
}

/// Whether a span lies inside the slot. Checked rather than assumed: every
/// offset in this protocol arrives over a serial link.
pub const fn within(offset: usize, length: usize) -> bool {
    match offset.checked_add(length) {
        Some(end) => end <= SLOT_SIZE,
        None => false,
    }
}

#[cfg(target_os = "none")]
mod driver {
    use embassy_stm32::flash::{Blocking, Flash};
    use embedded_storage::nor_flash::{NorFlash, ReadNorFlash};

    use crate::loader::{FlashError, Slot};

    /// The slot as the address space sees it.
    ///
    /// Static for the life of the program, which is honest: the flash is
    /// physically there whether or not anything holds a reference, and the
    /// only writer is the loader below.
    pub fn mapped() -> &'static [u8] {
        unsafe { core::slice::from_raw_parts(super::slot_address() as *const u8, super::SLOT_SIZE) }
    }

    pub struct FlashSlot {
        flash: Flash<'static, Blocking>,
        max_payload: usize,
    }

    impl FlashSlot {
        pub fn new(flash: Flash<'static, Blocking>, max_payload: usize) -> Self {
            Self { flash, max_payload }
        }
    }

    impl Slot for FlashSlot {
        fn offset(&self) -> u32 {
            super::SLOT_OFFSET as u32
        }

        fn size(&self) -> usize {
            super::SLOT_SIZE
        }

        fn erase_size(&self) -> usize {
            // One sector, which is the whole slot.
            super::SLOT_SIZE
        }

        fn max_payload(&self) -> usize {
            self.max_payload
        }

        fn memory_mapped(&self) -> bool {
            true
        }

        fn erase(&mut self, _length: usize) -> Result<(), FlashError> {
            let from = super::SLOT_OFFSET as u32;
            NorFlash::erase(&mut self.flash, from, from + super::SLOT_SIZE as u32)
                .map_err(|_| FlashError)
        }

        fn program(&mut self, offset: usize, data: &[u8]) -> Result<(), FlashError> {
            if !super::within(offset, data.len()) {
                return Err(FlashError);
            }
            NorFlash::write(
                &mut self.flash,
                (super::SLOT_OFFSET + offset) as u32,
                data,
            )
            .map_err(|_| FlashError)
        }

        fn read(&self, offset: usize, into: &mut [u8]) -> Result<(), FlashError> {
            if !super::within(offset, into.len()) {
                return Err(FlashError);
            }
            // Straight out of the address space. `ReadNorFlash::read` would
            // work too and would go through the controller for no reason.
            into.copy_from_slice(&mapped()[offset..offset + into.len()]);
            Ok(())
        }

        fn mapped(&self) -> Option<&'static [u8]> {
            Some(mapped())
        }
    }

    /// Named so the unused-import lint does not remove the trait this file
    /// needs only for its `read` bound on some feature combinations.
    #[allow(dead_code)]
    fn _reads(flash: &mut Flash<'static, Blocking>) -> usize {
        ReadNorFlash::capacity(flash)
    }
}

#[cfg(target_os = "none")]
pub use driver::{mapped, FlashSlot};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_slot_is_where_the_chip_table_says_it_is() {
        assert_eq!(slot_address(), FLASH_BASE + SLOT_OFFSET);
    }

    #[test]
    fn a_span_that_runs_off_the_end_is_refused_rather_than_wrapped() {
        assert!(within(0, SLOT_SIZE));
        assert!(!within(1, SLOT_SIZE));
        assert!(!within(usize::MAX, 1));
    }
}
'''


def _board_rs(chip: str) -> str:
    slot = _slot(chip)
    spec = _chip_spec(chip)
    if spec.family == "esp":
        return _HEADER + _BOARD_ESP_RS
    return _HEADER + (
        _BOARD_STM32_RS
        .replace("@@SLOT_ADDRESS@@", f"{0x08000000 + slot.offset:08X}")
        .replace("@@FLASH_BASE@@", "0800_0000")
        .replace("@@SLOT_OFFSET@@", f"{slot.offset:X}")
        .replace("@@SLOT_SIZE@@", f"{slot.size}")
    )


_MAIN_ESP_RS = r'''#![no_std]
#![no_main]

//! The @@CHIP_NAME@@ binary: bytes in, bytes out, an interpreter in between.
//!
//! There is no model here and there is none anywhere else in this crate. What
//! this does is move bytes between @@INTERFACE_DOC@@ and whatever wasm module
//! happens to be in the payload slot, and answer the loader that puts one
//! there. Two boards running two different models run this same image.
//!
//! @@SOCKET_NOTE@@
//!
//! THE HEAP IS THE WHOLE DESIGN CONSTRAINT. The slot is not in the address
//! space, so the module is read into RAM before it is parsed, and tinywasm
//! then holds its own structures on top of that. @@HEAP_KIB@@ KiB is what this
//! reserves; `mbsys` reports what the linker actually produced, which is the
//! number worth believing.

extern crate alloc;

use embedded_io::Write;
use esp_hal::main;
use esp_hal::time::Instant;
use esp_hal::uart::{Config as UartConfig, Uart};
use esp_storage::FlashStorage;

use @@LIB_NAME@@::board::FlashSlot;
use @@LIB_NAME@@::demux::Demux;
use @@LIB_NAME@@::engine::Interpreter;
use @@LIB_NAME@@::loader::Host;

// The application descriptor the second-stage bootloader looks for. It is
// data, not code, and nothing calls it -- so it also has to be kept alive past
// link-time optimisation, which `main` does below.
esp_bootloader_esp_idf::esp_app_desc!();

/// Spin on panic and let the watchdog reset the part. There is nowhere to
/// report to: this link is the model's channel AND the loader's, and writing a
/// backtrace onto it would be indistinguishable from telemetry.
#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

/// Where the payload lives. From the chip table, not from a guess.
const SLOT_OFFSET: u32 = 0x@@SLOT_OFFSET@@;
const SLOT_SIZE: usize = @@SLOT_SIZE@@;
const MAX_PAYLOAD: usize = @@MAX_PAYLOAD@@;
/// The interpreter's heap.
const HEAP_BYTES: usize = @@HEAP_BYTES@@;
/// Bytes drained from the link per pass.
const POLL_BYTES: usize = @@POLL_BYTES@@;

#[main]
fn main() -> ! {
    // LTO drops what nothing reads, and the bootloader reads this from flash
    // rather than from the program, so the program has to pretend to want it.
    core::hint::black_box(&ESP_APP_DESC);

    let peripherals = esp_hal::init(esp_hal::Config::default());
    esp_alloc::heap_allocator!(size: HEAP_BYTES);

@@PORT_SETUP@@
    // `FlashStorage::new` panics if it is called twice, so this is the one
    // place it is called and the slot owns it from here.
    let slot = FlashSlot::new(
        FlashStorage::new(peripherals.FLASH),
        SLOT_OFFSET,
        SLOT_SIZE,
        MAX_PAYLOAD,
    );

    // Thirty-two zero bytes, and the crate docs say why: this part does not
    // hash its own image, and a digest baked in at build time would be a
    // digest of something other than what is running.
    let mut host = Host::new(Some(slot), Interpreter::new(), "@@CHIP@@", [0u8; 32]);
    let mut demux = Demux::new();
    let mut buffer = [0u8; POLL_BYTES];

    let now = Instant::now().duration_since_epoch().as_micros();
    host.boot(now, &mut |bytes| {
        let _ = port.write_all(bytes);
    });

    loop {
@@POLL@@
        for index in 0..read {
            let byte = buffer[index];
            let Some(segment) = demux.push(byte) else {
                continue;
            };
            let now = Instant::now().duration_since_epoch().as_micros();
            // `segment.loader` and not a second look at the first byte: the
            // rule about which frames are the loader's lives in `demux`, and a
            // rule spelled out at two call sites is a rule that drifts.
            if segment.loader {
                let reply = host.on_loader_frame(demux.decoded(), now);
                let _ = port.write_all(reply);
                let _ = port.flush();
            } else {
                // The frame as it arrived, delimiter included. The framing
                // that then runs is the payload's own -- see `demux`.
                let raw = demux.raw();
                host.to_module(raw, now, &mut |bytes| {
                    let _ = port.write_all(bytes);
            let _ = port.flush();
                });
            }
        }
        let now = Instant::now().duration_since_epoch().as_micros();
        host.poll_clock(now, &mut |bytes| {
            let _ = port.write_all(bytes);
            let _ = port.flush();
        });
    }
}
'''


_MAIN_STM32_RS = r'''#![no_std]
#![no_main]

//! The @@CHIP_NAME@@ binary: bytes in, bytes out, an interpreter in between.
//!
//! There is no model here and there is none anywhere else in this crate. What
//! this does is move bytes between @@USART@@ on @@RX@@/@@TX@@ and whatever wasm
//! module happens to be in the payload slot, and answer the loader that puts
//! one there. Two boards running two different models run this same image.
//!
//! **A board plugged in by its own USB socket will not show you this.** These
//! are UART pins; they need a USB-serial bridge wired to them. The firmware
//! will run perfectly and say nothing into the socket you are watching, which
//! reads exactly like a firmware that crashed.
//!
//! NO EXECUTOR, DELIBERATELY. The other generated firmware for this part is
//! async because a model with timers must not stop counting while a blocking
//! read waits for a byte. Here the same requirement is met by an
//! interrupt-fed ring and a poll: `BufferedUart` fills its buffer from the
//! interrupt whether or not anything is waiting, `ReadReady` says whether
//! there is anything in it, and the loop is free to check the clock in
//! between. An executor would add a scheduler and a second stack to a program
//! whose entire shape is "drain the link, run the interpreter, check the
//! clock" -- and the interpreter is not async and would block it anyway.
//!
//! THE HEAP IS THE WHOLE DESIGN CONSTRAINT, and on this part there is no slack
//! in it. @@HEAP_KIB@@ KiB out of @@RAM_KIB@@ KiB of contiguous SRAM, with the
//! rest going to the link's buffers, this program's statics and the stack. The
//! part also has 64 KiB of CCM and it is deliberately not counted: it is not
//! on the AHB bus and the linker script does not put the heap there.

extern crate alloc;

use core::mem::MaybeUninit;

use embassy_stm32::flash::Flash;
use embassy_stm32::usart::{BufferedUart, Config as UartConfig};
use embassy_stm32::{bind_interrupts, peripherals, usart};
use embedded_alloc::LlffHeap as Heap;
use embedded_io::{Read, ReadReady, Write};
use static_cell::StaticCell;

use @@LIB_NAME@@::board::FlashSlot;
use @@LIB_NAME@@::demux::Demux;
use @@LIB_NAME@@::engine::Interpreter;
use @@LIB_NAME@@::loader::Host;

/// Spin on panic and let the watchdog reset the part. There is nowhere to
/// report to: this link is the model's channel AND the loader's.
#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    loop {}
}

#[global_allocator]
static HEAP: Heap = Heap::empty();

bind_interrupts!(struct Irqs {
    @@USART@@ => usart::BufferedInterruptHandler<peripherals::@@USART@@>;
});

/// One frame in each direction, plus room for the host to be a moment late.
/// A DATA frame is about 520 bytes on the wire, and a receive buffer smaller
/// than one would drop bytes while the interpreter was busy.
const BUFFER: usize = 1024;
const MAX_PAYLOAD: usize = @@MAX_PAYLOAD@@;
const HEAP_BYTES: usize = @@HEAP_BYTES@@;
const POLL_BYTES: usize = @@POLL_BYTES@@;

static mut HEAP_MEMORY: [MaybeUninit<u8>; HEAP_BYTES] = [MaybeUninit::uninit(); HEAP_BYTES];

#[cortex_m_rt::entry]
fn main() -> ! {
    let peripherals = embassy_stm32::init(Default::default());
    unsafe {
        HEAP.init(core::ptr::addr_of_mut!(HEAP_MEMORY) as usize, HEAP_BYTES);
    }

    static TX: StaticCell<[u8; BUFFER]> = StaticCell::new();
    static RX: StaticCell<[u8; BUFFER]> = StaticCell::new();
    let uart = BufferedUart::new(
        peripherals.@@USART@@,
        peripherals.@@RX@@,
        peripherals.@@TX@@,
        TX.init([0; BUFFER]),
        RX.init([0; BUFFER]),
        Irqs,
        UartConfig::default(),
    )
    .expect("a UART configuration this part's clocks cannot reach");
    let (mut tx, mut rx) = uart.split();

    let slot = FlashSlot::new(Flash::new_blocking(peripherals.FLASH), MAX_PAYLOAD);

    // Thirty-two zero bytes, and the crate docs say why: this part does not
    // hash its own image, and a digest baked in at build time would be a
    // digest of something other than what is running.
    let mut host = Host::new(Some(slot), Interpreter::new(), "@@CHIP@@", [0u8; 32]);
    let mut demux = Demux::new();
    let mut buffer = [0u8; POLL_BYTES];

    let now = embassy_time::Instant::now().as_micros();
    host.boot(now, &mut |bytes| {
        let _ = tx.write_all(bytes);
    });

    loop {
        let read = if rx.read_ready().unwrap_or(false) {
            rx.read(&mut buffer).unwrap_or(0)
        } else {
            0
        };
        for index in 0..read {
            let byte = buffer[index];
            let Some(segment) = demux.push(byte) else {
                continue;
            };
            let now = embassy_time::Instant::now().as_micros();
            // `segment.loader` and not a second look at the first byte: the
            // rule about which frames are the loader's lives in `demux`, and a
            // rule spelled out at two call sites is a rule that drifts.
            if segment.loader {
                let reply = host.on_loader_frame(demux.decoded(), now);
                let _ = tx.write_all(reply);
            } else {
                let raw = demux.raw();
                host.to_module(raw, now, &mut |bytes| {
                    let _ = tx.write_all(bytes);
                });
            }
        }
        let now = embassy_time::Instant::now().as_micros();
        host.poll_clock(now, &mut |bytes| {
            let _ = tx.write_all(bytes);
        });
    }
}
'''


def _main_rs(chip: str, interface: str) -> str:
    """The binary for one part. Everything above it is the same on both."""
    spec = _chip_spec(chip)
    slot = _slot(chip)
    heap = HEAP_BYTES[chip]
    common = {
        "@@CHIP@@": chip,
        "@@CHIP_NAME@@": spec.name,
        "@@SLOT_OFFSET@@": f"{slot.offset:X}",
        "@@SLOT_SIZE@@": str(slot.size),
        "@@MAX_PAYLOAD@@": str(slot.max_payload),
        "@@HEAP_BYTES@@": str(heap),
        "@@HEAP_KIB@@": str(heap // 1024),
        "@@RAM_KIB@@": str(spec.ram_bytes // 1024),
    }
    if spec.family == "esp":
        if interface == "usb-serial-jtag":
            port_setup = (
                "    let mut port = UsbSerialJtag::new(peripherals.USB_DEVICE);\n")
            # This controller has no buffered read: one byte at a time until
            # it says there is nothing left. `Err` covers both "empty" and a
            # line condition, which is right -- the COBS delimiter
            # resynchronises the next frame either way.
            poll = (
                "        let mut read = 0usize;\n"
                "        while read < buffer.len() {\n"
                "            match port.read_byte() {\n"
                "                Ok(byte) => {\n"
                "                    buffer[read] = byte;\n"
                "                    read += 1;\n"
                "                }\n"
                "                Err(_) => break,\n"
                "            }\n"
                "        }\n")
            interface_doc = "the chip's built-in USB-serial-JTAG controller"
            socket_note = (
                "**Development boards often have two USB sockets.** Use the one\n"
                "//! wired to the chip's own USB pins, not the one behind a\n"
                "//! USB-to-serial bridge. Picking wrong fails in the worst way: the\n"
                "//! board flashes successfully and then says nothing forever.")
        else:
            port_setup = (
                "    let mut port = Uart::new(\n"
                "        peripherals.UART0,\n"
                "        UartConfig::default().with_baudrate(115200),\n"
                "    )\n    .unwrap();\n")
            interface_doc = "UART0 on its default pins"
            poll = "        let read = port.read_buffered(&mut buffer).unwrap_or(0);\n"
            socket_note = (
                "Bytes go over UART0 on its default pins, which needs a USB-serial\n"
                "//! bridge wired to them. A board plugged in by its own USB socket\n"
                "//! will flash and run and then say nothing, because this output does\n"
                "//! not go to that socket.")
        text = _MAIN_ESP_RS
        if interface == "usb-serial-jtag":
            text = text.replace(
                "use esp_hal::uart::{Config as UartConfig, Uart};",
                "use esp_hal::usb_serial_jtag::UsbSerialJtag;")
        common.update({
            "@@PORT_SETUP@@": port_setup,
            "@@POLL@@": poll,
            "@@INTERFACE_DOC@@": interface_doc,
            "@@SOCKET_NOTE@@": socket_note,
        })
    else:
        from model_based.stm32 import DEFAULT_USART

        text = _MAIN_STM32_RS
        common.update({
            "@@USART@@": DEFAULT_USART["peripheral"],
            "@@RX@@": DEFAULT_USART["rx"],
            "@@TX@@": DEFAULT_USART["tx"],
        })
    for key, value in common.items():
        text = text.replace(key, value)
    return _HEADER + _fill(text)


def _cargo_toml(chip: str) -> str:
    """The manifest. Every HAL crate tilde-pinned, like every other one here."""
    spec = _chip_spec(chip)
    if spec.family == "esp":
        from model_based.esp32 import ESP_BOOTLOADER_VERSION, ESP_HAL_VERSION

        feature = spec.hal_feature
        target = (
            "# The HAL and the interpreter are dependencies of the CHIP TARGET only,\n"
            "# so `cargo test --lib` builds the protocol on the host without dragging\n"
            "# in a HAL it cannot use and an interpreter it does not need.\n"
            f"[target.{spec.target}.dependencies]\n"
            f'esp-hal = {{ version = "~{ESP_HAL_VERSION}", '
            f'features = ["{feature}", "unstable"] }}\n'
            f'esp-bootloader-esp-idf = {{ version = "~{ESP_BOOTLOADER_VERSION}", '
            f'features = ["{feature}"] }}\n'
            "# 0.10 rather than 0.9: the older one pins an esp-sync that esp-hal 1.1\n"
            "# has moved past, and two versions of it in one graph means the chip\n"
            "# feature reaches only one. The build script then reports \"expected\n"
            "# exactly one of the following features\", which names neither crate.\n"
            f'esp-alloc = {{ version = "~{ESP_ALLOC_VERSION}", features = ["{feature}"] }}\n'
            f'esp-storage = {{ version = "~{ESP_STORAGE_VERSION}", '
            f'features = ["{feature}"] }}\n'
            f'embedded-storage = "~{EMBEDDED_STORAGE_VERSION}"\n'
            f'embedded-io = "~{EMBEDDED_IO_VERSION}"\n'
            "# `portable-atomic` is NOT declared here, deliberately. This part has no\n"
            "# compare-and-swap, and esp-hal's chip feature already turns on\n"
            "# `portable-atomic/unsafe-assume-single-core`. Adding the crate with its\n"
            "# `critical-section` feature -- which is what a spike without a HAL needs\n"
            "# -- makes portable-atomic refuse to compile at all, because the two\n"
            "# strategies are mutually exclusive and it says so in a `compile_error!`\n"
            "# that names neither this crate nor esp-hal.\n"
            f'tinywasm = {{ version = "{TINYWASM_VERSION}", default-features = false, '
            'features = ["parser", "portable-atomic"] }\n'
            f'libm = "{LIBM_VERSION}"\n'
        )
    else:
        from model_based.stm32 import (
            CORTEX_M_RT_VERSION,
            CORTEX_M_VERSION,
            EMBASSY_STM32_VERSION,
            EMBASSY_TIME_VERSION,
            STATIC_CELL_VERSION,
        )

        part = spec.requires_stm32()
        target = (
            "# The HAL and the interpreter are dependencies of the CHIP TARGET only,\n"
            "# so `cargo test --lib` builds the protocol on the host without dragging\n"
            "# in a HAL it cannot use and an interpreter it does not need.\n"
            f"[target.{spec.target}.dependencies]\n"
            f'embassy-stm32 = {{ version = "~{EMBASSY_STM32_VERSION}", features = ['
            f'"{part.hal_feature}", "time-driver-any", "memory-x"] }}\n'
            "# embassy-time, but NO embassy-executor: this firmware has no tasks. The\n"
            "# time driver is interrupt-driven and works perfectly without one.\n"
            f'embassy-time = "~{EMBASSY_TIME_VERSION}"\n'
            f'cortex-m = {{ version = "~{CORTEX_M_VERSION}", '
            'features = ["critical-section-single-core"] }\n'
            f'cortex-m-rt = "~{CORTEX_M_RT_VERSION}"\n'
            f'static_cell = "~{STATIC_CELL_VERSION}.1"\n'
            f'embedded-alloc = "~{EMBEDDED_ALLOC_VERSION}"\n'
            f'embedded-storage = "~{EMBEDDED_STORAGE_VERSION}"\n'
            f'embedded-io = "~{EMBEDDED_IO_VERSION}"\n'
            "# No `portable-atomic` feature: this core has the atomics tinywasm wants.\n"
            f'tinywasm = {{ version = "{TINYWASM_VERSION}", default-features = false, '
            'features = ["parser"] }\n'
            f'libm = "{LIBM_VERSION}"\n'
        )
    return (
        "# @generated by model-based.\n"
        f'[package]\nname = "{CRATE_NAME}"\nversion = "0.1.0"\nedition = "2021"\n'
        f'rust-version = "1.98"\n\n'
        f'[lib]\nname = "{LIB_NAME}"\npath = "src/lib.rs"\n\n'
        f'[[bin]]\nname = "{BIN_NAME}"\npath = "src/main.rs"\n'
        "# `cargo test --lib` never builds this, which is how one crate carries a\n"
        "# `no_std` binary and a host test suite at the same time.\n"
        "test = false\nbench = false\n\n"
        "[dependencies]\n"
        "# Host AND chip: the protocol's own digest, and the transcendentals a\n"
        "# payload is allowed to import. `no_std`, with default features off.\n"
        f'sha2 = {{ version = "{SHA2_VERSION}", default-features = false }}\n'
        "\n"
        f"{target}"
        "\n"
        "[profile.release]\n"
        "# Size, one codegen unit, and abort on panic. An interpreter is mostly a\n"
        "# dispatch loop, and the optimiser can only see all of it in one unit.\n"
        "# `panic = \"abort\"` is not a preference: unwinding tables in a `no_std`\n"
        "# binary are dead weight measured in tens of kilobytes.\n"
        'opt-level = "z"\nlto = true\ncodegen-units = 1\npanic = "abort"\n'
        "# Kept: they cost nothing in flash and they are the difference between a\n"
        "# fault address and a line number on a part with no console.\n"
        "debug = 2\n"
    )


def _cargo_config(chip: str) -> str:
    spec = _chip_spec(chip)
    if spec.family == "esp":
        link = (
            "# linkall.x comes from esp-hal and places the sections the ROM expects.\n"
            'rustflags = ["-C", "link-arg=-Tlinkall.x"]\n'
            "runner = \"espflash flash --monitor\"\n"
        )
    else:
        link = (
            "# `link.x` comes from cortex-m-rt and places the vector table. WITHOUT\n"
            "# IT THE LINK STILL SUCCEEDS: the linker keeps no `.vector_table`,\n"
            "# garbage-collects the program as unreachable, and produces a valid ELF\n"
            "# that does nothing on the board. `mbsys` asserts a minimum image size\n"
            "# for the same reason; the flag is here for when you build by hand.\n"
            'rustflags = ["-C", "link-arg=--nmagic", "-C", "link-arg=-Tlink.x"]\n'
            f'runner = "probe-rs run --chip {spec.requires_stm32().probe_target}"\n'
        )
    return (
        "# @generated by model-based.\n"
        "# No default target: this crate builds for the chip AND for the host, and a\n"
        "# default would make `cargo test --lib` cross-compile.\n"
        f"[target.{spec.target}]\n{link}"
    )


# --------------------------------------------------------------------------
# The wire vectors, as something Rust can replay
#
# `payload_loader.wire_vectors` records request/reply pairs against a SCRIPT: a
# sequence of parts in particular states, some of whose requests are not
# recorded because they only exist to get the next one into the right state.
# The JSON file keeps the pairs and loses the script, and a Rust side that
# replayed the pairs against a fresh part would fail on the first DATA.
#
# So the script is reconstructed here, once, and the fixture is generated from
# it. That reconstruction is the thing that could silently go stale, and the
# test in `tests/test_wasm_host.py` is what stops it: it replays this script
# against `VirtualHost` -- the same Python implementation the vectors were
# recorded from -- and asserts that what comes back is, name for name and byte
# for byte, the file on disk. If `wire_vectors` grows a case this does not
# know, that test fails in Python before the Rust side is ever built.
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HostSpec:
    """A part in a particular state, as `wire_vectors` sets one up."""

    #: Which chip table entry the part reports, and whether it has a slot.
    chip: str = "esp32c3"
    #: Whether an erase fails. What `esp-storage` returns when one does.
    flash_error: bool = False
    #: What the scripted runner's `timers()` answers.
    timer_count: int = 1
    #: What its `start()` returns.
    greeting: bytes = _loader.VECTOR_GREETING
    #: A `W_*` reason to refuse `instantiate` with, or zero to succeed.
    refuse: int = 0
    #: Whether `start()` traps.
    trap: bool = False


@dataclass(frozen=True, slots=True)
class Step:
    """One request in the script, and what it should produce.

    `host` is set only on the step that starts a new part. `name` is the
    vector's name, or `None` for a request that exists only to get the part
    into the state the next one needs.
    """

    host: HostSpec | None
    request: bytes
    name: str | None


def vector_script() -> list[Step]:
    """Every request `wire_vectors` sends, including the unrecorded ones."""
    blob = _loader._vector_blob()
    chunks = _loader._chunks(blob)
    steps: list[Step] = []

    def go(host: HostSpec | None, request: bytes, name: str | None) -> None:
        steps.append(Step(host, request, name))

    def transfer(host: HostSpec, payload: bytes, name: str) -> None:
        go(host, _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", len(payload))), None)
        for offset, chunk in _loader._chunks(payload):
            go(None, _loader.frame(_loader.CMD_DATA,
                                   struct.pack("<I", offset) + chunk), None)
        go(None, _loader.frame(_loader.CMD_END), name)

    fresh = HostSpec()

    # -- a part with an empty slot ---------------------------------------
    go(fresh, _loader.frame(_loader.CMD_HELLO), "hello-empty")
    go(None, _loader.frame(_loader.CMD_DIGEST), "digest-empty")
    go(None, _loader.frame(_loader.CMD_END), "end-without-begin")
    go(None, _loader.frame(_loader.CMD_ABORT), "abort-idle")
    go(None, _loader.frame(_loader.CMD_STOP), "stop-idle")
    go(None, _loader.frame(_loader.CMD_CLOCK,
                           bytes([_payload.CLOCK_MODES["stream"]])), "clock-stream")
    go(None, _loader.frame(_loader.CMD_CLOCK,
                           bytes([_payload.CLOCK_MODES["wall"]])), "clock-wall")
    go(None, _loader.frame(_loader.CMD_CLOCK, bytes([9])), "clock-unknown")
    go(None, _loader.frame(0x7E), "unknown-command")
    go(None, _loader.frame(_loader.CMD_CLOCK,
                           bytes([_payload.CLOCK_MODES["stream"]])), None)

    # -- a transfer, and the ways one goes wrong -------------------------
    go(None, _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", len(blob))), "begin")
    go(None, _loader.frame(_loader.CMD_DATA,
                           struct.pack("<I", 5) + b"\x00\x00\x00\x00"),
       "data-unaligned")
    go(None, _loader.frame(_loader.CMD_DATA,
                           struct.pack("<I", 64) + b"\x00\x00\x00\x00"),
       "data-out-of-order")
    go(None, _loader.frame(_loader.CMD_DATA,
                           struct.pack("<I", 4) + b"\x5a" * (_loader.CHUNK + 1)),
       "data-too-big")
    for index, (offset, chunk) in enumerate(chunks):
        go(None, _loader.frame(_loader.CMD_DATA,
                               struct.pack("<I", offset) + chunk), f"data-{index}")
    go(None, _loader.frame(_loader.CMD_END), "end")
    go(None, _loader.frame(_loader.CMD_HELLO), "hello-loaded")
    go(None, _loader.frame(_loader.CMD_DIGEST), "digest")
    go(None, _loader.frame(_loader.CMD_RESET), "reset")
    go(None, _loader.frame(_loader.CMD_STOP), "stop")

    # -- refusals that need a part in a particular state -----------------
    go(fresh, _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", 1 << 20)),
       "begin-too-big")
    go(fresh, _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", 8)), "begin-short")
    go(replace(fresh, flash_error=True),
       _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", len(blob))),
       "begin-flash-fault")
    go(replace(fresh, chip="esp32c6"),
       _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", len(blob))),
       "begin-no-slot")

    go(fresh, _loader.frame(_loader.CMD_BEGIN, struct.pack("<I", len(blob))), None)
    go(None, _loader.frame(_loader.CMD_ABORT), "abort")

    bad_payload = bytearray(blob)
    bad_payload[_payload.HEADER_LEN + 8] ^= 0xFF
    transfer(fresh, bytes(bad_payload), "end-payload-crc")

    bad_header = bytearray(blob)
    bad_header[48] ^= 0xFF
    transfer(fresh, bytes(bad_header), "end-header-crc")

    transfer(replace(fresh, timer_count=3, greeting=b""), blob, "end-timers")
    transfer(replace(fresh, refuse=_loader.W_IMPORT), blob, "end-wasm")
    transfer(replace(fresh, trap=True), blob, "end-trap")
    return steps


def replay_script(steps: list[Step]) -> list[dict[str, str]]:
    """Runs the script against `VirtualHost` and returns the vectors it records.

    The check that the reconstruction above is still the script `wire_vectors`
    runs. Nothing generates from this; the test compares it with the file.
    """
    out: list[dict[str, str]] = []
    part: _loader.VirtualHost | None = None
    for step in steps:
        if step.host is not None:
            spec = step.host

            def runner(spec: HostSpec = spec) -> _loader.PayloadRunner:
                return _loader.ScriptedRunner(
                    timer_count=spec.timer_count, greeting=spec.greeting,
                    refuse=spec.refuse, trap=spec.trap)

            part = _loader.VirtualHost(
                chip=spec.chip, runner_factory=runner,
                flash_error=spec.flash_error)
        assert part is not None
        reply = part.feed(step.request)
        if step.name is not None:
            out.append({"name": step.name,
                        "request_hex": step.request.hex(),
                        "reply_hex": reply.hex()})
    return out


def _rust_bytes(data: bytes) -> str:
    """A byte string literal. Every byte escaped, so quoting never arises."""
    return 'b"' + "".join(f"\\x{byte:02x}" for byte in data) + '"'


def _vectors_rs() -> str:
    """The script, the expected replies, and the test that replays them.

    Entirely `#[cfg(test)]`: this is the crate's own check that its protocol is
    the one `payload_loader.py` documents, and none of it ships to a part.
    """
    steps = vector_script()
    expected = {v["name"]: v["reply_hex"] for v in replay_script(steps)}
    rows = []
    for step in steps:
        if step.host is None:
            spec_rs = "None"
        else:
            spec = step.host
            slot = CHIPS[spec.chip].payload_slot
            if slot is None:
                slot_rs = "None"
            else:
                slot_rs = (
                    f"Some(SlotSpec {{ offset: 0x{slot.offset:X}, "
                    f"size: {slot.size}, erase_size: {slot.erase_size}, "
                    f"max_payload: {slot.max_payload}, "
                    f"memory_mapped: {str(slot.memory_mapped).lower()} }})")
            spec_rs = (
                f"Some(Spec {{ chip: {spec.chip!r}, slot: {slot_rs}, "
                f"flash_error: {str(spec.flash_error).lower()}, "
                f"timer_count: {spec.timer_count}, "
                f"greeting: {_rust_bytes(spec.greeting)}, "
                f"refuse: 0x{spec.refuse:02X}, "
                f"trap: {str(spec.trap).lower()} }})").replace("'", '"')
        name = step.name or ""
        reply = bytes.fromhex(expected[step.name]) if step.name else b""
        rows.append(
            "    Step {\n"
            f"        host: {spec_rs},\n"
            f"        request: {_rust_bytes(step.request)},\n"
            f'        name: "{name}",\n'
            f"        reply: {_rust_bytes(reply)},\n"
            "    },\n"
        )
    recorded = sum(1 for step in steps if step.name)
    body = (_VECTORS_RS_HEAD
            .replace("@@ROWS@@", "".join(rows))
            .replace("@@RECORDED@@", str(recorded)))
    return _HEADER + _fill(body)


_VECTORS_RS_HEAD = r'''//! The wire vectors, replayed against this crate's own loader.
//!
//! `tests/vectors/loader_vectors.json` is written by
//! `payload_loader.wire_vectors` and is the only thing standing between two
//! implementations of one protocol and a slow drift nobody notices until a
//! board is on a bench. This file is that file, compiled in: every request, the
//! bytes Python answered it with, and the part-state each one needs.
//!
//! Some steps have no name. Those are the requests that exist only to get a
//! part into the state the next one is about to test -- the BEGIN and the DATA
//! frames in front of an END that is supposed to fail its CRC. They are sent
//! and their replies ignored, because `wire_vectors` did the same.
//!
//! THE SLOT HERE PROGRAMS BY CLEARING BITS. A NOR cell cannot be set by a
//! write, only by an erase, so `program` ANDs. A loader that wrote twice
//! without erasing would work perfectly against a buffer that assigned and
//! would produce garbage on a bench; here it produces exactly that garbage and
//! END fails the CRC.

use alloc::vec;
use alloc::vec::Vec;

use crate::loader::{Engine, FlashError, Host, Slot, Trap};

pub struct SlotSpec {
    pub offset: u32,
    pub size: usize,
    pub erase_size: usize,
    pub max_payload: usize,
    pub memory_mapped: bool,
}

pub struct Spec {
    pub chip: &'static str,
    pub slot: Option<SlotSpec>,
    pub flash_error: bool,
    pub timer_count: u32,
    pub greeting: &'static [u8],
    pub refuse: u8,
    pub trap: bool,
}

pub struct Step {
    pub host: Option<Spec>,
    pub request: &'static [u8],
    /// Empty for a step whose reply `wire_vectors` did not record.
    pub name: &'static str,
    pub reply: &'static [u8],
}

/// How many of the steps below are named vectors.
pub const RECORDED: usize = @@RECORDED@@;

pub static STEPS: &[Step] = &[
@@ROWS@@];

/// A slot backed by a `Vec`, programmed the way a NOR cell is.
struct TestSlot {
    offset: u32,
    erase_size: usize,
    max_payload: usize,
    memory_mapped: bool,
    fail: bool,
    cells: Vec<u8>,
}

impl Slot for TestSlot {
    fn offset(&self) -> u32 {
        self.offset
    }

    fn size(&self) -> usize {
        self.cells.len()
    }

    fn erase_size(&self) -> usize {
        self.erase_size
    }

    fn max_payload(&self) -> usize {
        self.max_payload
    }

    fn memory_mapped(&self) -> bool {
        self.memory_mapped
    }

    fn erase(&mut self, length: usize) -> Result<(), FlashError> {
        if self.fail {
            return Err(FlashError);
        }
        let span = <Self as Slot>::erase_span(self, length);
        for cell in self.cells[..span].iter_mut() {
            *cell = 0xFF;
        }
        Ok(())
    }

    fn program(&mut self, offset: usize, data: &[u8]) -> Result<(), FlashError> {
        if offset + data.len() > self.cells.len() {
            return Err(FlashError);
        }
        for (index, &byte) in data.iter().enumerate() {
            // AND, not assign. This is the whole point of the fake.
            self.cells[offset + index] &= byte;
        }
        Ok(())
    }

    fn read(&self, offset: usize, into: &mut [u8]) -> Result<(), FlashError> {
        if offset + into.len() > self.cells.len() {
            return Err(FlashError);
        }
        into.copy_from_slice(&self.cells[offset..offset + into.len()]);
        Ok(())
    }
}

/// A runner that answers from a script, exactly as `ScriptedRunner` does.
///
/// Not a mock in the pejorative sense: `E_TRAP` and `E_WASM` are reachable no
/// other way short of hand-writing a module that traps, which would test the
/// interpreter rather than the protocol.
struct Scripted {
    timer_count: u32,
    greeting: &'static [u8],
    refuse: u8,
    trap: bool,
    live: bool,
    suspended: bool,
}

impl Engine for Scripted {
    fn instantiate(&mut self, _module: &[u8], _pages: u16) -> Result<(), u8> {
        if self.refuse != 0 {
            return Err(self.refuse);
        }
        self.live = true;
        self.suspended = false;
        Ok(())
    }

    fn timers(&mut self) -> u32 {
        self.timer_count
    }

    fn start(&mut self, out: &mut [u8]) -> Result<usize, Trap> {
        if self.trap {
            return Err(Trap);
        }
        let len = core::cmp::min(self.greeting.len(), out.len());
        out[..len].copy_from_slice(&self.greeting[..len]);
        Ok(len)
    }

    fn push(&mut self, _byte: u8, _stream: bool, _out: &mut [u8]) -> Result<usize, Trap> {
        Ok(0)
    }

    fn tick(&mut self, _index: u32, _out: &mut [u8]) -> Result<usize, Trap> {
        Ok(0)
    }

    fn suspend(&mut self, keep: bool) {
        self.suspended = keep && self.live;
        self.live = false;
    }

    fn resume(&mut self) -> bool {
        self.live = self.suspended;
        self.suspended = false;
        self.live
    }

    fn teardown(&mut self) {
        self.live = false;
        self.suspended = false;
    }
}

fn build(spec: &Spec) -> Host<TestSlot, Scripted> {
    let slot = spec.slot.as_ref().map(|slot| TestSlot {
        offset: slot.offset,
        erase_size: slot.erase_size,
        max_payload: slot.max_payload,
        memory_mapped: slot.memory_mapped,
        fail: spec.flash_error,
        cells: vec![0xFF; slot.size],
    });
    let engine = Scripted {
        timer_count: spec.timer_count,
        greeting: spec.greeting,
        refuse: spec.refuse,
        trap: spec.trap,
        live: false,
        suspended: false,
    };
    // Thirty-two zero bytes, which is what `VirtualHost` reports and what a
    // part reports: neither of them hashes its own image.
    Host::new(slot, engine, spec.chip, [0u8; 32])
}

/// Feeds one frame the way `main` does: decode, look at the first byte, and
/// route. Returns whatever the part put on the wire.
fn feed(host: &mut Host<TestSlot, Scripted>, request: &[u8]) -> Vec<u8> {
    let mut demux = crate::demux::Demux::new();
    let mut out = Vec::new();
    for &byte in request {
        let Some(segment) = demux.push(byte) else {
            continue;
        };
        if segment.loader {
            out.extend_from_slice(host.on_loader_frame(demux.decoded(), 0));
        } else {
            let raw = demux.raw().to_vec();
            host.to_module(&raw, 0, &mut |bytes| out.extend_from_slice(bytes));
        }
    }
    out
}

#[test]
fn every_wire_vector_replays() {
    let mut host: Option<Host<TestSlot, Scripted>> = None;
    let mut checked = 0usize;
    for step in STEPS {
        if let Some(spec) = step.host.as_ref() {
            host = Some(build(spec));
        }
        let part = host.as_mut().expect("the script starts with a part");
        let reply = feed(part, step.request);
        if step.name.is_empty() {
            continue;
        }
        checked += 1;
        assert_eq!(
            reply,
            step.reply.to_vec(),
            "vector {} disagrees: this host answered {:02x?} and the Python one \
             answered {:02x?}",
            step.name,
            reply,
            step.reply,
        );
    }
    // Every vector in the file, not merely every vector that happened to pass.
    assert_eq!(checked, RECORDED);
}
'''


def _lib_rs(chip: str) -> str:
    """The crate root. Which modules exist, and which ones the host can build.

    `engine` is behind `target_os = "none"` rather than a feature, because the
    interpreter is only a dependency of the chip target -- so on a developer's
    machine there is nothing to gate ON, and a feature would be a switch with
    one position.
    """
    _chip_spec(chip)
    return _HEADER + f'''//! The model-independent host firmware.
//!
//! One image, any model. What makes a node running this *this* model's node is
//! a wasm payload in a flash slot, written over the same serial link its
//! telemetry comes out of -- no rebuild, no toolchain, and no reset into a ROM
//! loader. Two boards running two different models are running these same
//! bytes, which is a claim a report can check.
//!
//! WHAT IS IN HERE, and which half of it a part actually runs:
//!
//! | module | |
//! |---|---|
//! | `loader` | the serial protocol, over two traits so all of it tests on a host |
//! | `payload` | the container header, mirroring `payload.py` |
//! | `demux` | which frames are the loader's and which are the model's |
//! | `clock` | wall versus stream |
//! | `framing` | COBS, generated unchanged from the model crates' own |
//! | `crc`, `sha256` | what END and DIGEST check with |
//! | `board` | the flash slot on this part, and whether it is safe to erase |
//! | `engine` | the interpreter. Chip target only |
//!
//! `loader`, `payload`, `demux`, `clock`, `framing`, `crc` and `sha256` name no
//! vendor and build on any machine, which is what lets `cargo test --lib`
//! exercise every status code and replay the wire vectors with no board and no
//! cross-compiler. `board` and `main.rs` are the only files that know what part
//! this is -- THIS ONE DOES NOT, which is why it is the same text whichever
//! part it was generated for.

// `std` under test and nowhere else. The alternative -- a `no_std` test harness
// -- would mean the protocol's own tests could not use `Vec`, and the slot they
// run against is a `Vec` on purpose.
#![cfg_attr(not(test), no_std)]

extern crate alloc;

pub mod board;
pub mod clock;
pub mod crc;
pub mod demux;
pub mod framing;
pub mod loader;
pub mod payload;
pub mod sha256;

// The interpreter is a dependency of the chip target only, so on a host there
// is nothing to compile here and nothing to gate on.
#[cfg(target_os = "none")]
pub mod engine;

#[cfg(test)]
mod vectors;
'''


def _readme(chip: str) -> str:
    spec = _chip_spec(chip)
    slot = _slot(chip)
    heap = HEAP_BYTES[chip]
    install = f"rustup target add {spec.target}"
    flash = (
        f"espflash flash --monitor target/{spec.target}/release/{BIN_NAME}"
        if spec.family == "esp"
        else f"probe-rs download --chip {spec.requires_stm32().probe_target} \\\n"
             f"    target/{spec.target}/release/{BIN_NAME}")
    return f"""# `{CRATE_NAME}` — the model-independent host firmware for {spec.name}

@generated by model-based. Do not edit; regenerate with `mbsys`.

**There is no model in this crate.** That is the point. It is a wasm
interpreter, a serial loader and a flash slot; what makes a board running it
into a node of your system is a payload written into that slot over the same
link its telemetry comes out of. Two boards running two different models run
this same image, byte for byte.

## Build and flash

```sh
{install}
cargo build --release --bin {BIN_NAME} --target {spec.target}
{flash}
```

`cargo build` with no `--target` will fail, and that is not a mistake in the
manifest: the HAL and the interpreter are declared under
`[target.{spec.target}.dependencies]` so that the protocol can be tested on a
developer's machine without them.

## Test it without a board

```sh
cargo test --lib
```

That runs the whole protocol -- sequencing, alignment, both CRCs and every
status code -- against a slot backed by a `Vec` that **programs by clearing
bits**, like the NOR cell it stands for. It also replays
`tests/vectors/loader_vectors.json`: the same requests the Python
implementation was recorded answering, and the same replies. A drift between
the two implementations fails here.

## The slot

| | |
|---|---|
| offset | `0x{slot.offset:06X}` |
| size | {slot.size // 1024} KiB |
| erase unit | {slot.erase_size // 1024} KiB |
| in the address space | {"yes" if slot.memory_mapped else "no"} |
| largest payload | {slot.max_payload // 1024} KiB |
| heap for the interpreter | {heap // 1024} KiB |

{slot.doc}

## Deploying a model into it

The host half of the loader is `model_based.payload_loader.PayloadLoader`:
BEGIN, the chunks, END, and then DIGEST -- which asks the part to attest to
what is actually in its flash rather than to what was sent. There is no
`mbsys` subcommand for it yet; the driver is the API.

## What this does not claim

It does not hash its own image. `HELLO` reports thirty-two zero bytes for the
firmware digest, deliberately: a digest baked in at build time would be a
digest of something other than what is running. The build reports the real ELF
digest, and comparing them is a job for the host.

Linear memory is capped at one 64 KiB page. A module built by `cargo build
--target wasm32-unknown-unknown` declares **seventeen** -- that is the linker's
default wasm stack -- and is refused with `E_WASM(W_MEMORY)`. The emitter this
project deploys from declares one.

The module is parsed with validation off. Payloads come from this project's own
emitter and are checked before they are sent, and the container's CRC covers
what landed in the slot -- but a deliberately malformed module reaching this
interpreter is a memory-safety question, not a refusal.
"""


# --------------------------------------------------------------------------
# Generating, and building
# --------------------------------------------------------------------------


def host_sources(chip: str, *, interface: str | None = None) -> dict[str, str]:
    """The whole host firmware project for one part, as path -> contents.

    Takes no document, and that is the entire claim: generate this twice from
    two different models and the bytes are identical, because there is no model
    in it to differ.
    """
    spec = _chip_spec(chip)
    if interface is None:
        interface = spec.default_interface
    sources = {
        "Cargo.toml": _cargo_toml(chip),
        ".cargo/config.toml": _cargo_config(chip),
        "README.md": _readme(chip),
        "src/lib.rs": _lib_rs(chip),
        "src/crc.rs": _crc_rs(),
        "src/sha256.rs": _sha256_rs(),
        # Verbatim from `codegen_app`, which is where every other crate here
        # gets its framing. Not a copy: the same function.
        "src/framing.rs": generate_framing_rs(MAX_FRAME),
        "src/payload.rs": _payload_rs(),
        "src/clock.rs": _clock_rs(),
        "src/demux.rs": _demux_rs(),
        "src/loader.rs": _loader_rs(),
        "src/engine.rs": _engine_rs(),
        "src/board.rs": _board_rs(chip),
        "src/main.rs": _main_rs(chip, interface),
        "src/vectors.rs": _vectors_rs(),
    }
    return sources


def sources_digest(sources: dict[str, str]) -> str:
    """The digest the build root is keyed on.

    The same function `verify.sources_digest` is, spelled here so this module
    does not import the flasher and the image builder to compute a hash.
    """
    joined = "".join(f"{name}\0{sources[name]}\0" for name in sorted(sources))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def host_root(chip: str, *, interface: str | None = None) -> Path:
    """A stable directory per host firmware, keyed on ITS OWN sources.

    Not on a document, which is the difference between this and every other
    build root here. Under a directory whose name starts with an underscore so
    that `verify.prune_build_roots` -- which drops least-recently-used
    per-model directories -- leaves it alone: there is one of these per part,
    it is expensive to rebuild, and it does not accumulate.
    """
    from model_based.verify import build_roots_dir

    spec = _chip_spec(chip)
    interface = interface or spec.default_interface
    digest = sources_digest(host_sources(chip, interface=interface))
    root = build_roots_dir() / "_host" / f"{chip}-{interface}-{digest[:16]}"
    root.mkdir(parents=True, exist_ok=True)
    os.utime(root, None)
    return root


def host_target(chip: str, *, interface: str | None = None) -> Path:
    """The cargo target directory, INSIDE the build root. One per source tree.

    Not `verify.shared_target`, and not one per part either. Both of those
    were tried and both are wrong, for the same reason and in a way that is
    worth writing down because nothing about it is obvious.

    Cargo decides what is up to date from MTIMES, and `write_host` writes only
    the files that changed -- so a second crate in the same target directory
    finds artefacts NEWER than its own sources and is declared fresh. It is
    the same package name and version, so nothing distinguishes them. What
    comes out is the other crate's binary, silently: the Cortex-M crate's unit
    tests were the ESP crate's, passing, in a directory that had never been
    compiled for it; and the UART build of one part was byte-for-byte the
    USB-serial-JTAG build, digest and all.

    A target directory per source tree makes that impossible. The cost is that
    changing this generator throws away a part's dependency build, which is
    about forty seconds -- so `write_host` drops the superseded directory
    rather than letting them accumulate, and the cache stays warm for as long
    as the generator does not move.
    """
    return host_root(chip, interface=interface) / "target"


def write_host(chip: str, *, interface: str | None = None) -> tuple[Path, dict[str, str]]:
    """Writes the crate into its build root, and drops the superseded one.

    Only the files that changed, because cargo decides what to rebuild from
    mtimes and rewriting an identical file rebuilds the world for nothing.

    The pruning is not tidiness. Each root carries its own cargo target
    directory -- see `host_target` for why it must -- and a target directory
    for one of these parts is a few hundred megabytes. Keeping every digest
    this generator has ever produced would fill a disk, and cargo reports a
    full disk as a compile error, which is the confusing way round.
    """
    spec = _chip_spec(chip)
    interface = interface or spec.default_interface
    sources = host_sources(chip, interface=interface)
    root = host_root(chip, interface=interface)
    for sibling in sorted(root.parent.glob(f"{chip}-{interface}-*")):
        if sibling != root and sibling.is_dir():
            shutil.rmtree(sibling, ignore_errors=True)
    for name, text in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Cargo decides what to rebuild from mtimes, and rewriting an identical
        # file rebuilds the world for nothing.
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    return root, sources


def elf_sections(elf: bytes) -> list[tuple[str, int, int, int]]:
    """Every allocated section, as `(name, type, flags, size)`.

    Parsed rather than shelled out to `size`, for the reason
    `stm32.flat_image` gives about reading ELFs here at all: a build report
    that needs binutils on the path is a build report that is missing on half
    the machines that want it. 32-bit only, which is both targets.
    """
    if elf[:4] != b"\x7fELF":
        raise HostError("not an ELF file")
    if elf[4] != 1:
        raise HostError("a 64-bit ELF; both host firmware targets are 32-bit")
    endian = "<" if elf[5] == 1 else ">"
    shoff, = struct.unpack_from(endian + "I", elf, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from(endian + "HHH", elf, 0x2E)
    strtab_off, strtab_size = struct.unpack_from(
        endian + "II", elf, shoff + shstrndx * shentsize + 0x10)
    strings = elf[strtab_off:strtab_off + strtab_size]
    out: list[tuple[str, int, int, int]] = []
    for index in range(shnum):
        at = shoff + index * shentsize
        name_off, kind, flags = struct.unpack_from(endian + "III", elf, at)
        size, = struct.unpack_from(endian + "I", elf, at + 0x14)
        if not flags & 0x2:                       # SHF_ALLOC: not in the image
            continue
        end = strings.index(b"\0", name_off)
        out.append((strings[name_off:end].decode("ascii"), kind, flags, size))
    return out


#: ELF section types and flags, spelled out so the rollup below reads as what
#: it means rather than as three hexadecimal constants.
_SHT_NOBITS = 8
_SHF_WRITE = 0x1
_SHF_EXECINSTR = 0x4


def _grouped(sections: list[tuple[str, int, int, int]]) -> tuple[int, int, int, int, int]:
    """Sections, rolled up into the five numbers anybody asks for.

    By TYPE AND FLAGS rather than by a list of names. Linkers put things in
    sections this has never heard of -- `.rwtext` and `.rotext_dummy` on the
    ESP parts, `.uninit` on the Cortex-M ones -- and a name-matching rollup
    would quietly drop them out of a total that is supposed to be the whole
    image.

    `reserved` is the one that needs a sentence. A section that occupies no
    file space and is NOT writable is not the program's data: it is the
    linker holding address space, and on one of these two parts that is the
    reserved stack and two alignment placeholders in the flash-mapped window,
    in sections indistinguishable from one another without vendor knowledge
    this deliberately does not have. So it is reported apart from `bss` and
    counted against the part's RAM anyway, which is the conservative reading
    and the only one that cannot flatter a build.
    """
    text = rodata = data = bss = reserved = 0
    for _name, kind, flags, size in sections:
        if kind == _SHT_NOBITS:
            if flags & _SHF_WRITE:
                bss += size
            else:
                reserved += size
        elif flags & _SHF_EXECINSTR:
            text += size
        elif flags & _SHF_WRITE:
            data += size
        else:
            rodata += size
    return text, rodata, data, bss, reserved


def _cargo_host(root: Path, target_dir: Path, *args: str,
                timeout: int = 1800) -> subprocess.CompletedProcess:
    """`verify._cargo`, but with the target directory as an argument.

    Not a copy for its own sake: `_cargo` hard-codes `shared_target()`, and the
    reason this module cannot use that is written on `host_target` above. The
    environment comes from `verify` so the determinism `SOURCE_DATE_EPOCH`
    buys -- a build of identical sources producing an identical binary, which
    is what makes an ELF digest re-derivable -- applies here too.
    """
    from model_based.verify import CARGO, esp_environment

    environment = esp_environment()
    environment["CARGO_TARGET_DIR"] = str(target_dir)
    assert CARGO is not None
    # In the project directory rather than with `--manifest-path`:
    # `.cargo/config.toml` is read from the working directory's ancestors and
    # nowhere else, so `--manifest-path` silently drops the linker-script flag
    # and the failure arrives as an undefined symbol.
    return subprocess.run(
        [CARGO, *args], cwd=root, capture_output=True, text=True,
        timeout=timeout, env=environment,
    )


def build_host(chip: str, *, interface: str | None = None,
               timeout: int = 1800) -> HostBuild:
    """Builds the host firmware for one part, and measures what came out.

    Every refusal below contains the exact phrase **"the host firmware was not
    built"**, and then names the underlying cause. CI greps for the phrase; a
    person needs the cause, and putting them in one sentence is what stops
    somebody having to choose.
    """
    from model_based.verify import CARGO, installed_targets

    spec = _chip_spec(chip)
    if CARGO is None:
        raise HostError(
            "the host firmware was not built: cargo is not on PATH")
    targets = installed_targets()
    if targets and spec.target not in targets:
        raise HostError(
            f"the host firmware was not built: {spec.target} not installed. "
            f"`rustup target add {spec.target}` and try again.")

    root, sources = write_host(chip, interface=interface)
    target_dir = host_target(chip, interface=interface)
    done = _cargo_host(
        root, target_dir, "build", "--release", "--bin", BIN_NAME,
        "--target", spec.target, timeout=timeout,
    )
    if done.returncode != 0:
        raise HostError(
            "the host firmware was not built: cargo exited "
            f"{done.returncode} for {chip}. The crate is in {root}.\n"
            + (done.stderr or done.stdout))

    built = target_dir / spec.target / "release" / BIN_NAME
    if not built.exists():
        raise HostError(
            "the host firmware was not built: cargo reported success and left "
            f"no binary at {built}. That is the shape of a link that kept no "
            f"sections -- check the linker script argument in "
            f".cargo/config.toml.")

    destination = root / "artifacts" / f"{BIN_NAME}-{chip}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(built.read_bytes())
    elf = destination.read_bytes()
    sections = elf_sections(elf)
    text, rodata, data, bss, reserved = _grouped(sections)
    if text == 0:
        raise HostError(
            "the host firmware was not built: the ELF has no executable "
            "sections. The linker kept no vector table, garbage-collected the "
            "program as unreachable, and still succeeded.")

    return HostBuild(
        chip=chip,
        target=spec.target,
        elf=destination,
        text=text,
        rodata=rodata,
        data=data,
        bss=bss,
        reserved=reserved,
        flash=text + rodata + data,
        ram=data + bss + reserved,
        sections=tuple(sorted(
            ((name, size) for name, _k, _f, size in sections if size),
            key=lambda row: -row[1])),
        heap=HEAP_BYTES[chip],
        slot=_slot(chip),
        sources_sha256=sources_digest(sources),
        elf_sha256=hashlib.sha256(elf).hexdigest(),
    )


def fits(build: HostBuild) -> tuple[bool, str]:
    """Whether the image fits below its slot, and RAM below the part's.

    The flash figure is compared against what is available BELOW THE SLOT
    rather than against the part's whole flash, because the slot is the thing
    the firmware must not grow into: an image that overran it would erase
    itself on the first deploy.
    """
    spec = _chip_spec(build.chip)
    room = build.slot.offset - (spec.esp.flash_offset if spec.esp else 0)
    reasons = []
    if build.flash > room:
        reasons.append(
            f"{build.flash} bytes of image and only {room} below the slot at "
            f"0x{build.slot.offset:06X}")
    if build.ram > spec.ram_bytes:
        reasons.append(
            f"{build.ram} bytes of static RAM and the part has {spec.ram_bytes}")
    if reasons:
        return False, "; ".join(reasons)
    return True, (
        f"{build.flash} bytes of image with {room - build.flash} to spare below "
        f"the slot, and {build.ram} of {spec.ram_bytes} bytes of RAM")


def check_host(chip: str, *, interface: str | None = None,
               timeout: int = 900) -> subprocess.CompletedProcess:
    """Runs the generated crate's own unit tests, on this machine.

    The half of the host firmware that needs no board and no cross-compiler:
    the protocol, the container, the framing, both CRCs, every status code and
    the wire vectors. Returned rather than asserted so a caller can put the
    output in a failure message, which is the only form of it anybody wants.
    """
    from model_based.verify import CARGO

    if CARGO is None:
        raise HostError(
            "the host firmware was not built: cargo is not on PATH")
    root, _sources = write_host(chip, interface=interface)
    return _cargo_host(
        root, host_target(chip, interface=interface), "test", "--lib",
        timeout=timeout)
