"""The ESP32 ROM serial loader protocol, and a device that speaks it.

Two implementations of one protocol live in this project: this one, and the
JavaScript in the editor that drives a Web Serial port. That is deliberate.
The browser is where flashing actually happens, and a browser is a bad place
to find out that your framing is wrong -- so the same conversation runs against
this device, in a test, byte for byte, before it is ever pointed at hardware.

WHAT THIS IS AND IS NOT. The protocol below is implemented from esptool's
documented wire format: SLIP framing, a fixed request header, a checksum over
payload data only, and the command set a flash needs. It is exercised
end-to-end against the virtual device in this module. It has NOT been run
against a physical ESP32 in the environment this was written in -- there was no
board -- so "verified" here means "verified against a second implementation of
the documented protocol", which is a real claim and a smaller one than it
sounds.

The virtual device is more than a protocol echo. Once an image has been
written and the loader told to boot, it runs the HOST BUILD of the same
generated firmware and pipes the model's framed messages through. So a flash
that succeeds is followed by a conversation with the actual generated state
machine, and that conversation is what the verification compares against the
model.
"""

from __future__ import annotations

import hashlib
import queue
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from model_based.device import CHIP_DETECT_MAGIC_REG, CHIPS

# --------------------------------------------------------------------------
# SLIP
# --------------------------------------------------------------------------

SLIP_END = 0xC0
SLIP_ESC = 0xDB
SLIP_ESC_END = 0xDC
SLIP_ESC_ESC = 0xDD


def slip_encode(payload: bytes) -> bytes:
    """Wraps one packet. 0xC0 delimits, so 0xC0 and 0xDB are escaped inside."""
    out = bytearray([SLIP_END])
    for byte in payload:
        if byte == SLIP_END:
            out += bytes([SLIP_ESC, SLIP_ESC_END])
        elif byte == SLIP_ESC:
            out += bytes([SLIP_ESC, SLIP_ESC_ESC])
        else:
            out.append(byte)
    out.append(SLIP_END)
    return bytes(out)


class SlipReader:
    """Reassembles SLIP packets from a byte stream.

    Bytes outside a frame are kept as ``noise``: on a real part they are the
    ROM's boot banner, and throwing them away is how a confusing failure
    ("no response") hides a clear one ("the chip printed a brownout message").
    """

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.in_frame = False
        self.escaped = False
        self.noise = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        packets: list[bytes] = []
        for byte in data:
            if not self.in_frame:
                if byte == SLIP_END:
                    self.in_frame = True
                    self.buffer.clear()
                else:
                    self.noise.append(byte)
                continue
            if byte == SLIP_END:
                # An escape cut short by the end of a frame belongs to that
                # frame. Carried over, it rewrote the first byte of the next.
                self.escaped = False
                if self.buffer:
                    packets.append(bytes(self.buffer))
                    self.buffer.clear()
                    self.in_frame = False
                continue
            if self.escaped:
                self.buffer.append(SLIP_END if byte == SLIP_ESC_END else SLIP_ESC)
                self.escaped = False
            elif byte == SLIP_ESC:
                self.escaped = True
            else:
                self.buffer.append(byte)
        return packets


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

FLASH_BEGIN = 0x02
FLASH_DATA = 0x03
FLASH_END = 0x04
MEM_BEGIN = 0x05
MEM_END = 0x06
MEM_DATA = 0x07
SYNC = 0x08
WRITE_REG = 0x09
READ_REG = 0x0A
SPI_SET_PARAMS = 0x0B
SPI_ATTACH = 0x0D
CHANGE_BAUDRATE = 0x0F
SPI_FLASH_MD5 = 0x13
ERASE_FLASH = 0xD0

