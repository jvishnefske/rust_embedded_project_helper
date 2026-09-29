"""Writing a payload into a running part, over the link its telemetry uses.

This is a serial loader of this project's own design, and the first question to
answer is why there is one at all when `esp_rom.py` already implements a
perfectly good flasher. Two reasons, and both are structural rather than
matters of taste.

The ESP ROM loader needs the part reset INTO ROM every single time. That is the
right trade for writing a firmware image -- you are replacing the program, so it
was going to restart anyway -- and the wrong one for swapping a model on a node
that is running. Half the value of a wasm payload is that the host firmware, the
HAL and the radio stay up while the model underneath them changes; a protocol
that begins by resetting the part throws that away before the first byte.

And the ROM loader does not exist off the ESP parts. Renode has no ROM to
emulate, an STM32 is flashed over SWD by an external tool, and neither can be
driven from a page. This protocol runs over the UART the model already talks on,
so every substrate this project can reach -- a virtual host in this process, an
emulator, a board on a bench, a browser with a Web Serial port -- speaks the
same one.

THE WIRE. The framing is the one already in use for telemetry:
``COBS(index || payload) || 0x00``, where ``index`` is a dense channel number
and a lone ``0x00`` is the stream clock's tick. Channel indices run ``0..N-1``
and the generated `App` ignores the ones it does not know, so 0xFF was free and
is now the loader's. A loader frame is ``COBS(0xFF || cmd || body) || 0x00``; a
reply sets the high bit of ``cmd`` and puts a status byte first in the body.
Nothing else about the telemetry stream changes, which is the point: no second
port, no escape sequence, no mode switch that can be got wrong.

DEMULTIPLEXING IS THE SUBTLE PART. Both ends decode every frame that arrives and
look at its first byte. A frame beginning with 0xFF is the loader's. EVERYTHING
ELSE is handed to the model AS ITS RAW ENCODED BYTES -- not decoded and
re-encoded, not reassembled, byte for byte as it came off the wire. That matters
because the framing running on the part is then the payload's own: the COBS
decoder being exercised is the one in the generated module, and a bug in it
shows up here rather than being papered over by a host that already decoded the
frame. The case that catches a careless implementation is the LONE ``0x00``: it
is an empty frame, it decodes to nothing, and it is the clock. A demultiplexer
that skips empty frames silently stops the model's timers and produces a
comparison that fails for a reason nowhere near the bug.

WHAT IS DELIBERATELY NOT HERE. No retransmission, no sequence numbers, no
windowing: DATA is strictly sequential and a gap is an error, because a loader
that recovers from a lost chunk is a loader whose failures are invisible, and
the end-to-end CRC at END is a better check than any per-chunk acknowledgement.
No compression, no encryption, no authentication -- see `payload.py` for why the
container carries no signature either. No partial update: a payload is written
whole or not at all.

THE HONEST LIMIT, in the same words `esp_rom.py` uses about itself. Both ends of
this protocol are implemented here, and `VirtualHost` is a Python program rather
than a part. What these tests establish is that two independent implementations
of one documented format agree; what they cannot establish is that the Rust host
firmware agrees with either. `wire_vectors` exists for exactly that gap: it is
the set of request/reply pairs the Rust side replays in its own unit tests, so
the two implementations cannot drift without a test going red on one of them.
"""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from model_based.device import CHIPS, PayloadSlot
from model_based.esp_rom import Link
from model_based.expr import FUNCTIONS, single
from model_based.payload import (
    CLOCK_MODES,
    CLOCK_NAMES,
    HEADER_CRC_OFFSET,
    HEADER_LEN,
    HOST_MATH_IMPORTS,
    MAGIC,
    PAD_OFFSET,
    PayloadError,
    PayloadHeader,
    VERSION as PAYLOAD_VERSION,
    crc32,
    header_crc32,
    parse_payload,
)
from model_based.verify import cobs_decode, cobs_encode

# --------------------------------------------------------------------------
# The wire
# --------------------------------------------------------------------------

#: The channel index the loader owns. Free because the generated `App` numbers
#: its channels densely from zero and ignores the rest; reserved in
#: `payload.MAX_CHANNELS` so a model cannot grow into it.
CHANNEL = 0xFF

#: Bumped when a request or reply body changes shape. HELLO carries it so a
#: host talking to an older part finds out in one round trip rather than by
#: misreading a field.
PROTOCOL_VERSION = 1

#: Set in the ``cmd`` byte of every reply. One bit rather than a separate
#: direction byte, because a frame that is one byte shorter is one byte less
#: for a 115200-baud link to carry a few hundred times per deploy.
REPLY_BIT = 0x80

CMD_HELLO = 0x01
CMD_BEGIN = 0x02
CMD_DATA = 0x03
CMD_END = 0x04
CMD_DIGEST = 0x05
CMD_CLOCK = 0x06
CMD_RESET = 0x07
CMD_STOP = 0x08
CMD_ABORT = 0x09

COMMAND_NAMES = {
    CMD_HELLO: "HELLO", CMD_BEGIN: "BEGIN", CMD_DATA: "DATA", CMD_END: "END",
    CMD_DIGEST: "DIGEST", CMD_CLOCK: "CLOCK", CMD_RESET: "RESET",
    CMD_STOP: "STOP", CMD_ABORT: "ABORT",
}

#: Bytes per DATA frame. Sized so that one frame fits comfortably inside the
#: 1 KiB receive buffer a no_std host firmware can afford to keep on the stack,
#: and so that COBS -- which adds one byte per 254 -- never pushes a frame past
#: it. Bigger would be faster and would mean a heap.
CHUNK = 512

E_OK = 0x00
E_STATE = 0x01
E_ARG = 0x02
E_TOO_BIG = 0x03
E_FLASH = 0x04
E_CRC = 0x05
E_HEADER = 0x06
E_WASM = 0x07
E_TIMERS = 0x08
E_NO_PAYLOAD = 0x09
E_SLOT_UNSAFE = 0x0A
E_TRAP = 0x0B