COMMAND_NAMES = {
    FLASH_BEGIN: "FLASH_BEGIN", FLASH_DATA: "FLASH_DATA", FLASH_END: "FLASH_END",
    MEM_BEGIN: "MEM_BEGIN", MEM_END: "MEM_END", MEM_DATA: "MEM_DATA",
    SYNC: "SYNC", WRITE_REG: "WRITE_REG", READ_REG: "READ_REG",
    SPI_SET_PARAMS: "SPI_SET_PARAMS", SPI_ATTACH: "SPI_ATTACH",
    CHANGE_BAUDRATE: "CHANGE_BAUDRATE", SPI_FLASH_MD5: "SPI_FLASH_MD5",
    ERASE_FLASH: "ERASE_FLASH",
}

#: The ROM answers a SYNC with this payload. esptool sends it as 0x07 0x07
#: 0x12 0x20 followed by thirty-two 0x55 bytes.
SYNC_PAYLOAD = b"\x07\x07\x12\x20" + b"\x55" * 32

#: The seed for the payload checksum. Only the data-carrying commands use it;
#: everything else sends zero, which is the part most easily got wrong because
#: a wrong checksum on a command that ignores it fails silently.
CHECKSUM_SEED = 0xEF

#: Bytes of status appended to every response body. Two on the ESP8266 and
#: under the stub loader; four in the ROM of the ESP32 family, which is what
#: this talks to.
STATUS_BYTES = 4

#: The default block for FLASH_DATA. Larger blocks are faster and the ROM's
#: buffer is the limit.
FLASH_BLOCK = 0x400

#: What the ROM says when it refuses. Without this table a failure is
#: "status 1, error 0x05", which tells nobody anything; 0x05 in particular
#: means a payload of the wrong length for this chip, and that is a fixable
#: mistake the moment it is readable.
ROM_ERRORS = {
    0x05: "the ROM could not parse the message (usually a payload of the "
          "wrong length for this chip)",
    0x06: "the ROM parsed the message but could not act on it",
    0x07: "bad checksum on the message data",
    0x08: "flash write failed",
    0x09: "flash read failed",
    0x0A: "bad flash read length",
    0x0B: "deflate error",
}


def checksum(data: bytes) -> int:
    value = CHECKSUM_SEED
    for byte in data:
        value ^= byte
    return value


def pack_request(command: int, payload: bytes = b"", value: int = 0) -> bytes:
    header = struct.pack("<BBHI", 0x00, command, len(payload), value)
    return slip_encode(header + payload)


def pack_response(command: int, value: int = 0, body: bytes = b"",
                  status: int = 0, error: int = 0) -> bytes:
    payload = body + bytes([status, error]) + b"\x00" * (STATUS_BYTES - 2)
    header = struct.pack("<BBHI", 0x01, command, len(payload), value)
    return slip_encode(header + payload)


@dataclass(frozen=True, slots=True)
class Response:
    command: int
    value: int
    body: bytes
    status: int
    error: int

    @property
    def ok(self) -> bool:
        return self.status == 0


def parse_response(packet: bytes) -> Response:
    if len(packet) < 8:
        raise ValueError("response shorter than its header")
    direction, command, size, value = struct.unpack_from("<BBHI", packet, 0)
    if direction != 0x01:
        raise ValueError(f"expected a response, got direction {direction:#04x}")
    payload = packet[8:8 + size]
    if len(payload) < STATUS_BYTES:
        raise ValueError("response carries no status bytes")
    return Response(
        command=command,
        value=value,
        body=payload[:-STATUS_BYTES],
        status=payload[-STATUS_BYTES],
        error=payload[-STATUS_BYTES + 1],
    )


# --------------------------------------------------------------------------
# The virtual device
# --------------------------------------------------------------------------