#: What each status means, in words. The same argument `esp_rom.ROM_ERRORS`
#: makes: without this a failed deploy is "status 6", which tells nobody
#: anything, and 0x06 in particular means the bytes arrived and the header did
#: not survive -- a different problem from a bad link and a different fix.
LOADER_ERRORS = {
    E_OK: "no error",
    E_STATE: "the command does not belong in the state the loader is in "
             "(a DATA out of sequence, or an END with no BEGIN)",
    E_ARG: "the command's body is the wrong size or carries a value outside "
           "its range",
    E_TOO_BIG: "more bytes than the slot, the payload cap or one frame allows",
    E_FLASH: "the flash refused an erase or a write",
    E_CRC: "the payload's CRC over what the flash actually holds does not "
           "match the header",
    E_HEADER: "the header in the slot is not one this host can read: a bad "
              "header CRC, an unknown version, or a length that disagrees "
              "with what arrived",
    E_WASM: "the module would not instantiate; the next byte says why",
    E_TIMERS: "the module's timers() disagrees with the header's timer count, "
              "so the payload was built from a different binding",
    E_NO_PAYLOAD: "the slot is empty: its first word is not MBWP",
    E_SLOT_UNSAFE: "this part has no payload slot, or the requested region is "
                   "not one the loader may erase",
    E_TRAP: "the module trapped while it was running",
}

W_PARSE = 0x01
W_IMPORT = 0x02
W_EXPORT = 0x03
W_MEMORY = 0x04
W_RUNTIME = 0x05

#: The sub-reason byte that follows `E_WASM`. Split out rather than folded into
#: the status table because "the module would not instantiate" has four
#: genuinely different fixes and a single code would send everybody to the
#: wrong one.
WASM_REASONS = {
    W_PARSE: "the bytes are not a module this runtime can compile",
    W_IMPORT: "it imports something the host firmware does not provide",
    W_EXPORT: "it does not export the fixed ABI the host firmware calls",
    W_MEMORY: "it declares no linear memory, or more than the part has",
    W_RUNTIME: "the runtime refused it for a reason it did not classify",
}

P_EMPTY = 0x00
P_VALID = 0x01
P_INVALID = 0x02

#: What HELLO says about the slot. ``invalid`` is distinct from ``empty`` on
#: purpose: a slot whose magic is absent was never finished and is fine to
#: overwrite, and one whose magic is present and whose CRC is not has actually
#: gone wrong and is worth telling somebody about.
PAYLOAD_STATUS = {P_EMPTY: "empty", P_VALID: "valid", P_INVALID: "invalid"}


def frame(cmd: int, body: bytes = b"") -> bytes:
    """One loader frame, ready for the wire."""
    return cobs_encode(bytes([CHANNEL, cmd]) + body)


class LoaderTimeout(RuntimeError):
    """Raised when the part says nothing at all.

    Deliberately NOT a status code. Every value in `LOADER_ERRORS` is
    something a part put on the wire, and the Rust host firmware mirrors that
    table; silence is the absence of a wire, and giving it a number would put
    a code in the table that no implementation can ever send.
    """


class LoaderError(RuntimeError):
    """Raised when the part refuses. Carries the status it refused with."""

    def __init__(self, command: int, status: int, reason: int = 0) -> None:
        name = COMMAND_NAMES.get(command, f"0x{command:02x}")
        text = LOADER_ERRORS.get(status, "unrecognised status code")
        if status == E_WASM:
            text = f"{text}: {WASM_REASONS.get(reason, 'unrecognised reason')}"
        super().__init__(f"{name} was refused (status 0x{status:02x}): {text}")
        #: The numeric status, so a caller can branch on it rather than on
        #: the text -- which is prose and will be reworded.
        self.status = status
        self.reason = reason
        self.command = command


@dataclass(frozen=True, slots=True)
class Reply:
    """One decoded loader reply."""

    cmd: int
    status: int
    body: bytes

    @property
    def ok(self) -> bool:
        return self.status == E_OK

    @property
    def reason(self) -> int:
        """The `E_WASM` sub-reason, or zero when there is not one."""
        return self.body[0] if self.status == E_WASM and self.body else 0


class FrameReader:
    """Separates loader replies from the model's own bytes.

    The one place the demultiplexing rule in this module's docstring is
    written down on the host side. `feed` returns the replies it recognised
    and, as a second value, EVERY OTHER BYTE exactly as it arrived -- frame
    delimiters included, empty frames included. A caller that wants the model's
    stream gets something it could have read straight off the port.

    A partial frame at the end of a read is kept. Serial ports hand over
    whatever happened to be in the buffer, and a reader that assumed read
    boundaries were frame boundaries would work perfectly against a virtual
    device and fail on the first real one.
    """

    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, data: bytes) -> tuple[list[Reply], bytes]:
        self.buffer += data
        replies: list[Reply] = []
        passthrough = bytearray()
        while True:
            try:
                cut = self.buffer.index(0)
            except ValueError:
                break
            segment = bytes(self.buffer[:cut])
            del self.buffer[:cut + 1]
            decoded = cobs_decode(segment) if segment else b""
            if len(decoded) >= 2 and decoded[0] == CHANNEL:
                replies.append(Reply(
                    cmd=decoded[1] & ~REPLY_BIT,
                    status=decoded[2] if len(decoded) > 2 else E_OK,
                    body=decoded[3:],
                ))
                continue
            # Not ours. The raw bytes, with their delimiter put back, because
            # the framing that has to run is the model's own. A lone 0x00 --
            # the stream clock's tick -- lands here as `b"\x00"` and must.
            passthrough += segment + b"\x00"
        return replies, bytes(passthrough)


# --------------------------------------------------------------------------
# What the host side gets back
# --------------------------------------------------------------------------

_HELLO_HEAD = "<BIIII32sBI32sHB"


@dataclass(frozen=True, slots=True)
class HelloReply:
    """Everything a host needs before it decides whether to deploy at all."""

    protocol: int
    chip: str
    slot: PayloadSlot | None
    #: sha256 of the HOST FIRMWARE image running on the part. Model-independent
    #: by design, so two nodes running different models should report the same
    #: one -- which is what makes it worth carrying.
    firmware_sha256: str
    #: ``empty``, ``valid`` or ``invalid``; see `PAYLOAD_STATUS`.
    payload_status: str
    #: The stored payload's CRC and the document it came from. Zero and all
    #: zeroes respectively when the slot is empty.
    payload_crc32: int
    document_sha256: str
    timer_count: int
    clock_mode: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "chip": self.chip,
            "slot_offset": self.slot.offset if self.slot else None,
            "slot_size": self.slot.size if self.slot else 0,
            "max_payload": self.slot.max_payload if self.slot else 0,
            "firmware_sha256": self.firmware_sha256,
            "payload_status": self.payload_status,
            "payload_crc32": self.payload_crc32,
            "document_sha256": self.document_sha256,
            "timer_count": self.timer_count,
            "clock_mode": self.clock_mode,
        }


@dataclass(frozen=True, slots=True)
class DigestReply:
    """What the part computed FROM ITS OWN FLASH. The attestation stage.

    The analogue of `esp_rom`'s `verify-flash`, and the reason a deploy can end
    with a claim rather than a hope: these numbers were not computed from the
    bytes the host sent, they were computed from the bytes the part has.
    """

    payload_len: int
    payload_crc32: int
    payload_sha256: str
    document_sha256: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "payload_len": self.payload_len,
            "payload_crc32": self.payload_crc32,
            "payload_sha256": self.payload_sha256,
            "document_sha256": self.document_sha256,
        }


# --------------------------------------------------------------------------
# The host side of the conversation
# --------------------------------------------------------------------------


class LoaderLink(Link):
    """A `Link` that keeps the loader's traffic to itself.

    Wraps another link and splits what comes back: replies go into a queue
    `PayloadLoader` reads, and everything else is returned from
    `read_available` unchanged. So `verify.exchange` can be handed one of these
    and will see exactly the model's stream, with no idea that a loader is
    sharing the wire -- which is the whole reason the loader has a channel
    index instead of a second port.
    """

    def __init__(self, link: Link) -> None:
        self.link = link
        self.reader = FrameReader()
        self.replies: list[Reply] = []
        self._telemetry = bytearray()

    def pump(self) -> None:
        """Drains the underlying link, sorting what comes out of it."""
        data = self.link.read_available()
        if not data:
            return
        replies, telemetry = self.reader.feed(data)
        self.replies.extend(replies)
        self._telemetry += telemetry

    def write(self, data: bytes) -> None:
        self.link.write(data)

    def read_available(self) -> bytes:
        self.pump()
        out = bytes(self._telemetry)
        self._telemetry.clear()
        return out

    def reset(self, into_bootloader: bool = False) -> None:
        # There is no bootloader in this protocol: the part is running the host
        # firmware the whole time, which is the point of it.
        self.link.reset(into_bootloader)

    def close(self) -> None:
        self.link.close()


class PayloadLoader:
    """The host half of the conversation, and the shape the editor mirrors.

    Written the same way as `esp_rom.Flasher` and for the same reason: there
    will be a JavaScript copy of this driving a Web Serial port, and the pair
    only stays honest if the two can be read side by side.
    """

    def __init__(self, link: Link, timeout: float = 3.0) -> None:
        #: Always a `LoaderLink`, so telemetry that arrives mid-deploy is kept
        #: rather than dropped on the floor by the reply poll below.
        self.link = link if isinstance(link, LoaderLink) else LoaderLink(link)
        self.timeout = timeout
        #: What a command that erases or programs flash gets instead. Ten
        #: times the ordinary patience, because erasing a quarter of a
        #: megabyte takes seconds on a real part and a host that gave up on it
        #: would abort a deploy that was working. Scaled from `timeout` rather
        #: than written as a constant, so a caller that turns the patience
        #: down -- a test, or an editor with a progress bar to keep moving --
        #: turns all of it down.
        self.slow = timeout * 10
        #: What `start()` said the last time a payload was instantiated.
        self.greeting = b""

    # -- one round trip ---------------------------------------------------

    def request(self, cmd: int, body: bytes = b"", timeout: float | None = None,
                check: bool = True) -> Reply:
        self.link.replies.clear()
        self.link.write(frame(cmd, body))
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            self.link.pump()
            for reply in self.link.replies:
                if reply.cmd != cmd:
                    continue
                self.link.replies.remove(reply)
                if check and not reply.ok:
                    raise LoaderError(cmd, reply.status, reply.reason)
                return reply
            if time.monotonic() >= deadline:
                break
            time.sleep(0.002)
        raise LoaderTimeout(
            f"no answer to {COMMAND_NAMES.get(cmd, hex(cmd))} in "
            f"{self.timeout if timeout is None else timeout:g}s. The part is "
            f"either not running the host firmware, or not listening on this "
            f"interface.")

    # -- the commands -----------------------------------------------------

    def hello(self, timeout: float | None = None) -> HelloReply:
        """Ask the part what it is, what it holds, and what it is running.

        ``timeout`` overrides the default, for a part that is up but slow.
        It is NOT the way to wait for a part that is still booting -- see
        `wait_until_ready`, and the paragraph in it about why a longer timeout
        cannot do that job.
        """
        reply = self.request(CMD_HELLO, timeout=timeout)
        (protocol, offset, size, max_payload, erase_size, firmware,
         status, crc, document, timers, clock) = struct.unpack_from(
            _HELLO_HEAD, reply.body, 0)
        at = struct.calcsize(_HELLO_HEAD)
        chip = reply.body[at + 1:at + 1 + reply.body[at]].decode("ascii", "replace")
        slot = None
        if size:
            slot = PayloadSlot(
                offset=offset, size=size, erase_size=erase_size,
                memory_mapped=False, max_payload=max_payload,
                doc="as reported by the part")
        return HelloReply(
            protocol=protocol,
            chip=chip,
            slot=slot,
            firmware_sha256=firmware.hex(),
            payload_status=PAYLOAD_STATUS.get(status, "unknown"),
            payload_crc32=crc,
            document_sha256=document.hex(),
            timer_count=timers,
            clock_mode=CLOCK_NAMES.get(clock, "unknown"),
        )

    def wait_until_ready(self, patience: float = 30.0,
                         interval: float = 0.5) -> HelloReply:
        """Wait for a part to come up, by ASKING repeatedly rather than waiting.

        The distinction is the whole reason this exists, and it is not
        pedantry: a longer `hello(timeout=...)` cannot do this job. This
        protocol has no retransmission and the wire has no buffering, so a
        HELLO written while the part is still booting is simply gone. Waiting
        thirty seconds for an answer to a frame nobody received produces a
        timeout thirty seconds later and a caller who concludes, wrongly, that
        the part is not running the host firmware. Measured, not reasoned
        about: against an emulated F407 straight after `machine Reset`, one
        HELLO with a 30 s timeout fails and a re-sent HELLO answers at once.

        When a part IS slow to answer rather than absent -- which is the
        ordinary case after a reset, because a host that boots with a payload
        in its slot re-parses and re-instantiates it before it answers
        anything -- each individual attempt still needs to be given time, so
        `interval` is a per-attempt timeout and not a sleep.

        Raises `LoaderTimeout` if `patience` runs out, with the same message
        `hello` would have given, because by then it is the right diagnosis.
        """
        deadline = time.monotonic() + patience
        while True:
            try:
                return self.hello(timeout=interval)
            except LoaderTimeout:
                if time.monotonic() >= deadline:
                    raise LoaderTimeout(
                        f"no answer to HELLO in {patience:g}s, asking every "
                        f"{interval:g}s. The part is either not running the "
                        f"host firmware, or not listening on this interface."
                    ) from None

    def begin(self, size: int) -> None:
        self.request(CMD_BEGIN, struct.pack("<I", size), timeout=self.slow)

    def data(self, offset: int, chunk: bytes) -> None:
        self.request(CMD_DATA, struct.pack("<I", offset) + chunk, timeout=self.slow)

    def end(self) -> bytes:
        reply = self.request(CMD_END, timeout=self.slow)
        (length,) = struct.unpack_from("<H", reply.body, 0)
        self.greeting = reply.body[2:2 + length]
        return self.greeting

    def digest(self) -> DigestReply:
        reply = self.request(CMD_DIGEST, timeout=self.slow)
        length, crc = struct.unpack_from("<II", reply.body, 0)
        return DigestReply(
            payload_len=length,
            payload_crc32=crc,
            payload_sha256=reply.body[8:40].hex(),
            document_sha256=reply.body[40:72].hex(),
        )

    def set_clock(self, mode: str) -> None:
        if mode not in CLOCK_MODES:
            raise ValueError(
                f"unknown clock mode {mode!r}; known: "
                f"{', '.join(sorted(CLOCK_MODES))}")
        self.request(CMD_CLOCK, bytes([CLOCK_MODES[mode]]))

    def reset(self) -> bytes:
        reply = self.request(CMD_RESET, timeout=self.slow)
        (length,) = struct.unpack_from("<H", reply.body, 0)
        self.greeting = reply.body[2:2 + length]
        return self.greeting

    def stop(self) -> None:
        self.request(CMD_STOP)

    def abort(self) -> None:
        self.request(CMD_ABORT)

    # -- the whole transfer ----------------------------------------------

    def write(self, blob: bytes, *, progress: Callable[[float], None] | None = None) -> None:
        """BEGIN, then every chunk, then END.

        The first four bytes -- the magic -- are NEVER SENT. The part writes
        them itself, out of its own constant, once END has checked the CRC of
        what actually landed. So there is no moment at which a slot holds a
        valid-looking magic and an unchecked payload, and an interrupted
        transfer reads back as an empty slot rather than as a payload that
        traps. See `payload.py` for the whole argument.

        Chunks are padded to a multiple of four with 0xFF, because a NOR flash
        is programmed a word at a time and 0xFF is what an erased byte already
        holds -- so the padding writes nothing and the readback CRC, which
        covers exactly `payload_len` bytes, does not see it.
        """
        self.begin(len(blob))
        offset = len(MAGIC)
        while offset < len(blob):
            chunk = blob[offset:offset + CHUNK]
            if len(chunk) % 4:
                chunk += b"\xff" * (4 - len(chunk) % 4)
            self.data(offset, chunk)
            offset += len(chunk)
            if progress is not None:
                progress(min(1.0, (offset - len(MAGIC)) / max(1, len(blob) - len(MAGIC))))
        self.greeting = self.end()

    def deploy(self, blob: bytes, *, clock: str = "stream",
               progress: Callable[[float], None] | None = None) -> DigestReply:
        """Write it, then ask the part what it has -- and return that answer.

        The digest is not optional and not a debug aid. Without it a deploy
        ends with the host asserting that the bytes it sent are the bytes that
        landed, which is the claim `verify.py` exists to stop anybody making.
        """
        self.set_clock(clock)
        self.write(blob, progress=progress)
        return self.digest()