class Application:
    """The flashed program, as a host process speaking the model's framing.

    The process is the SIMULATOR binary from the generated firmware crate: the
    same app, the same state machine, the same wire format, with the UART
    replaced by a pipe. It is not what was written to flash -- that is a
    RISC-V image this cannot execute -- and the verification report says so
    rather than letting "flashed and talking" imply more than it is.
    """

    def __init__(self, executable: str | Path, args: tuple[str, ...] = ()) -> None:
        self.executable = str(executable)
        #: What the caller needs the simulator to be. `verify` asks for
        #: `--clock=stream` so the frame sequence is a function of the input
        #: and can be predicted; the live view leaves it on the wall clock,
        #: because a node that only speaks when spoken to is not the thing
        #: being demonstrated.
        self.args = tuple(args)
        self.process: subprocess.Popen | None = None
        self.output: queue.Queue[bytes] = queue.Queue()
        self._reader: threading.Thread | None = None

    def start(self) -> None:
        self.stop()
        self.process = subprocess.Popen(
            [self.executable, *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        while True:
            chunk = process.stdout.read(1)
            if not chunk:
                return
            self.output.put(chunk)

    def write(self, data: bytes) -> None:
        if self.process is None or self.process.stdin is None:
            return
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    #: A cap on one drain. The producer here only speaks when spoken to, so an
    #: unbounded drain would in practice always finish -- but "in practice"
    #: is not a termination argument, and a caller that loops on this deserves
    #: one that returns.
    DRAIN_LIMIT = 1 << 16

    def read_available(self) -> bytes:
        out = bytearray()
        while len(out) < self.DRAIN_LIMIT:
            try:
                out += self.output.get_nowait()
            except queue.Empty:
                break
        return bytes(out)

    def stop(self) -> None:
        if self.process is None:
            return
        process, self.process = self.process, None
        process.kill()
        process.wait(timeout=5)
        # Closing the pipes explicitly: a killed process with open handles is a
        # ResourceWarning in every test that flashes anything.
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except (BrokenPipeError, ValueError, OSError):
                    pass


#: The shortest payload each command can be parsed from. FLASH_END's word
#: is optional, so it has its own check: none, or all four bytes.
_MIN_PAYLOAD = {
    READ_REG: 4,
    CHANGE_BAUDRATE: 4,
    FLASH_DATA: 16,
    SPI_FLASH_MD5: 8,
}


#: Commands a ROM ignores, silently, until SPI_ATTACH.
_NEEDS_SPI = (FLASH_BEGIN, FLASH_DATA, FLASH_END, SPI_FLASH_MD5, ERASE_FLASH)


@dataclass
class FlashWrite:
    offset: int
    size: int
    written: int = 0


@dataclass
class VirtualDevice:
    """An ESP32 that exists only as bytes.

    Enough of the ROM loader to be flashed by a real flasher, plus the ability
    to run the host build of what was flashed. Everything it accepts, a part
    accepts; the reverse is not claimed.
    """

    chip: str = "esp32c3"
    application: Application | None = None
    flash: bytearray = field(default_factory=lambda: bytearray(b"\xff" * 0x400000))
    baud: int = 115200
    booted: bool = False
    #: Set by SPI_ATTACH. Until it is, flash commands are ignored in silence,
    #: which is what an ESP32-S3 ROM does and what this device exists to be
    #: honest about.
    spi_attached: bool = False
    log: list[str] = field(default_factory=list)

    _reader: SlipReader = field(default_factory=SlipReader)
    _write: FlashWrite | None = None

    @property
    def magic(self) -> int:
        return CHIPS[self.chip].magic[0]

    def reset(self, into_bootloader: bool = True) -> None:
        """The DTR/RTS dance, as its effect rather than its wiring."""
        self._reader = SlipReader()
        self._write = None
        self.spi_attached = False
        if into_bootloader:
            self.booted = False
            if self.application is not None:
                self.application.stop()
            self.log.append("reset into the ROM loader")
        else:
            self.boot()

    def boot(self) -> None:
        """Runs what was flashed -- as a host build of it. See `Application`."""
        self.booted = True
        if self.application is not None:
            self.application.start()
        self.log.append("booted the application")

    def feed(self, data: bytes) -> bytes:
        """Consumes bytes from the host and returns bytes to send back."""
        if self.booted:
            if self.application is not None:
                self.application.write(data)
            return b""
        out = bytearray()
        for packet in self._reader.feed(data):
            out += self._command(packet)
        return bytes(out)

    def poll(self) -> bytes:
        """Anything the running application has produced since the last call."""
        if self.booted and self.application is not None:
            return self.application.read_available()
        return b""

    # -- commands ---------------------------------------------------------

    def _command(self, packet: bytes) -> bytes:
        if len(packet) < 8:
            return b""
        direction, command, size, value = struct.unpack_from("<BBHI", packet, 0)
        if direction != 0x00:
            return b""
        payload = packet[8:8 + size]
        self.log.append(COMMAND_NAMES.get(command, f"0x{command:02x}"))
        short = len(payload) < _MIN_PAYLOAD.get(command, 0) or (
            command == FLASH_END and 0 < len(payload) < 4)
        if short and (command not in _NEEDS_SPI or self.spi_attached):
            # What the ROM says to a payload too short for its command, rather
            # than a `struct.error` out of the device and into the bridge.
            return pack_response(command, 0, status=1, error=0x05)

        if command == SYNC:
            return pack_response(SYNC, 0)
        if command == READ_REG:
            (address,) = struct.unpack("<I", payload[:4])
            # The register esptool reads to work out what it is talking to.
            register = self.magic if address == CHIP_DETECT_MAGIC_REG else 0
            return pack_response(READ_REG, register)
        if command == SPI_ATTACH:
            self.spi_attached = True
            return pack_response(command, 0)
        if command in (WRITE_REG, SPI_SET_PARAMS):
            return pack_response(command, 0)
        if command == CHANGE_BAUDRATE:
            (self.baud,) = struct.unpack("<I", payload[:4])
            return pack_response(CHANGE_BAUDRATE, 0)
        if command in _NEEDS_SPI and not self.spi_attached:
            # Silence, not an error. Answering here would make this device
            # easier to talk to than a real one, and every test that passed
            # against it would be a test that failed on a bench.
            self.log.append("(ignored: no SPI_ATTACH yet)")
            return b""
        if command == ERASE_FLASH:
            self.flash = bytearray(b"\xff" * len(self.flash))
            return pack_response(ERASE_FLASH, 0)
        if command == FLASH_BEGIN:
            if len(payload) < 20:
                # Four words is a request for an ESP32 or an ESP8266. Accepting
                # it here is how a flasher reaches a bench and is refused.
                return pack_response(FLASH_BEGIN, 0, status=1, error=0x05)
            size, blocks, block_size, offset = struct.unpack_from("<IIII", payload, 0)
            if offset + size > len(self.flash):
                # A slice assignment past the end GROWS a bytearray: this was
                # a 4 MiB part that became a 4 GiB one on request.
                return pack_response(FLASH_BEGIN, 0, status=1, error=0x06)
            self._write = FlashWrite(offset=offset, size=size)
            # Erasing is what the real ROM does here, and a verification that
            # skipped it would read back stale bytes from a previous image.
            self.flash[offset:offset + size] = b"\xff" * size
            return pack_response(FLASH_BEGIN, 0)
        if command == FLASH_DATA:
            length, sequence = struct.unpack_from("<II", payload, 0)
            body = payload[16:16 + length]
            expected = struct.unpack_from("<I", packet, 4)[0]
            if checksum(body) != expected:
                return pack_response(FLASH_DATA, 0, status=1, error=0x07)
            if self._write is None:
                return pack_response(FLASH_DATA, 0, status=1, error=0x05)
            at = self._write.offset + self._write.written
            if at + len(body) > len(self.flash):
                return pack_response(FLASH_DATA, 0, status=1, error=0x08)
            self.flash[at:at + len(body)] = body
            self._write.written += len(body)
            return pack_response(FLASH_DATA, 0)
        if command == FLASH_END:
            (stay,) = struct.unpack_from("<I", payload, 0) if payload else (1,)
            response = pack_response(FLASH_END, 0)
            self._write = None
            if stay == 0:
                self.boot()
            return response
        if command == SPI_FLASH_MD5:
            address, length = struct.unpack_from("<II", payload, 0)
            # The ROM protocol defines this command as MD5; it is a checksum of
            # what landed in flash, compared with the host's, not a security
            # control.
            digest = hashlib.md5(self.flash[address:address + length],
                                 usedforsecurity=False).hexdigest()
            # The ROM answers with the digest as thirty-two hex characters;
            # the stub loader answers with sixteen raw bytes. This is the ROM.
            return pack_response(SPI_FLASH_MD5, 0, digest.encode("ascii"))

        return pack_response(command, 0, status=1, error=0x05)  # unknown command


def flash_begin_payload(size: int, blocks: int, block_size: int, offset: int) -> bytes:
    """The FLASH_BEGIN arguments, including the word people forget.

    Every ESP32 from the S2 onwards takes a FIFTH word here -- whether the ROM
    should encrypt as it writes -- and its ROM rejects a four-word payload
    outright with "could not parse the message". Nothing in a four-word request
    is wrong; it is simply a request for a different chip.
    """
    return struct.pack("<IIIII", size, blocks, block_size, offset, 0)


def flash_program(image: bytes, offset: int, block_size: int = FLASH_BLOCK) -> list[bytes]:
    """The packets a host sends to write ``image``. Shared by the tests.

    Ends with ``FLASH_END`` asking to STAY in the loader, because the digest
    has to be read back before the part is allowed to run: a device that boots
    the moment the last block lands cannot be asked whether the last block
    arrived intact. Booting is a separate step, and a reset is how it happens.

    The final block is padded with 0xFF because that is what an erased flash
    cell reads as, so a short last block leaves the device holding exactly what
    an aligned one would.
    """
    blocks = (len(image) + block_size - 1) // block_size
    packets = [
        # First, always: a part that has not been pointed at its flash answers
        # nothing at all to the commands below.
        pack_request(SPI_ATTACH, struct.pack("<II", 0, 0)),
        pack_request(FLASH_BEGIN, flash_begin_payload(len(image), blocks, block_size, offset)),
    ]
    for index in range(blocks):
        chunk = image[index * block_size:(index + 1) * block_size]
        chunk = chunk + b"\xff" * (block_size - len(chunk))
        header = struct.pack("<IIII", len(chunk), index, 0, 0)
        packets.append(pack_request(FLASH_DATA, header + chunk, value=checksum(chunk)))
    packets.append(pack_request(FLASH_END, struct.pack("<I", 1)))
    return packets


def flash_md5_request(offset: int, length: int) -> bytes:
    """Asks the device for the digest of what it actually holds."""
    return pack_request(SPI_FLASH_MD5, struct.pack("<IIII", offset, length, 0, 0))


# --------------------------------------------------------------------------
# The host side: one conversation, two kinds of wire
# --------------------------------------------------------------------------


class Link:
    """Somewhere to put bytes and somewhere to get them back.

    Two implementations: a virtual device in this process, and a real serial
    port. `Flasher` below is written against this and nothing else, so the
    conversation that flashes a board is the same one the tests run -- the
    only thing hardware changes is which `Link` it happens over.
    """

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def read_available(self) -> bytes:
        raise NotImplementedError

    def reset(self, into_bootloader: bool) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class VirtualLink(Link):
    def __init__(self, device: VirtualDevice) -> None:
        self.device = device
        self._pending = bytearray()

    def write(self, data: bytes) -> None:
        self._pending += self.device.feed(data)

    def read_available(self) -> bytes:
        out = bytes(self._pending) + self.device.poll()
        self._pending.clear()
        return out

    def reset(self, into_bootloader: bool) -> None:
        self.device.reset(into_bootloader=into_bootloader)

    def close(self) -> None:
        if self.device.application is not None:
            self.device.application.stop()


class SerialLink(Link):
    """A real port, and the DTR/RTS dance that gets a part into its ROM loader.

    The two lines are not a serial protocol: on every development board that
    can flash without a button, DTR and RTS are wired through a pair of
    transistors to IO0 and EN. Pulling EN low resets the part; holding IO0 low
    while EN rises makes it start the ROM loader instead of the flash. The
    polarity below is inverted by that circuit, which is why asserting DTR
    pulls IO0 *low*.

    Boards that expose the ESP32's built-in USB-serial-JTAG instead of a
    bridge chip do not have those transistors, and need the BOOT button held
    while EN is released. `reset` cannot tell the difference, so a part that
    never answers a sync is reported as exactly that.
    """

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        timeout: float = 0.05,
        strategy: str = "classic",
        control_lines: bool = True,
    ) -> None:
        try:
            import serial
        except ImportError:  # pragma: no cover - depends on the install
            raise RuntimeError(
                "a real port needs pyserial: pip install 'model-based[hardware]'"
            ) from None
        self._serial = serial
        self.name = port
        self.baud = baud
        self.timeout = timeout
        #: ``classic`` is the transistor pair on a board with a bridge chip.
        #: ``usb-jtag`` is the sequence the ESP32's own USB controller watches
        #: for, which is a different order and needs the port reopened after.
        self.strategy = strategy
        if control_lines:
            self.port = serial.Serial(port, baudrate=baud, timeout=timeout)
            return
        # Opening a port asserts DTR and RTS by default. On a board with a
        # bridge chip that pair is wired to IO0 and EN, so opening it IS a
        # reset; on a native USB-serial-JTAG part the reset takes the whole
        # USB device down with it and every handle onto it dies. A LISTENER
        # must do neither -- the board is already running and the entire point
        # is to hear what it is saying.
        self.port = serial.Serial()
        self.port.port = port
        self.port.baudrate = baud
        self.port.timeout = timeout
        self.port.dtr = False
        self.port.rts = False
        self.port.open()

    def write(self, data: bytes) -> None:
        try:
            self.port.write(data)
            self.port.flush()
        except (OSError, IOError) as exc:
            raise FlashError(self._gone(exc)) from None

    def read_available(self) -> bytes:
        try:
            waiting = self.port.in_waiting
            return self.port.read(waiting) if waiting else b""
        except (OSError, IOError) as exc:
            raise FlashError(self._gone(exc)) from None

    def _gone(self, exc: Exception) -> str:
        """A vanished port is the commonest hardware failure, and the one whose
        raw errno tells nobody anything."""
        return (
            f"{self.name} stopped responding ({exc}). The usual causes are the "
            "board being unplugged, the USB bridge resetting, or something else "
            "opening the port."
        )

    #: False once a port has refused to drive DTR/RTS. A pty has no modem
    #: control lines, and neither does a bare UART header, so the reset is
    #: attempted and its absence recorded rather than raised -- a part already
    #: sitting in its ROM loader answers a sync regardless.
    reset_supported = True

    def reset(self, into_bootloader: bool) -> None:
        try:
            if self.strategy == "usb-jtag":
                self._reset_usb_jtag(into_bootloader)
            else:
                self._reset_classic(into_bootloader)
        except (OSError, IOError):
            self.reset_supported = False
        if self.strategy == "usb-jtag":
            # The controller is PART OF THE CHIP, so resetting the chip takes
            # the USB device down with it: the node disappears and comes back a
            # moment later as a new enumeration. Every handle onto the old one
            # is dead, and a flasher that does not know this fails on the first
            # command after a reset with an I/O error that reads like a bad
            # cable.
            #
            # Booting costs a SECOND enumeration, because the application
            # initialises the controller again for itself. Reopening straight
            # away lands on the ROM's device, which then vanishes underneath;
            # so on the way into an application, wait for its own.
            if not into_bootloader:
                time.sleep(1.5)
            # The two modes want OPPOSITE things from the control lines, which
            # is why this is a parameter rather than a constant. The ROM loader
            # only talks to a host that asserts DTR -- opening the port does
            # that, and a sync against a de-asserted line simply never answers.
            # The application is the reverse: with DTR asserted it accepts
            # everything sent to it and says nothing back. Both were found by
            # trying all four combinations against a real part.
            self._reopen(assert_dtr=into_bootloader)
        try:
            self.port.reset_input_buffer()
        except (OSError, IOError):
            self.reset_supported = False

    def _reset_classic(self, into_bootloader: bool) -> None:
        """The transistor pair on a board with a USB-serial bridge."""
        self.port.dtr = False       # IO0 high
        self.port.rts = True        # EN low: the part is held in reset
        time.sleep(0.1)
        self.port.dtr = into_bootloader   # IO0 low: start the ROM loader
        self.port.rts = False       # EN high: the part starts
        time.sleep(0.05)
        self.port.dtr = False       # release IO0
        time.sleep(0.25)

    def _reset_usb_jtag(self, into_bootloader: bool) -> None:
        """The sequence the chip's own USB-serial-JTAG controller watches for.

        It never passes through both lines low together, which the controller
        reads as something else; the ordering below is esptool's, and the
        reason it looks redundant is that it has to be correct on hosts that
        only propagate DTR when RTS is also written.
        """
        if not into_bootloader:
            self.port.rts = True        # EN low
            time.sleep(0.1)
            self.port.rts = False       # EN high: run whatever is in flash
            time.sleep(0.1)
            return
        self.port.rts = False
        self.port.dtr = False
        time.sleep(0.1)
        self.port.dtr = True            # IO0 low
        self.port.rts = False
        time.sleep(0.1)
        self.port.rts = True            # reset, avoiding (0,0)
        self.port.dtr = False
        self.port.rts = True
        time.sleep(0.1)
        self.port.dtr = False
        self.port.rts = False
        time.sleep(0.3)

    def _reopen(self, patience: float = 10.0, assert_dtr: bool = True) -> None:
        """Waits for the device node to come back, then opens it again."""
        try:
            self.port.close()
        except (OSError, IOError):
            pass
        deadline = time.monotonic() + patience
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.port = self._serial.Serial(
                    self.name, baudrate=self.baud, timeout=self.timeout
                )
                self._set_control_lines(dtr=assert_dtr)
                return
            except Exception as exc:
                # Deliberately broad. A device node reappears before it is
                # ready to be configured, so opening it too early raises from
                # whichever layer got there first -- `termios.error` from
                # tcsetattr, `SerialException` from pyserial, `OSError` from
                # the kernel. All three mean the same thing: not yet.
                last = exc
                time.sleep(0.15)
        raise FlashError(
            f"{self.name} did not come back after the reset ({last}). A part "
            "whose USB controller re-enumerates under a different name needs "
            "the new name; check what appeared."
        )

    def _set_control_lines(self, dtr: bool, rts: bool = False) -> None:
        """Sets DTR/RTS explicitly; a fresh open asserts both.

        On a part with a built-in USB-serial-JTAG these are not flow control.
        The controller watches them for the reset-and-enter-loader sequence,
        and their required state depends on WHICH program is running: the ROM
        loader answers only with DTR asserted, and an application answers only
        with it de-asserted. Getting it backwards produces a device that reads
        everything and replies to nothing -- which looks like broken firmware
        and is not.
        """
        try:
            self.port.dtr = dtr
            self.port.rts = rts
        except (OSError, IOError):
            self.reset_supported = False

    def set_baud(self, baud: int) -> None:
        self.port.baudrate = baud

    def close(self) -> None:
        try:
            self.port.close()
        except Exception:  # pragma: no cover - closing a gone device
            pass


class FlashError(RuntimeError):
    """Raised when the device refuses, or does not answer."""


class Flasher:
    """The host half of the ROM loader conversation.

    Deliberately the same shape as the JavaScript in the editor, because they
    are two implementations of one protocol and the pair only stays honest if
    they can be read side by side.
    """

    def __init__(self, link: Link) -> None:
        self.link = link
        self.reader = SlipReader()
        self.packets: list[bytes] = []

    def _drain(self) -> None:
        data = self.link.read_available()
        if data:
            self.packets.extend(self.reader.feed(data))

    def command(
        self,
        command: int,
        payload: bytes = b"",
        value: int = 0,
        timeout: float = 3.0,
        check: bool = True,
    ) -> Response | None:
        self.packets.clear()
        self.link.write(pack_request(command, payload, value))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._drain()
            for packet in self.packets:
                try:
                    response = parse_response(packet)
                except ValueError:
                    continue
                if response.command != command:
                    continue
                if not response.ok and not check:
                    return response
                if not response.ok:
                    reason = ROM_ERRORS.get(response.error, "unrecognised error code")
                    raise FlashError(
                        f"{COMMAND_NAMES.get(command, hex(command))} was refused "
                        f"(status {response.status}, error 0x{response.error:02x}): "
                        f"{reason}"
                    )
                return response
            time.sleep(0.005)
        if not check:
            return None
        raise FlashError(
            f"no answer to {COMMAND_NAMES.get(command, hex(command))} in {timeout:g}s"
        )

    def sync(self, attempts: int = 10) -> None:
        """The part may still be printing its boot banner when the first lands."""
        last: Exception | None = None
        for _ in range(attempts):
            try:
                self.command(SYNC, SYNC_PAYLOAD, timeout=0.4)
                return
            except FlashError as exc:
                last = exc
                time.sleep(0.05)
        raise FlashError(
            "the device never answered a sync. On a board with a USB-serial "
            "bridge, check the cable and that nothing else holds the port; on "
            "one with the built-in USB-serial-JTAG, hold BOOT while tapping "
            f"EN. ({last})"
        )

    def chip_magic(self) -> int:
        return self.command(READ_REG, struct.pack("<I", CHIP_DETECT_MAGIC_REG)).value

    def attach_spi(self, argument: int = 0) -> None:
        """Points the ROM at the flash chip. Required before ANY flash command.

        Found on hardware, not in a document: without it an ESP32-S3 does not
        refuse `SPI_FLASH_MD5`, it simply never answers -- which reads exactly
        like a dead cable. The virtual device used to answer regardless, which
        made it a weaker device than the real one and blessed a flasher that
        hung on first contact with silicon. It now refuses too.

        The ROM wants four bytes of argument and four of padding; the stub
        loader wants only the first four, and this never uses the stub.
        """
        self.command(SPI_ATTACH, struct.pack("<II", argument, 0), timeout=5.0)

    def write_image(
        self, image: bytes, offset: int, block_size: int = FLASH_BLOCK, on_progress=None
    ) -> int:
        blocks = (len(image) + block_size - 1) // block_size
        self.command(FLASH_BEGIN, flash_begin_payload(len(image), blocks, block_size, offset),
                     timeout=30.0)
        for index in range(blocks):
            chunk = image[index * block_size:(index + 1) * block_size]
            chunk = chunk + b"\xff" * (block_size - len(chunk))
            header = struct.pack("<IIII", len(chunk), index, 0, 0)
            self.command(FLASH_DATA, header + chunk, value=checksum(chunk), timeout=10.0)
            if on_progress and index % 16 == 0:
                on_progress((index + 1) / blocks)
        # Stay in the loader: the digest must be read before the part is let go.
        #
        # The answer is not checked. Only the stub loader replies meaningfully
        # here; a ROM either says nothing or refuses, and esptool ignores it for
        # the same reason. Treating a refusal as fatal would abort a flash that
        # has already landed -- and the digest read next is a far stronger
        # check than an acknowledgement could ever be.
        self.command(FLASH_END, struct.pack("<I", 1), check=False, timeout=1.0)
        if on_progress:
            on_progress(1.0)
        return blocks

    def flash_md5(self, offset: int, length: int) -> str:
        response = self.command(SPI_FLASH_MD5, struct.pack("<IIII", offset, length, 0, 0),
                                timeout=30.0)
        return response.body.decode("ascii", "replace").strip()