# --------------------------------------------------------------------------
# Running the payload
# --------------------------------------------------------------------------


class PayloadTrap(RuntimeError):
    """The module trapped. Reported as `E_TRAP`."""


class PayloadRefused(RuntimeError):
    """The module would not instantiate. Carries an `E_WASM` sub-reason."""

    def __init__(self, reason: int, detail: str = "") -> None:
        super().__init__(
            f"{WASM_REASONS.get(reason, 'unrecognised reason')}"
            + (f": {detail}" if detail else ""))
        self.reason = reason


class PayloadRunner:
    """What a host needs of a wasm runtime, and nothing else.

    Four methods, because that is the whole of the fixed ABI a host firmware
    actually calls. It is an interface rather than a direct dependency on
    `wasmtime` so that `VirtualHost` can be driven with a scripted runner --
    which is what lets the protocol tests, and the wire vectors, run on a bare
    interpreter with nothing installed. A protocol whose test suite needs a
    wasm runtime to check its own error codes is a protocol whose error codes
    stop being checked.
    """

    def instantiate(self, module: bytes) -> None:
        raise NotImplementedError

    def timers(self) -> int:
        raise NotImplementedError

    def start(self) -> bytes:
        raise NotImplementedError

    def push(self, byte: int, stream: bool = True) -> bytes:
        raise NotImplementedError


class WasmtimeRunner(PayloadRunner):
    """The real thing: the payload, in a wasm runtime, over the fixed ABI.

    The same five lines of driver as `equivalence.drive_wasm` and the three in
    `editor.html`, which is the point -- the ABI is small enough that every
    host of it is short, and short hosts do not drift.

    The `env` imports are bound because a payload is ALLOWED to import libm
    even though the builds this project produces today do not. They are
    evaluated through `expr.single` around `math`, so a payload that reaches
    for a transcendental gets the same answer the oracle in `expr.py` gives,
    rounded to the `f32` the generated code works in. Anything else would make
    a comparison against the oracle fail for a reason that is about the host
    and not about the model.
    """

    def __init__(self) -> None:
        self._store: Any = None
        self._exports: Any = None
        self._memory: Any = None
        self._out_ptr = 0

    def instantiate(self, module: bytes) -> None:
        try:
            import wasmtime
        except ImportError:
            raise RuntimeError(
                "running a payload needs wasmtime: pip install wasmtime"
            ) from None
        from model_based.codegen_wasm import ABI

        engine = wasmtime.Engine()
        store = wasmtime.Store(engine)
        try:
            compiled = wasmtime.Module(engine, module)
        except Exception as exc:
            raise PayloadRefused(W_PARSE, str(exc)) from None
        linker = wasmtime.Linker(engine)
        linker.allow_shadowing = True
        self._define_math(wasmtime, linker)
        try:
            instance = linker.instantiate(store, compiled)
        except Exception as exc:
            raise PayloadRefused(W_IMPORT, str(exc)) from None
        exports = instance.exports(store)
        missing = [name for name in ABI if name not in exports]
        if missing:
            raise PayloadRefused(W_EXPORT, ", ".join(missing))
        if "memory" not in exports:
            raise PayloadRefused(W_MEMORY, "the module exports no memory")
        self._store = store
        self._exports = exports
        self._memory = exports["memory"]
        self._out_ptr = exports["out_ptr"](store)

    @staticmethod
    def _define_math(wasmtime: Any, linker: Any) -> None:
        """Binds the libm names a payload may ask for, and only those."""
        import math

        f32 = wasmtime.ValType.f32()
        i32 = wasmtime.ValType.i32()
        for fn in FUNCTIONS.values():
            if not fn.needs_libm:
                continue
            symbol = fn.rust.partition("libm::")[2].split("(", 1)[0]
            if symbol not in HOST_MATH_IMPORTS:   # pragma: no cover - derived
                continue
            native = getattr(math, "gamma" if fn.name == "tgamma" else fn.name, None)
            if native is None:
                # `cbrt` and `exp2` arrived in Python 3.11. A name this
                # interpreter cannot evaluate is simply not offered, so a
                # module that wants it is refused with W_IMPORT and a name in
                # the message rather than answered wrongly.
                continue
            # `ldexpf` takes an exponent, not a float; every other signature in
            # the catalogue is f32 all the way through.
            params = [f32, i32] if fn.name == "ldexp" else [f32] * fn.arity
            def bind(fn=native):
                return lambda *args: single(float(fn(*args)))
            linker.define_func(
                "env", symbol, wasmtime.FuncType(params, [f32]), bind())

    def _drain(self, count: int) -> bytes:
        if not count:
            return b""
        return bytes(self._memory.read(
            self._store, self._out_ptr, self._out_ptr + count))

    def timers(self) -> int:
        return int(self._exports["timers"](self._store))

    def start(self) -> bytes:
        try:
            return self._drain(self._exports["start"](self._store))
        except Exception as exc:
            raise PayloadTrap(str(exc)) from None

    def push(self, byte: int, stream: bool = True) -> bytes:
        name = "push_stream" if stream else "push"
        try:
            return self._drain(self._exports[name](self._store, byte))
        except Exception as exc:
            raise PayloadTrap(str(exc)) from None


@dataclass
class ScriptedRunner(PayloadRunner):
    """A runner that answers from a script instead of from a wasm runtime.

    Not a mock in the pejorative sense: it exists so that the protocol's own
    behaviour -- every state transition and every status code -- can be
    exercised without a wasm runtime, and so that `wire_vectors` produces the
    same bytes on every machine. `E_TRAP` and `E_WASM` in particular are
    reachable no other way short of hand-writing a module that traps, which
    would test the runtime rather than the protocol.
    """

    #: What `timers()` answers. Set it to disagree with a payload's header and
    #: `E_TIMERS` becomes reachable.
    timer_count: int = 0
    #: What `start()` returns.
    greeting: bytes = b""
    #: A `W_*` reason to fail `instantiate` with, or zero to succeed.
    refuse: int = 0
    #: Whether `start()` traps.
    trap: bool = False
    #: Every `(byte, stream)` handed to the module, so a test can show that a
    #: lone 0x00 reached it.
    pushed: list[tuple[int, bool]] = field(default_factory=list)
    module: bytes = b""

    def instantiate(self, module: bytes) -> None:
        if self.refuse:
            raise PayloadRefused(self.refuse, "the scripted runner was told to")
        self.module = module

    def timers(self) -> int:
        return self.timer_count

    def start(self) -> bytes:
        if self.trap:
            raise PayloadTrap("the scripted runner was told to")
        return self.greeting

    def push(self, byte: int, stream: bool = True) -> bytes:
        self.pushed.append((byte, stream))
        return b""


# --------------------------------------------------------------------------
# The virtual host
# --------------------------------------------------------------------------


@dataclass
class VirtualHost:
    """A part running the host firmware, as bytes in this process.

    The analogue of `esp_rom.VirtualDevice`, and it exists for the same reason:
    the protocol, and the JavaScript copy of it the editor will carry, have to
    be testable with no board and no emulator. Everything this accepts a part
    should accept; the reverse is not claimed.

    THE FLASH IS MODELLED, NOT FAKED. The slot is a bytearray of 0xFF, erase
    clears whole sectors, and a write ANDs rather than assigns -- because that
    is what programming a NOR cell does, and it is the difference between a
    virtual device that blesses a broken loader and one that catches it. A
    loader that wrote twice without erasing would work perfectly against a
    bytearray that assigned, and would produce a slot full of bitwise-ANDed
    garbage on a bench. Here it produces exactly that garbage, END fails the
    CRC, and the bug is found in a test.

    WHAT THIS DOES NOT MODEL. There is no clock: in ``wall`` mode nothing ever
    fires a timer, which is honest -- a wall clock is what cannot be compared,
    and `stream` is what makes a comparison byte-exact. And the slot here is
    the ESP32-C3's, which is NOT memory-mapped, so a previously instantiated
    payload survives in RAM while the slot underneath it is being rewritten.
    On a part whose slot IS memory-mapped the host firmware must tear the
    instance down at BEGIN, and this models that too -- see `_begin`.
    """

    chip: str = "esp32c3"
    #: sha256 of the host firmware image. All zeroes here, because this host
    #: was not built from one and inventing a digest would be the one kind of
    #: dishonesty a chain of evidence cannot survive.
    firmware_digest: bytes = bytes(32)
    #: How a payload gets run. `WasmtimeRunner` on a part; a `ScriptedRunner`
    #: in the tests that are about the protocol rather than about wasm.
    runner_factory: Callable[[], PayloadRunner] = WasmtimeRunner
    #: Fault injection, so `E_FLASH` is reachable. On a part it is what
    #: `esp-storage` returns when an erase or a program fails.
    flash_error: bool = False
    log: list[str] = field(default_factory=list)

    slot: PayloadSlot | None = field(init=False, default=None)
    flash: bytearray = field(init=False, default_factory=bytearray)
    #: ``idle``, ``receiving`` or ``running``.
    state: str = field(init=False, default="idle")
    clock: str = field(init=False, default="stream")
    runner: PayloadRunner | None = field(init=False, default=None)
    expected: int = field(init=False, default=0)
    next_offset: int = field(init=False, default=0)
    _suspended: PayloadRunner | None = field(init=False, default=None)
    _buffer: bytearray = field(init=False, default_factory=bytearray)

    def __post_init__(self) -> None:
        self.slot = CHIPS[self.chip].payload_slot
        self.flash = bytearray(b"\xff" * (self.slot.size if self.slot else 0))

    # -- the wire ---------------------------------------------------------

    def feed(self, data: bytes) -> bytes:
        """Consumes bytes from the host and returns bytes to send back.

        The demultiplexer, on the part's side. Every frame is decoded far
        enough to read its first byte; 0xFF is the loader's and everything else
        goes to the module AS IT ARRIVED. See the module docstring: re-encoding
        here would mean the COBS decoder being exercised was this one rather
        than the payload's, which is exactly backwards.
        """
        self._buffer += data
        out = bytearray()
        while True:
            try:
                cut = self._buffer.index(0)
            except ValueError:
                break
            segment = bytes(self._buffer[:cut])
            del self._buffer[:cut + 1]
            decoded = cobs_decode(segment) if segment else b""
            if len(decoded) >= 2 and decoded[0] == CHANNEL:
                out += self._reply(decoded[1], decoded[2:])
                continue
            out += self._to_module(segment + b"\x00")
        return bytes(out)

    def poll(self) -> bytes:
        """Nothing. This host has no clock; see the class docstring."""
        return b""

    def _to_module(self, raw: bytes) -> bytes:
        if self.state != "running" or self.runner is None:
            self.log.append(f"(dropped {len(raw)} bytes: no payload running)")
            return b""
        out = bytearray()
        for byte in raw:
            try:
                out += self.runner.push(byte, self.clock == "stream")
            except PayloadTrap:
                # A trap while running is not a reply to anything: there is no
                # request outstanding. The model stops, and the next command
                # finds out about it.
                self.log.append("the module trapped and was stopped")
                self.runner = None
                self.state = "idle"
                break
        return bytes(out)

    def _reply(self, cmd: int, body: bytes) -> bytes:
        handler = {
            CMD_HELLO: self._hello, CMD_BEGIN: self._begin, CMD_DATA: self._data,
            CMD_END: self._end, CMD_DIGEST: self._digest, CMD_CLOCK: self._clock,
            CMD_RESET: self._reset, CMD_STOP: self._stop, CMD_ABORT: self._abort,
        }.get(cmd)
        self.log.append(COMMAND_NAMES.get(cmd, f"0x{cmd:02x}"))
        if handler is None:
            return frame(cmd | REPLY_BIT, bytes([E_ARG]))
        return frame(cmd | REPLY_BIT, handler(body))

    # -- the flash --------------------------------------------------------

    def _erase(self, length: int) -> None:
        assert self.slot is not None
        span = self.slot.erase_span(length)
        self.flash[0:span] = b"\xff" * span

    def _program(self, offset: int, chunk: bytes) -> None:
        """Programs a word at a time, by CLEARING bits. See the class docstring."""
        for index, byte in enumerate(chunk):
            self.flash[offset + index] &= byte

    def _stored(self) -> tuple[PayloadHeader, bytes] | None:
        try:
            return parse_payload(bytes(self.flash))
        except PayloadError:
            return None

    # -- the commands -----------------------------------------------------

    def _hello(self, _body: bytes) -> bytes:
        stored = self._stored()
        if stored is not None:
            status, crc, document, timers = (
                P_VALID, stored[0].payload_crc32,
                bytes.fromhex(stored[0].document_sha256), stored[0].timer_count)
        elif bytes(self.flash[0:4]) == MAGIC:
            status, crc, document, timers = P_INVALID, 0, bytes(32), 0
        else:
            status, crc, document, timers = P_EMPTY, 0, bytes(32), 0
        slot = self.slot
        head = struct.pack(
            _HELLO_HEAD, PROTOCOL_VERSION,
            slot.offset if slot else 0, slot.size if slot else 0,
            slot.max_payload if slot else 0, slot.erase_size if slot else 0,
            self.firmware_digest, status, crc, document, timers,
            CLOCK_MODES[self.clock])
        name = self.chip.encode("ascii")
        return bytes([E_OK]) + head + bytes([len(name)]) + name

    def _begin(self, body: bytes) -> bytes:
        if self.slot is None:
            return bytes([E_SLOT_UNSAFE])
        if self.state == "receiving":
            return bytes([E_STATE])
        if len(body) != 4:
            return bytes([E_ARG])
        (size,) = struct.unpack("<I", body)
        if size < HEADER_LEN:
            return bytes([E_ARG])
        if size > min(self.slot.size, self.slot.max_payload):
            return bytes([E_TOO_BIG])
        if self.flash_error:
            return bytes([E_FLASH])
        # Stop the model, but keep the instance: the ESP32-C3's slot is not
        # memory-mapped, so the interpreter holds its own copy in RAM and a
        # deploy that fails its CRC can put the old model straight back. Where
        # the slot IS in the address space the instance cannot outlive the
        # erase, and pretending otherwise here would bless a host firmware that
        # ran off erased flash.
        self._suspended = None if self.slot.memory_mapped else self.runner
        self.runner = None
        self._erase(size)
        self.expected = size
        self.next_offset = len(MAGIC)
        self.state = "receiving"
        return bytes([E_OK]) + struct.pack(
            "<IH", self.slot.erase_span(size), CHUNK)

    def _data(self, body: bytes) -> bytes:
        if self.state != "receiving" or self.slot is None:
            return bytes([E_STATE])
        if len(body) < 4:
            return bytes([E_ARG])
        (offset,) = struct.unpack_from("<I", body, 0)
        chunk = body[4:]
        if offset % 4 or not chunk:
            return bytes([E_ARG])
        if len(chunk) > CHUNK:
            return bytes([E_TOO_BIG])
        if offset != self.next_offset:
            return bytes([E_STATE])
        # A last chunk is padded up to a word, so the end may sit a few bytes
        # past the declared size; three bytes of slack, never a fourth.
        if offset + len(chunk) > (self.expected + 3) & ~3:
            return bytes([E_TOO_BIG])
        if offset + len(chunk) > len(self.flash):
            return bytes([E_FLASH])
        self._program(offset, chunk)
        self.next_offset = offset + len(chunk)
        return bytes([E_OK]) + struct.pack("<I", self.next_offset)

    def _resume(self) -> None:
        """Puts the previous payload back after a deploy that did not land."""
        self.runner, self._suspended = self._suspended, None
        self.state = "running" if self.runner is not None else "idle"

    def _end(self, _body: bytes) -> bytes:
        if self.state != "receiving" or self.slot is None:
            return bytes([E_STATE])
        header = bytes(self.flash[:HEADER_LEN])
        stored_crc = struct.unpack_from("<I", header, HEADER_CRC_OFFSET)[0]
        if stored_crc != header_crc32(header):
            self._resume()
            return bytes([E_HEADER])
        version, header_len, payload_len, payload_crc = struct.unpack_from(
            "<HHII", header, 4)
        timer_count, clock, _channels, _pages = struct.unpack_from("<HBBH", header, 48)
        table_end = HEADER_LEN + 4 * timer_count
        if (version != PAYLOAD_VERSION or header_len != HEADER_LEN
                or clock not in CLOCK_NAMES
                or header[PAD_OFFSET:HEADER_CRC_OFFSET] != bytes(HEADER_CRC_OFFSET - PAD_OFFSET)
                or table_end + payload_len > self.next_offset):
            self._resume()
            return bytes([E_HEADER])
        if crc32(bytes(self.flash[table_end:table_end + payload_len])) != payload_crc:
            self._resume()
            return bytes([E_CRC])

        # Only now: the magic, which is the validity marker and the last thing
        # written. Programmed rather than assigned, like every other write.
        self._program(0, MAGIC)
        if bytes(self.flash[0:4]) != MAGIC:
            self._resume()
            return bytes([E_FLASH])

        stored = self._stored()
        if stored is None:                       # pragma: no cover - checked above
            self._resume()
            return bytes([E_HEADER])
        head, module = stored
        runner = self.runner_factory()
        try:
            runner.instantiate(module)
        except PayloadRefused as exc:
            self._resume()
            return bytes([E_WASM, exc.reason])
        except PayloadTrap:
            self._resume()
            return bytes([E_TRAP])
        if runner.timers() != head.timer_count:
            self._resume()
            return bytes([E_TIMERS])
        try:
            greeting = runner.start()
        except PayloadTrap:
            self._resume()
            return bytes([E_TRAP])
        self.runner, self._suspended = runner, None
        self.state = "running"
        return bytes([E_OK]) + struct.pack("<H", len(greeting)) + greeting

    def _digest(self, _body: bytes) -> bytes:
        if self.slot is None:
            return bytes([E_SLOT_UNSAFE])
        if bytes(self.flash[0:4]) != MAGIC:
            return bytes([E_NO_PAYLOAD])
        stored = self._stored()
        if stored is None:
            return bytes([E_CRC])
        head, module = stored
        return (bytes([E_OK])
                + struct.pack("<II", head.payload_len, crc32(module))
                + hashlib.sha256(module).digest()
                + bytes.fromhex(head.document_sha256))

    def _clock(self, body: bytes) -> bytes:
        if len(body) != 1 or body[0] not in CLOCK_NAMES:
            return bytes([E_ARG])
        self.clock = CLOCK_NAMES[body[0]]
        return bytes([E_OK, body[0]])

    def _reset(self, _body: bytes) -> bytes:
        if self.slot is None:
            return bytes([E_SLOT_UNSAFE])
        if self.state == "receiving":
            return bytes([E_STATE])
        stored = self._stored()
        if stored is None:
            return bytes([E_NO_PAYLOAD])
        head, module = stored
        runner = self.runner_factory()
        try:
            runner.instantiate(module)
        except PayloadRefused as exc:
            return bytes([E_WASM, exc.reason])
        if runner.timers() != head.timer_count:
            return bytes([E_TIMERS])
        try:
            greeting = runner.start()
        except PayloadTrap:
            return bytes([E_TRAP])
        self.runner = runner
        self.state = "running"
        return bytes([E_OK]) + struct.pack("<H", len(greeting)) + greeting

    def _stop(self, _body: bytes) -> bytes:
        if self.state == "receiving":
            return bytes([E_STATE])
        self.runner = None
        self.state = "idle"
        return bytes([E_OK])

    def _abort(self, _body: bytes) -> bytes:
        if self.state != "receiving":
            return bytes([E_STATE])
        self._resume()
        return bytes([E_OK])


class VirtualHostLink(Link):
    """`VirtualHost` behind the link interface, exactly as `VirtualLink` is."""

    def __init__(self, host: VirtualHost) -> None:
        self.host = host
        self._pending = bytearray()

    def write(self, data: bytes) -> None:
        self._pending += self.host.feed(data)

    def read_available(self) -> bytes:
        out = bytes(self._pending) + self.host.poll()
        self._pending.clear()
        return out

    def reset(self, into_bootloader: bool = False) -> None:
        # A reset restarts the model from what is in the slot, which is what
        # power-cycling a part running the host firmware actually does.
        self.host.feed(frame(CMD_RESET))

    def close(self) -> None:
        self.host.runner = None


# --------------------------------------------------------------------------
# The wire vectors
# --------------------------------------------------------------------------

#: A 25-byte WebAssembly module: one page of linear memory, exported, and
#: nothing else. Hand-assembled rather than compiled so the vectors below are
#: the same bytes on a machine with no Rust toolchain -- which is most of the
#: machines that will ever check them, including whichever CI job runs the
#: Rust host firmware's own tests.
VECTOR_MODULE = bytes.fromhex(
    "0061736d01000000"              # the preamble
    "05030100 01"                   # section 5: one memory, minimum one page
    "070a0106 6d656d6f 727902 00"   # section 7: export it as `memory`
)

#: A stand-in for `verify.document_digest`. A real one would tie the vectors to
#: a document's serialisation, and vectors that churned whenever an unrelated
#: field was added to a document are vectors nobody would re-export.
VECTOR_DOCUMENT_SHA = hashlib.sha256(b"model-based loader vectors").hexdigest()

#: What the scripted runner's `start()` answers: `COBS(0x01 0x02)`, so the
#: bytes in the END vector look like a frame rather than like filler.
VECTOR_GREETING = b"\x03\x01\x02\x00"


def _vector_blob() -> bytes:
    from model_based.payload import build_payload

    return build_payload(
        VECTOR_MODULE,
        document_sha256=VECTOR_DOCUMENT_SHA,
        timer_periods_us=(1000,),
        channel_count=2,
        memory_pages=1,
        clock_mode="stream",
    )


def _chunks(blob: bytes) -> list[tuple[int, bytes]]:
    """The DATA payloads for a blob, as `PayloadLoader.write` would send them."""
    out = []
    offset = len(MAGIC)
    while offset < len(blob):
        chunk = blob[offset:offset + CHUNK]
        if len(chunk) % 4:
            chunk += b"\xff" * (4 - len(chunk) % 4)
        out.append((offset, chunk))
        offset += len(chunk)
    return out


def wire_vectors() -> list[dict[str, str]]:
    """Every command and every status code, as request/reply byte pairs.

    THE CONTRACT THIS FILE IS. `tests/vectors/loader_vectors.json` is written
    from this function and replayed by the Rust host firmware's unit tests:
    the Rust side feeds each ``request_hex`` to its own frame handler and
    asserts the bytes it produces are ``reply_hex``. That is the only thing
    standing between two implementations of one protocol and a slow drift that
    nobody notices until a board is on a bench -- the same argument
    `esp_rom.py` makes about the browser's flasher, made concrete enough to be
    a file.

    Two rules follow from that and are not negotiable. The vectors must be
    DETERMINISTIC: no timestamps, no digests of anything that is free to
    change, no dependence on a toolchain. And a test must assert that the file
    on disk is what this function produces, or the file goes stale the first
    time somebody changes a field and the Rust side starts checking a protocol
    that no longer exists.
    """
    blob = _vector_blob()
    vectors: list[dict[str, str]] = []

    def runner() -> PayloadRunner:
        return ScriptedRunner(timer_count=1, greeting=VECTOR_GREETING)

    def host(**kwargs: Any) -> VirtualHost:
        kwargs.setdefault("runner_factory", runner)
        return VirtualHost(**kwargs)

    def record(name: str, note: str, part: VirtualHost, request: bytes) -> bytes:
        reply = part.feed(request)
        vectors.append({
            "name": name,
            "request_hex": request.hex(),
            "reply_hex": reply.hex(),
            "note": note,
        })
        return reply

    def send(part: VirtualHost, request: bytes) -> None:
        part.feed(request)

    # -- a part with an empty slot ---------------------------------------
    fresh = host()
    record("hello-empty", "a part that has never been deployed to: the slot's "
           "first word is not MBWP, so it reports `empty`",
           fresh, frame(CMD_HELLO))
    record("digest-empty", "there is nothing to attest to", fresh, frame(CMD_DIGEST))
    record("end-without-begin", "END outside a transfer", fresh, frame(CMD_END))
    record("abort-idle", "ABORT outside a transfer", fresh, frame(CMD_ABORT))
    record("stop-idle", "STOP is allowed when nothing is running", fresh,
           frame(CMD_STOP))
    record("clock-stream", "the deterministic clock: the frame delimiter fires "
           "every timer, which is what makes a comparison byte-exact",
           fresh, frame(CMD_CLOCK, bytes([CLOCK_MODES["stream"]])))
    record("clock-wall", "what a deployed node actually does", fresh,
           frame(CMD_CLOCK, bytes([CLOCK_MODES["wall"]])))
    record("clock-unknown", "a mode byte outside the two that exist", fresh,
           frame(CMD_CLOCK, bytes([9])))
    record("unknown-command", "a command byte no version of this defines",
           fresh, frame(0x7E))
    send(fresh, frame(CMD_CLOCK, bytes([CLOCK_MODES["stream"]])))

    # -- a transfer, and the ways one goes wrong -------------------------
    record("begin", "stop the model, erase only the sectors needed, start "
           "receiving; the reply says how much was erased and the largest "
           "chunk this part will take",
           fresh, frame(CMD_BEGIN, struct.pack("<I", len(blob))))
    record("data-unaligned", "a NOR flash is programmed a word at a time",
           fresh, frame(CMD_DATA, struct.pack("<I", 5) + b"\x00\x00\x00\x00"))
    record("data-out-of-order", "DATA is strictly sequential: a gap is an "
           "error, not something to recover from",
           fresh, frame(CMD_DATA, struct.pack("<I", 64) + b"\x00\x00\x00\x00"))
    record("data-too-big", f"more than {CHUNK} bytes in one frame", fresh,
           frame(CMD_DATA, struct.pack("<I", 4) + b"\x5a" * (CHUNK + 1)))
    for index, (offset, chunk) in enumerate(_chunks(blob)):
        record(f"data-{index}", "one chunk; the magic is never sent, so the "
               "first offset is 4", fresh,
               frame(CMD_DATA, struct.pack("<I", offset) + chunk))
    record("end", "CRC the readback, write the magic, instantiate, check "
           "timers(), run start() and forward what it said",
           fresh, frame(CMD_END))
    record("hello-loaded", "the same part, now naming the document it runs",
           fresh, frame(CMD_HELLO))
    record("digest", "the attestation: a CRC and a sha256 computed FROM FLASH, "
           "not from what the host sent", fresh, frame(CMD_DIGEST))
    record("reset", "re-instantiate from flash", fresh, frame(CMD_RESET))
    record("stop", "stop without erasing", fresh, frame(CMD_STOP))

    # -- refusals that need a part in a particular state -----------------
    record("begin-too-big", "a payload larger than the slot's cap", host(),
           frame(CMD_BEGIN, struct.pack("<I", 1 << 20)))
    record("begin-short", "a size smaller than the header itself", host(),
           frame(CMD_BEGIN, struct.pack("<I", 8)))
    record("begin-flash-fault", "what `esp-storage` returns when an erase fails",
           host(flash_error=True), frame(CMD_BEGIN, struct.pack("<I", len(blob))))
    record("begin-no-slot", "a part with no region set aside for a payload: "
           "this loader cannot deploy to it",
           host(chip="esp32c6"), frame(CMD_BEGIN, struct.pack("<I", len(blob))))

    aborting = host()
    send(aborting, frame(CMD_BEGIN, struct.pack("<I", len(blob))))
    record("abort", "leave receiving without finishing", aborting,
           frame(CMD_ABORT))

    def transferred(part: VirtualHost, payload: bytes) -> VirtualHost:
        send(part, frame(CMD_BEGIN, struct.pack("<I", len(payload))))
        for offset, chunk in _chunks(payload):
            send(part, frame(CMD_DATA, struct.pack("<I", offset) + chunk))
        return part

    bad_payload = bytearray(blob)
    bad_payload[HEADER_LEN + 8] ^= 0xFF
    record("end-payload-crc", "one bit of the wasm did not survive the link",
           transferred(host(), bytes(bad_payload)), frame(CMD_END))

    bad_header = bytearray(blob)
    bad_header[48] ^= 0xFF
    record("end-header-crc", "the header itself did not survive",
           transferred(host(), bytes(bad_header)), frame(CMD_END))

    record("end-timers", "the module's timers() disagrees with the header, so "
           "the payload was built from a different binding",
           transferred(host(runner_factory=lambda: ScriptedRunner(timer_count=3)),
                       blob),
           frame(CMD_END))
    record("end-wasm", "the module would not instantiate; the byte after the "
           "status says why",
           transferred(host(runner_factory=lambda: ScriptedRunner(
               timer_count=1, refuse=W_IMPORT)), blob),
           frame(CMD_END))
    record("end-trap", "the module trapped inside start()",
           transferred(host(runner_factory=lambda: ScriptedRunner(
               timer_count=1, trap=True)), blob),
           frame(CMD_END))
    return vectors


def vectors_path():
    """Where the exported vectors live. Imported by the test that checks them."""
    from pathlib import Path

    return Path(__file__).resolve().parents[2] / "tests/vectors/loader_vectors.json"


def vectors_json() -> str:
    """The exact text of the vectors file, so two callers cannot format it two ways."""
    import json

    return json.dumps(wire_vectors(), indent=2) + "\n"


if __name__ == "__main__":       # pragma: no cover - exercised by the test
    path = vectors_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(vectors_json(), encoding="utf-8")
    print(f"wrote {len(wire_vectors())} vectors to {path}")
