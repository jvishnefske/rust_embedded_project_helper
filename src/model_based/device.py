"""Binding the model to a wire, and interpreting it in Python.

The document already says what the machine does and what the channels carry.
It does not say how a MESSAGE becomes an EVENT -- and it must not be guessed
at, because the guess is exactly the sort of thing that looks obvious in the
editor and is wrong on the device. So a ``device`` section states it:

    {"channel": "hatch.command", "event": "cmd_open", "when": "open > 0.5"}

``when`` is an ordinary expression over the message's own fields, so the
decision uses the same arithmetic as everything else in the model and is
checked the same way.

The second half of this module is the ORACLE. ``simulate`` interprets the
machine and these bindings in Python, so that what a real device sends back
can be compared against what the model says it should have sent. That
comparison is the only thing that makes a firmware flash a VERIFICATION rather
than a hopeful upload -- and it is why the interpreter lives here rather than
in a test.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from model_based import expr
from model_based.channels import SCALARS, ChannelSystem, MessageType
from model_based.graph import BlockGraph
from model_based.findings import Finding, sort_findings
from model_based.statemachine import StateMachine, parse_action


class DeviceError(ValueError):
    """Raised for a device binding the model refuses to hold."""


@dataclass(frozen=True, slots=True)
class EspFlash:
    """What the ESP ROM loader and the image builder need, and only they.

    Split out of `Chip` when a second family appeared. Keeping these as fields
    on a flat `Chip` and zeroing them for a non-ESP part looked cheaper and was
    the worse answer, because every one of them has a plausible-looking zero:
    `is_flash_mapped` would quietly answer `False` for every address, `magic=()`
    would quietly mean "identify never matches anything", and `chip_id=0` would
    quietly build an image header for a part that does not exist. None of those
    is an error message. `chip.esp is None` is.
    """

    chip_id: int              # the id in an ESP-IDF image header
    magic: tuple[int, ...]    # values of the chip-detect register, per revision
    hal_feature: str
    flash_offset: int = 0x10000
    #: Address windows the MMU maps from flash. A segment landing in one of
    #: these has to be 64 KiB-aligned in the image, which is the only reason
    #: the image builder needs to know anything about the part's memory map.
    drom: tuple[int, int] = (0, 0)
    irom: tuple[int, int] = (0, 0)

    def is_flash_mapped(self, address: int) -> bool:
        return (
            self.drom[0] <= address < self.drom[1]
            or self.irom[0] <= address < self.irom[1]
        )


@dataclass(frozen=True, slots=True)
class Stm32:
    """What embassy-stm32 and probe-rs need in order to name this part.

    The mirror image of `EspFlash`, and separate for the same reason: a
    default here is a wrong answer that looks like a right one. There is no
    plausible zero for a chip feature name -- `embassy-stm32` refuses to build
    without exactly one -- which is precisely why it belongs in the catalogue
    entry rather than in the generator.
    """

    #: `embassy-stm32`'s per-part cargo feature, e.g. `stm32f407vg`. It also
    #: selects the `memory.x` that crate generates, which is why this project
    #: writes no linker script of its own: two descriptions of one part's
    #: memory map would eventually disagree, and the disagreement would show
    #: up as a board that links and does not boot.
    hal_feature: str
    #: probe-rs's `--chip` name, e.g. `STM32F407VGTx`. Different spelling,
    #: different vocabulary, same part; written down because guessing the
    #: transformation between the two is how a runner ends up naming a
    #: neighbouring die.
    probe_target: str


@dataclass(frozen=True, slots=True)
class MemoryLayout:
    """Where the flash and the RAM are, for a part whose linker script we write.

    The ESP parts do not need this: esp-hal ships `linkall.x` and the layout
    comes with it. A Cortex-M crate is linked against a `memory.x` the project
    supplies, so the numbers have to live somewhere, and the catalogue is the
    only place that already knows which part this is.
    """

    flash_origin: int
    flash_bytes: int
    ram_origin: int
    ram_bytes: int


@dataclass(frozen=True, slots=True)
class PayloadSlot:
    """Where a wasm payload lives on a part running the host firmware.

    A region of flash the application deliberately does not use, so that a
    RUNNING board can be given a new model over the same link its telemetry
    comes out of -- no reset into a ROM loader, no rebuild, no toolchain. The
    numbers differ per part for reasons that are facts about the silicon and
    not preferences: how big a sector is, whether the region is visible in the
    address space, and how much of it an interpreter can actually use.

    `memory_mapped` is the one that changes the host firmware's design rather
    than a constant in it. On a Cortex-M the flash is in the address space, so
    an interpreter parses the module straight out of it and the payload may be
    as large as the slot. On an ESP32-C3 the slot is outside the mapped window
    and is reached through `esp-storage`, which reads into RAM -- so the
    payload has to fit in RAM as well as in flash, and `max_payload` is the
    smaller of the two.
    """

    #: Byte offset of the slot in the part's flash.
    offset: int
    #: Bytes reserved. The payload's header, timer table and wasm all fit here.
    size: int
    #: The erase granularity. A loader may only erase whole multiples of this,
    #: which is why BEGIN takes a size and erases sectors rather than bytes.
    erase_size: int
    #: Whether the region is readable through the CPU's address space.
    memory_mapped: bool
    #: The largest payload this part can actually run, which is not the same as
    #: the largest that fits: see the class docstring.
    max_payload: int
    doc: str = ""

    @property
    def sectors(self) -> int:
        """How many erase units the slot spans."""
        return (self.size + self.erase_size - 1) // self.erase_size

    def erase_span(self, length: int) -> int:
        """Bytes a loader must erase to make room for ``length`` bytes.

        Rounded up to a whole sector, because that is the only thing flash can
        be asked to forget. Erasing only what is needed rather than the whole
        slot is worth the arithmetic: on a 256 KiB slot it is the difference
        between a deploy that pauses for a moment and one that pauses long
        enough for somebody to think it has hung.
        """
        return min(self.size,
                   ((length + self.erase_size - 1) // self.erase_size)
                   * self.erase_size)


@dataclass(frozen=True, slots=True)
class Chip:
    """What the flasher and the image builder need to know about a part."""

    name: str
    #: Which build, flash and attestation route this part takes. Every place
    #: that used to assume "ESP" now dispatches on this, so adding a family is
    #: a branch somebody wrote rather than a default somebody inherited.
    family: str               # "esp" | "stm32"
    target: str               # the Rust target triple
    #: The rustup toolchain that can build for it. The Xtensa parts need the
    #: forked one espup installs, and naming it here is what lets a generated
    #: crate pin it rather than fail with "invalid instruction set".
    toolchain: str = "stable"
    #: How an image gets onto the part. `esp-rom` is the ROM serial loader this
    #: project implements twice (`esp_rom.py` and the browser's flasher);
    #: `probe-rs` is an external tool driving SWD; `none` means this project
    #: does not write the flash and says so rather than implying it does.
    flash_method: str = "esp-rom"
    #: What `verify` opens when no interface is given by the binding.
    default_interface: str = "uart0"
    #: Size limits, so an image too large for the part is caught by the tool
    #: that built it rather than by the tool that writes it. Zero means "not
    #: recorded", which is honest and is what every ESP entry says today.
    flash_bytes: int = 0
    ram_bytes: int = 0
    doc: str = ""
    #: Present exactly when `family == "esp"`.
    esp: EspFlash | None = None
    #: Present exactly when `family == "stm32"`.
    stm32: Stm32 | None = None
    #: Present when this project generates the part's linker script.
    memory: MemoryLayout | None = None
    #: Where a wasm payload may be written on a part running the host
    #: firmware. ``None`` means this loader cannot deploy to this part: no
    #: region of its flash has been set aside, and guessing at one is how a
    #: deploy erases something the application was using.
    payload_slot: PayloadSlot | None = None

    def requires_esp(self) -> EspFlash:
        """The ESP flash description, or a refusal that names the reason.

        Every caller of this is on the ESP ROM loader's path. Reaching it with
        another family is a routing bug, and it should read as one instead of
        computing quietly with zeros.
        """
        if self.esp is None:
            raise DeviceError(
                f"{self.name} is a {self.family} part: it has no ESP flash "
                "description, and this is the ESP ROM loader's path. The "
                "caller should have dispatched on `chip.family` first."
            )
        return self.esp

    def requires_stm32(self) -> Stm32:
        """The STM32 description, or a refusal that names the reason."""
        if self.stm32 is None:
            raise DeviceError(
                f"{self.name} is a {self.family} part: it carries no "
                "embassy-stm32 feature name or probe-rs target, and this is "
                "the STM32 path. The caller should have dispatched on "
                "`chip.family` first."
            )
        return self.stm32

    # Kept so the several call sites that predate the split read the same.
    # They are all inside the image builder, which is ESP-only by definition.
    def is_flash_mapped(self, address: int) -> bool:
        return self.requires_esp().is_flash_mapped(address)

    @property
    def chip_id(self) -> int:
        return self.requires_esp().chip_id

    @property
    def magic(self) -> tuple[int, ...]:
        return self.requires_esp().magic

    @property
    def hal_feature(self) -> str:
        return self.requires_esp().hal_feature

    @property
    def flash_offset(self) -> int:
        return self.requires_esp().flash_offset


#: The parts this can build for. Most have a target rustup ships; the ESP32-S3
#: does not, and is here because its toolchain was installed deliberately. A
#: chip carries the toolchain it needs, so the generated crate can pin it and
#: the difference stops being something a person has to remember.
#:
#: ESP32 and ESP32-S2 are still absent: both are Xtensa, both would work the
#: same way, and neither has been built or flashed here. Listing a part nobody
#: has run is how a catalogue becomes a promise it cannot keep.
#:
#: The STM32F407VG is the first entry here that NO PHYSICAL BOARD HAS ANSWERED
#: FOR. It is listed because it runs under Renode, in CI, on every pull
#: request -- which is a real substrate and a real check, and is still not
#: silicon. Its `doc` says so, `mbsys` prints that string, and the distinction
#: is deliberate rather than an oversight waiting to be tidied away: an
#: emulator does not model the flash controller's lock bits or its BSY flag,
#: so a missing-unlock or missing-erase bug passes there and fails on a desk.
#: The honest reading of this row is "the toolchain, the image and the
#: behaviour are checked; the programming sequence is not".
CHIPS: dict[str, Chip] = {
    c.name: c
    for c in (
        Chip("esp32c3", "esp", "riscv32imc-unknown-none-elf",
             flash_bytes=4 * 1024 * 1024, ram_bytes=400 * 1024,
             esp=EspFlash(5, (0x6921506F, 0x1B31506F, 0x4881606F, 0x4361606F),
                          "esp32c3",
                          drom=(0x3C000000, 0x3C800000),
                          irom=(0x42000000, 0x42800000)),
             payload_slot=PayloadSlot(
                 offset=0x3C0000, size=256 * 1024, erase_size=4096,
                 memory_mapped=False, max_payload=64 * 1024,
                 doc="the last 256 KiB of a 4 MiB part, past every partition "
                     "the image builder writes; not in the MMU's window, so "
                     "esp-storage reads it into RAM and the payload is capped "
                     "at what fits there"),
             doc="RISC-V, single core; the default here because rustup has its target"),
        Chip("esp32c6", "esp", "riscv32imac-unknown-none-elf",
             flash_bytes=4 * 1024 * 1024, ram_bytes=512 * 1024,
             esp=EspFlash(13, (0x2CE0806F,), "esp32c6",
                          drom=(0x42800000, 0x43000000),
                          irom=(0x42000000, 0x42800000)),
             doc="RISC-V with atomics"),
        Chip("esp32h2", "esp", "riscv32imac-unknown-none-elf",
             flash_bytes=4 * 1024 * 1024, ram_bytes=320 * 1024,
             esp=EspFlash(16, (0xD7B73E80,), "esp32h2",
                          drom=(0x42800000, 0x43000000),
                          irom=(0x42000000, 0x42800000)),
             doc="RISC-V, 802.15.4"),
        Chip("esp32s3", "esp", "xtensa-esp32s3-none-elf", toolchain="esp",
             flash_bytes=8 * 1024 * 1024, ram_bytes=512 * 1024,
             esp=EspFlash(9, (0x00000009,), "esp32s3",
                          drom=(0x3C000000, 0x3E000000),
                          irom=(0x42000000, 0x44000000)),
             doc="Xtensa dual core; needs the forked toolchain from espup"),
        Chip("stm32f407vg", "stm32", "thumbv7em-none-eabihf",
             flash_method="probe-rs", flash_bytes=1024 * 1024,
             ram_bytes=128 * 1024,
             stm32=Stm32(hal_feature="stm32f407vg",
                         probe_target="STM32F407VGTx"),
             payload_slot=PayloadSlot(
                 offset=0x0E0000, size=128 * 1024, erase_size=128 * 1024,
                 memory_mapped=True, max_payload=64 * 1024,
                 doc="sector 11, the last of the part's twelve and the only "
                     "128 KiB one, so the slot is exactly one erase unit; it "
                     "is in the CPU's address space at 0x080E0000, so the "
                     "interpreter parses the module straight out of flash "
                     "and never needs a RAM copy of it. The payload is "
                     "capped well under the slot anyway, because linear "
                     "memory has to fit in 128 KiB of SRAM alongside the "
                     "interpreter"),
             # 128 KiB is the CONTIGUOUS SRAM, which is the number that
             # constrains a heap. The part also has 64 KiB of CCM, and it is
             # deliberately not counted here: CCM is not on the AHB bus, the
             # linker script embassy-stm32 generates does not put the heap
             # there, and counting it would turn "the image fits" into a
             # sentence that is arithmetically true and operationally false.
             doc="Cortex-M4F. RUNS UNDER RENODE ONLY -- no physical board has "
                 "answered for this entry. The emulator does not model the "
                 "flash controller's lock bits or its BSY flag, so the "
                 "programming sequence is the one thing CI cannot check"),
    )
}

#: The register esptool reads to identify a part before it knows what it is.
CHIP_DETECT_MAGIC_REG = 0x40001000

#: Parts this RECOGNISES but cannot build for, and why. Recognition is worth
#: having on its own: "that is an ESP32-S3 and here is what it would take" is
#: an answer, and "magic 0x00000009 matches nothing" is a puzzle. The reason
#: is carried with the name so nobody has to go and find out separately.
UNSUPPORTED: dict[int, tuple[str, str]] = {
    0x00F01D83: ("esp32", "Xtensa: needs the forked Rust toolchain from espup"),
    0x000007C6: ("esp32s2", "Xtensa: needs the forked Rust toolchain from espup"),
    0x6F51306F: ("esp32c2", "RISC-V, but untested here; the target is riscv32imc"),
    0x7C41A06F: ("esp32c2", "RISC-V, but untested here; the target is riscv32imc"),
}


def architecture(chip: "Chip") -> str:
    """What the part actually executes, from its own target triple.

    Worth deriving rather than writing down: the report said "the flashed
    RISC-V image" for every chip, two lines under a build stage that said
    `xtensa-esp32s3-none-elf`. The S3 and S2 are Xtensa; only the C and H
    parts are RISC-V. A report that contradicts itself is the one thing the
    evidence chain cannot afford.

    The Arm answers stop where the triple stops. `thumbv7em-none-eabihf` does
    not distinguish a Cortex-M4F from a Cortex-M7F -- both build for it -- so
    naming a core would be inventing the very kind of detail this function
    exists to stop the report inventing. What the triple DOES say is the
    profile and whether floating point is in the ABI, and the second half
    matters: an image built for `eabihf` faults on a part with no FPU.
    """
    if chip.target.startswith("xtensa"):
        return "Xtensa"
    if chip.target.startswith("riscv"):
        return "RISC-V"
    if chip.target.startswith("thumb"):
        return "Arm Cortex-M with FPU" if chip.target.endswith("hf") \
            else "Arm Cortex-M"
    return chip.target.split("-")[0]


def identify_magic(magic: int) -> tuple[str | None, str]:
    """Names the part behind a chip-detect magic value.

    Returns ``(name, note)``. ``name`` is None only when the value matches
    nothing known, which is the one case where "check your wiring" is the
    right advice rather than a guess.
    """
    # `chip.esp`, not `chip.magic`. The chip-detect register is an ESP ROM
    # loader idea and nothing else has one, so the property raises for a part
    # of another family -- by design, since a zero here would quietly mean
    # "identify never matches anything". This loop used to read it for every
    # entry in the catalogue, which was correct while every entry was an ESP
    # part and became a crash the moment one was not: `mbsys` could no longer
    # identify ANY board, because the STM32 row raised before the ESP rows
    # were reached. Dispatching on the family is the fix the `requires_esp`
    # docstring asks for, said here rather than at the call site that noticed.
    for chip in CHIPS.values():
        if chip.esp is not None and magic in chip.esp.magic:
            return chip.name, "supported"
    if magic in UNSUPPORTED:
        name, reason = UNSUPPORTED[magic]
        return name, reason
    return None, (
        "no part known to this tool answers with that value; either it is "
        "newer than this table or the reply was not a chip-detect register"
    )


@dataclass(frozen=True, slots=True)
class InputBinding:
    """A message on ``channel`` raises ``event`` when ``when`` holds."""

    channel: str
    event: str
    when: str = ""
    doc: str = ""


@dataclass(frozen=True, slots=True)
class Timer:
    """An event the passage of time raises, rather than a message.

    Everything a device did used to arrive as bytes: the only way into the
    application was `push(byte, sink)`, and the worked example's "tick" was a
    message with a non-zero field. That works because a test harness sends
    those messages, and it cannot express the ordinary shape of embedded
    control -- a law that runs on a period whether or not anything arrived.

    A block can already declare `rate_hz`, and the generated schedule already
    divides down from a base clock. Nothing connected that to anything that
    runs. This is that connection, said where the model meets the hardware
    rather than inside the graph, because how often the loop is called is a
    property of the deployment and not of the arithmetic.
    """

    event: str
    hz: float
    doc: str = ""

    @property
    def period_ms(self) -> float:
        return 1000.0 / self.hz if self.hz else 0.0


@dataclass(frozen=True)
class Compute:
    """When the block graph runs, and where its inputs come from.

    Deliberately built from vocabulary the binding already has -- an event, and
    fields of the message that raised it -- rather than a new scheduling
    concept. A control law is a thing that runs when something arrives, and the
    binding already knows how to say that.

    Order on the device is: the graph computes from the message, then the
    machine reacts, then telemetry is published. So telemetry can read the
    graph's fresh outputs and the machine's new state in the same frame, which
    is the only ordering where a published sample is self-consistent.
    """

    on: str
    #: graph input port -> field of the message that raised the event
    inputs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Telemetry:
    """What the device sends back, and where each field comes from.

    Every field of the message must be given an expression over the machine's
    variables, plus two the runtime supplies: ``state`` (the state's ordinal)
    and ``seq`` (messages published so far). A field with no expression would
    be sent as an unexplained zero.
    """

    channel: str
    fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Tuning:
    """Parameters a running device will accept a new value for.

    Changing a gain means regenerating, recompiling and reflashing -- about a
    minute -- which is long enough that nobody tunes a loop that way. Both
    LabVIEW and Simulink answer this with a live path to the running target,
    and it is the centrepiece of each one's hardware story.

    This is that path, said in the model's own vocabulary: an ordinary inbound
    channel whose fields name block parameters instead of raising an event. It
    therefore inherits the framing, the fixed-size layout and the exact
    saturating conversion the wire already has, and it works on any transport
    a node can carry rather than only down a serial cable.

    Only what is named here is tunable. A device that accepted writes to
    anything would have a surface nobody could review; this way the surface is
    a list somebody wrote down, and it is in the diff.
    """

    channel: str
    #: message field -> ``"<block>.<parameter>"``
    fields: dict[str, str] = field(default_factory=dict)

    def targets(self) -> dict[str, tuple[str, str]]:
        """Each field's block and parameter, for the fields that parse."""
        out: dict[str, tuple[str, str]] = {}
        for name, target in self.fields.items():
            block, _, param = target.partition(".")
            if block and param:
                out[name] = (block, param)
        return out


#: How the model's messages leave the part.
#:
#: ``uart0`` is the peripheral UART on its default pins, which needs a
#: USB-serial bridge wired to them. ``usb-serial-jtag`` is the controller built
#: into every RISC-V ESP32, which is the same cable the ROM loader flashes
#: over -- one lead, no bridge, and no pins used up.
#:
#: The choice is not cosmetic: a board plugged in by its native USB port and
#: flashed with a UART0 firmware boots fine, flashes fine, verifies its digest
#: fine, and then says nothing at all, because its output is going to two pins
#: nobody is listening to.
#: Which byte-stream interface each family's generator can actually emit.
#:
#: Family-scoped rather than global, because "the model names an interface the
#: generator ignores" is a silent wrong answer: a binding asking for USB on a
#: part whose generator only writes a UART would produce a firmware that runs
#: perfectly and says nothing into the socket somebody is watching, which is
#: indistinguishable from a firmware that crashed.
#:
#: `stm32` offers only `uart0` today, and that is a statement about this
#: project rather than about the silicon: `embassy_stm32::usart` implements
#: the blocking `embedded_io` traits `hal.rs` binds to, and `embassy-usb`'s
#: `CdcAcmClass` is async-only and has not been made to. Adding it means doing
#: that work, not adding a string here.
INTERFACES_BY_FAMILY: dict[str, tuple[str, ...]] = {
    "esp": ("uart0", "usb-serial-jtag"),
    "stm32": ("uart0",),
}

#: Every interface any family offers. Kept for the schema and for messages.
INTERFACES = tuple(sorted({
    name for offered in INTERFACES_BY_FAMILY.values() for name in offered
}))


@dataclass
class DeviceBinding:
    chip: str = "esp32c3"
    machine: str = ""
    baud: int = 115200
    interface: str = "uart0"
    inputs: list[InputBinding] = field(default_factory=list)
    #: Events the passage of time raises. A control law that runs on a period
    #: whether or not anything arrived cannot be said any other way.
    timers: list[Timer] = field(default_factory=list)
    compute: Compute | None = None
    telemetry: Telemetry | None = None
    #: Which participant of the channel system this part is. Frames from
    #: several nodes are one stream to whoever is watching, so a reading is
    #: only useful if it says where it came from.
    node: str = ""
    #: Parameters this device will accept a new value for while running.
    tuning: Tuning | None = None
    #: Where a peer listens on an I2C bus. Seven-bit, as the trait takes it.
    #: Only the controller side of an I2C link can be generated: the traits
    #: the ecosystem agreed on model no I2C target.
    i2c_address: int = 0x42

    @property
    def chip_spec(self) -> Chip:
        try:
            return CHIPS[self.chip]
        except KeyError:
            raise DeviceError(
                f"unknown chip {self.chip!r}; known: {', '.join(sorted(CHIPS))}"
            ) from None


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

#: The names the runtime binds in a telemetry expression, on top of the
#: machine's own variables.
#:
#: ``node`` and ``uptime_ms`` are what make a reading mean something once more
#: than one part is reporting: without the first, two nodes publishing the
#: same message type are indistinguishable, and without the second their
#: samples cannot be put on one timeline.
RUNTIME_VARIABLES = ("state", "seq", "node", "uptime_ms")


def validate_device(
    binding: DeviceBinding,
    machines: list[StateMachine],
    channels: ChannelSystem | None,
    blocks: "BlockGraph | None" = None,
) -> list[Finding]:
    findings: list[Finding] = []

    machine = next((m for m in machines if m.name == binding.machine), None)
    seen_timers: set[str] = set()
    for index, timer in enumerate(binding.timers):
        subject = f"timers[{index}]"
        if machine is not None and timer.event not in machine.event_names():
            findings.append(Finding(
                "ERROR", "unknown-event", subject,
                f"raises {timer.event!r}, which is not an event of "
                f"{binding.machine!r}",
            ))
        if timer.hz <= 0:
            findings.append(Finding(
                "ERROR", "bad-rate", subject,
                f"{timer.hz:g} Hz is not a rate; a timer that never fires "
                f"raises nothing",
            ))
        if timer.event in seen_timers:
            findings.append(Finding(
                "ERROR", "duplicate-timer", subject,
                f"{timer.event!r} is already raised by another timer, so the "
                f"period it runs at would depend on which one you read",
            ))
        seen_timers.add(timer.event)
        if any(item.event == timer.event for item in binding.inputs):
            findings.append(Finding(
                "WARNING", "event-from-two-sources", subject,
                f"{timer.event!r} is raised both by this timer and by an "
                f"arriving message, so the model runs at the period plus "
                f"whatever arrives",
            ))

    if binding.interface not in INTERFACES:
        findings.append(Finding(
            "ERROR", "unknown-interface", binding.interface,
            f"not an interface; known: {', '.join(INTERFACES)}",
        ))
    if binding.chip not in CHIPS:
        findings.append(Finding(
            "ERROR", "unknown-chip", binding.chip,
            f"not a supported part; known: {', '.join(sorted(CHIPS))}",
        ))
    else:
        family = CHIPS[binding.chip].family
        offered = INTERFACES_BY_FAMILY.get(family, ())
        if binding.interface in INTERFACES and binding.interface not in offered:
            findings.append(Finding(
                "ERROR", "unsupported-interface", binding.interface,
                f"{binding.chip} is a {family} part and this project can only "
                f"generate {', '.join(offered) or 'nothing'} for it. The "
                "binding would otherwise produce a firmware that runs and says "
                "nothing into the port you are watching.",
            ))

    machine = next((m for m in machines if m.name == binding.machine), None)
    if machine is None:
        findings.append(Finding(
            "ERROR", "unknown-machine", binding.machine or "(none)",
            "the device runs one machine, and this names none of the document's",
        ))

    types = channels.types_by_name() if channels else {}
    by_topic = channels.channels_by_name() if channels else {}

    for index, item in enumerate(binding.inputs):
        subject = f"inputs[{index}]"
        channel = by_topic.get(item.channel)
        if channel is None:
            findings.append(Finding(
                "ERROR", "unknown-channel", subject,
                f"{item.channel!r} is not a declared channel",
            ))
        if machine is not None and item.event not in machine.event_names():
            findings.append(Finding(
                "ERROR", "unknown-event", subject,
                f"{item.event!r} is not an event of {machine.name!r}",
            ))
        if channel is not None and item.when:
            message = types.get(channel.type)
            fields = [f.name for f in message.fields] if message else []
            try:
                node = expr.parse(item.when)
                if expr.typecheck(node, fields) != "bool":
                    findings.append(Finding(
                        "ERROR", "condition-not-boolean", subject,
                        f"{item.when!r} is a number; it has to be a condition",
                    ))
            except expr.ExprError as exc:
                findings.append(Finding("ERROR", "bad-condition", subject, str(exc)))
        elif (channel is not None and not item.when
                and sum(1 for other in binding.inputs
                        if other.channel == item.channel) > 1):
            # Only worth saying when the channel carries OTHER bindings: an
            # unconditional one fires for every message, so its conditional
            # siblings are reached only by the order they are declared in. A
            # channel that means one event is not a mistake, and warning about
            # it fires on the simplest binding anybody could write.
            findings.append(Finding(
                "WARNING", "unconditional-input", subject,
                f"every message on {item.channel} raises {item.event}, so the "
                "other bindings on it are reached only by declaration order",
            ))

    if binding.compute is not None:
        subject = "compute"
        if blocks is None or not blocks.blocks:
            findings.append(Finding(
                "ERROR", "no-graph", subject,
                "the device is told to run a block graph and the document has "
                "none",
            ))
        else:
            if machine is not None and binding.compute.on not in machine.event_names():
                findings.append(Finding(
                    "ERROR", "unknown-event", subject,
                    f"{binding.compute.on!r} is not an event of {machine.name!r}",
                ))
            raiser = next((i for i in binding.inputs
                           if i.event == binding.compute.on), None)
            timed = any(t.event == binding.compute.on for t in binding.timers)
            if raiser is None and not timed:
                findings.append(Finding(
                    "ERROR", "uncaused-compute", subject,
                    f"nothing raises {binding.compute.on!r} -- no message "
                    "binding and no timer -- so the graph would never run",
                ))
            for port in blocks.inputs:
                if port not in binding.compute.inputs:
                    findings.append(Finding(
                        "ERROR", "unbound-input", f"compute.{port}",
                        "the graph reads it and nothing supplies it; a control "
                        "law with an unbound input computes from a zero nobody "
                        "chose",
                    ))
            message_fields: set[str] = set()
            if raiser is not None and channels is not None:
                channel = channels.channels_by_name().get(raiser.channel)
                if channel is not None:
                    message_fields = {
                        f.name for f in channels.types_by_name()[channel.type].fields
                    }
            # When a TIMER raises the compute there is no triggering message,
            # so the sources are read out of whatever arrived last -- the
            # union of the fields of every message this device subscribes to.
            # That namespace was known only to the code generator, which
            # searched it and raised a bare `StopIteration` into the
            # verification report when it found nothing. So a misspelled
            # source validated clean, passed `check` (scenarios drive the
            # graph directly and never exercise the binding at all), and
            # surfaced as "generator raised StopIteration".
            #
            # The reasoning is already written down one finding above, for a
            # port with no source at all: a law with an unbound input computes
            # from a zero nobody wrote. A source that names nothing is the
            # same fault spelled differently -- `retained.get(source, 0.0)`.
            retained: set[str] = set(message_fields)
            if channels is not None and not message_fields:
                for item in binding.inputs:
                    channel = channels.channels_by_name().get(item.channel)
                    if channel is None:
                        continue
                    message = channels.types_by_name().get(channel.type)
                    if message is not None:
                        retained |= {f.name for f in message.fields}
            for port, source in binding.compute.inputs.items():
                if port not in blocks.inputs:
                    findings.append(Finding(
                        "ERROR", "unknown-graph-input", f"compute.{port}",
                        f"the graph has no input {port!r}; it has "
                        f"{', '.join(blocks.inputs) or 'none'}",
                    ))
                if message_fields and source not in message_fields:
                    findings.append(Finding(
                        "ERROR", "unknown-field", f"compute.{port}",
                        f"reads {source!r}, which the triggering message does "
                        f"not carry ({', '.join(sorted(message_fields))})",
                    ))
                elif not message_fields and source not in retained:
                    findings.append(Finding(
                        "ERROR", "unknown-field", f"compute.{port}",
                        f"reads {source!r}, which no message this device "
                        f"subscribes to carries, so it would be read as zero "
                        f"on every tick -- a law computing from a number "
                        f"nobody wrote. "
                        + (f"The messages here carry "
                           f"{', '.join(sorted(retained))}" if retained else
                           "This device subscribes to nothing, so there is "
                           "nothing for a timer-driven compute to read"),
                    ))

    # Nothing looked at `tuning` at all, and every way of getting it wrong
    # was invisible at every gate this project has. A misspelled channel
    # emits no dispatch; a misspelled field key matches nothing; a target
    # without a dot is dropped by `targets()`. The device then accepts the
    # channel, publishes it, documents it -- and ignores every frame written
    # to it, while `validate`, `check` and `generate` all say nothing.
    #
    # And `verify` cannot help: `DeviceRun.apply_tuning` uses the same
    # channel guard, the same `targets()` and the same "skip a field that is
    # not in the message", so the oracle is wrong identically and the frames
    # agree. Both halves reading the same unvalidated string is the shape
    # `clamped_in` exists for, and inspection is the only thing that catches
    # it.
    # `timers[].hz <= 0` was refused and its siblings were not, so a baud of
    # zero and a negative channel rate both validated clean -- and a rate of
    # zero divides straight through the bus-load arithmetic and the schedule.
    if binding.baud <= 0:
        findings.append(Finding(
            "ERROR", "bad-rate", "baud",
            f"{binding.baud:g} is not a baud rate"))

    if binding.tuning is not None:
        subject = "tuning"
        channel = by_topic.get(binding.tuning.channel)
        if channel is None:
            findings.append(Finding(
                "ERROR", "unknown-channel", subject,
                f"{binding.tuning.channel!r} is not a declared channel, so "
                f"nothing would ever be tuned: the generated device emits no "
                f"handler for a channel it does not have"
                + (f"; there is {', '.join(sorted(by_topic))}"
                   if by_topic else ""),
            ))
        message = None
        if channel is not None and channels is not None:
            message = channels.types_by_name().get(channel.type)
        for name, target in binding.tuning.fields.items():
            if message is not None and name not in {f.name for f in message.fields}:
                findings.append(Finding(
                    "ERROR", "unknown-field", f"{subject}.{name}",
                    f"{binding.tuning.channel!r} carries no field {name!r}, so "
                    f"a frame on it would leave this parameter alone; it "
                    f"carries {', '.join(f.name for f in message.fields)}",
                ))
            block, dot, param = target.partition(".")
            if not (block and dot and param):
                findings.append(Finding(
                    "ERROR", "bad-tuning-target", f"{subject}.{name}",
                    f"{target!r} is not a `<block>.<parameter>`, so it is "
                    f"silently dropped and this field tunes nothing",
                ))
                continue
            if blocks is None:
                continue
            instance = blocks.by_id().get(block)
            if instance is None:
                findings.append(Finding(
                    "ERROR", "unknown-block", f"{subject}.{name}",
                    f"tunes {block!r}, which is not a block in this graph"
                    + (f"; there is {', '.join(sorted(b.id for b in blocks.blocks))}"
                       if blocks.blocks else ""),
                ))
            elif param not in instance.params:
                findings.append(Finding(
                    "ERROR", "unknown-parameter", f"{subject}.{name}",
                    f"{block!r} has no parameter {param!r}"
                    + (f"; it has {', '.join(sorted(instance.params))}"
                       if instance.params else " (it has none)"),
                ))

    # A node identity that names nothing became ordinal 0 -- the identity of
    # whichever node happens to be first. A fleet flashed from documents that
    # differ only in `node` would then all report as the same one, and the
    # telemetry field that exists so a reading can say where it came from
    # would lie. Silent in the oracle too, by the same `if ... else 0`.
    if binding.node and channels is not None:
        names = [n.name for n in channels.nodes]
        if binding.node not in names:
            findings.append(Finding(
                "ERROR", "unknown-node", "node",
                f"{binding.node!r} is not a node of this document, so this "
                f"part would report the identity of whichever node is first"
                + (f"; there is {', '.join(names)}" if names else
                   " (the document declares none)"),
            ))

    if binding.telemetry is None:
        findings.append(Finding(
            "WARNING", "no-telemetry", binding.machine or "device",
            "the device sends nothing back, so nothing about it can be verified",
        ))
    elif machine is not None:
        channel = by_topic.get(binding.telemetry.channel)
        if channel is None:
            findings.append(Finding(
                "ERROR", "unknown-channel", "telemetry",
                f"{binding.telemetry.channel!r} is not a declared channel",
            ))
        else:
            message = types.get(channel.type)
            known = [*machine.variable_names(), *RUNTIME_VARIABLES,
                     *(blocks.outputs if blocks and binding.compute else [])]
            declared = set(binding.telemetry.fields)
            for f in (message.fields if message else ()):
                if f.name not in declared:
                    findings.append(Finding(
                        "ERROR", "unmapped-field", f"telemetry.{f.name}",
                        "has no expression, so it would be sent as an unexplained zero",
                    ))
            for name, source in binding.telemetry.fields.items():
                if message and name not in {f.name for f in message.fields}:
                    findings.append(Finding(
                        "ERROR", "unknown-field", f"telemetry.{name}",
                        f"{message.name} has no field {name!r}",
                    ))
                try:
                    if expr.typecheck(expr.parse(source), known) != "float":
                        findings.append(Finding(
                            "ERROR", "field-not-numeric", f"telemetry.{name}",
                            f"{source!r} is a condition, not a number",
                        ))
                except expr.ExprError as exc:
                    findings.append(Finding(
                        "ERROR", "bad-field", f"telemetry.{name}", str(exc)
                    ))

    return sort_findings(findings)


# --------------------------------------------------------------------------
# The oracle
# --------------------------------------------------------------------------


class MachineRun:
    """The modelled machine, interpreted.

    Deliberately a direct reading of the table rather than a clever one: rows
    in declaration order, first satisfied guard wins, exit / actions / entry in
    that order. If this and the generated Rust disagree, one of them is wrong,
    and that disagreement is the whole point of running both.
    """

    def __init__(self, machine: StateMachine) -> None:
        self.machine = machine
        self.state = machine.initial
        self.variables = {
            v.name: expr.single(float(v.initial)) for v in machine.variables
        }
        #: What the graph computed this tick. Held apart from `variables` so
        #: that an action assigning to one is a bug the interpreter cannot
        #: express, matching the generated table, which only reads them.
        self.inputs = {name: 0.0 for name in machine.inputs}
        self.dispatched = 0
        self.start()

    def start(self) -> None:
        """Runs the initial state's entry actions.

        A machine enters its initial state on the way up, and entering a state
        is what runs its `on_entry` -- the generated table has said so since it
        was written, in a `start` nothing called. So the setup of the initial
        state never happened, in the interpreter or on the part, and the two
        being wrong the same way is exactly what frame comparison cannot see.
        """
        initial = next(
            (s for s in self.machine.states if s.name == self.state), None)
        if initial is not None:
            self._run(initial.on_entry)

    @property
    def scope(self) -> dict[str, float]:
        return {**self.variables, **self.inputs}

    def dispatch(self, event: str) -> bool:
        for row in self.machine.rows_for(self.state, event):
            if row.guard and not expr.evaluate(
                self.machine.read(row.guard), self.scope, precision="single"
            ):
                continue
            if row.internal:
                self._run(row.actions)
                self.dispatched += 1
                return True
            leaving = next(s for s in self.machine.states if s.name == self.state)
            self._run(leaving.on_exit)
            self._run(row.actions)
            self.state = row.target
            entering = next(s for s in self.machine.states if s.name == self.state)
            self._run(entering.on_entry)
            self.dispatched += 1
            return True
        return False

    def _run(self, actions) -> None:
        for action in actions:
            assignment = parse_action(action)
            # Reads see the inputs; writes land only in `variables`, which is
            # what makes an input read-only here as well as in the Rust.
            self.variables[assignment.target] = float(
                expr.evaluate(self.machine.read(assignment.expression),
                              self.scope, precision="single")
            )

    @property
    def state_ordinal(self) -> int:
        return self.machine.state_names().index(self.state)


def field_range(ty: str) -> tuple[int, int]:
    bits = SCALARS[ty] * 8
    if ty.startswith("u"):
        return 0, (1 << bits) - 1
    return -(1 << (bits - 1)), (1 << (bits - 1)) - 1


def _coerce(value: float, ty: str) -> Any:
    """A field's value as it will survive the wire, not as Python holds it.

    This has to be exactly what the generated Rust does, and for a long time
    it was not: it wrapped, which is C's rule, while Rust's `as` from a float
    SATURATES and sends NaN to zero. A value that left the field's range was
    therefore reported as one number by the model and a different one by the
    part -- two wrong answers to the same question, in the machinery that
    exists to prove the two agree.

    Verified against the compiler rather than the reference: see
    `tests/test_wire_conversion.py`, which runs both and compares.
    """
    if ty == "bool":
        return bool(value)
    if ty in ("f32", "f64"):
        return expr.single(value) if ty == "f32" else value
    if value != value:                       # NaN, which Rust sends to zero
        return 0
    low, high = field_range(ty)
    if value <= low:
        return low
    if value >= high:
        return high
    return int(value)                        # truncates toward zero, as Rust does


class DeviceRun:
    """The whole device, interpreted: messages in, telemetry out."""

    def __init__(
        self,
        binding: DeviceBinding,
        machines: list[StateMachine],
        channels: ChannelSystem,
        blocks: BlockGraph | None = None,
        kinds: dict | None = None,
    ) -> None:
        machine = next(m for m in machines if m.name == binding.machine)
        self.binding = binding
        self.channels = channels
        self.run = MachineRun(machine)
        self.seq = 0
        #: Telemetry values that did not fit the field they were published
        #: in. Empty is the only good answer.
        self.clamped: list[dict[str, Any]] = []
        # The width the sequence counter wraps at: whichever integer field
        # publishes it, mirroring what the generator declares.
        self._seq_ty = "u32"
        if binding.telemetry is not None and channels is not None:
            carrier = channels.types_by_name()[
                channels.channels_by_name()[binding.telemetry.channel].type]
            widths = {f.name: f.ty for f in carrier.fields}
            for field, source in binding.telemetry.fields.items():
                if source.strip() == "seq" and widths.get(field, "")[:1] in "ui":
                    self._seq_ty = widths[field]
                    break
        # The graph runs here too, for the same reason the machine does: what
        # the device will compute has to be predictable, or the comparison at
        # the end of the chain has nothing to compare against.
        self.graph = None
        self.outputs: dict[str, float] = {}
        if binding.compute is not None and blocks is not None and blocks.blocks:
            from model_based.blocks import catalogue
            from model_based.graph import BlockRun, resolve

            self.graph = BlockRun(blocks, resolve(blocks, kinds or catalogue()))
            self.outputs = {name: 0.0 for name in blocks.outputs}

        #: Which participant this is, as an ordinal, so a telemetry field can
        #: carry it. Frames from several nodes are one stream to whoever is
        #: watching, and a reading that cannot say where it came from is not a
        #: reading.
        names = [n.name for n in channels.nodes]
        self.node_ordinal = names.index(binding.node) if binding.node in names else 0
        #: Milliseconds since the part started, advanced by the timers. The
        #: device reads a clock; the oracle counts periods, which is the same
        #: number for a device that keeps up with its own schedule.
        self.uptime_ms = 0.0
        #: The last message on the channel the control law reads from. A timer
        #: raises its event with no message behind it, so the graph runs on the
        #: freshest sample there is -- the same retention the generated `App`
        #: does with its `last` field.
        self.retained: dict[str, float] = {}

    def events_for(self, topic: str, message: dict[str, float]) -> list[str]:
        """Which events a message raises, in the order the bindings declare."""
        raised = []
        for item in self.binding.inputs:
            if item.channel != topic:
                continue
            if not item.when or expr.evaluate_source(
                item.when, message, precision="single"
            ):
                raised.append(item.event)
        return raised

    def tune(self, block: str, param: str, value: float) -> None:
        """Writes one block parameter, as an inbound tuning frame would.

        `_env` reads a block's parameters afresh every step, so replacing the
        instance takes effect on the next one -- which is exactly what writing
        the generated struct's `pub f32` field does on the part.
        """
        from dataclasses import replace

        if self.graph is None or block not in self.graph.blocks:
            raise DeviceError(f"no block {block!r} to tune")
        instance = self.graph.blocks[block]
        if param not in instance.params:
            raise DeviceError(
                f"block {block!r} has no parameter {param!r}; it has "
                f"{', '.join(sorted(instance.params)) or 'none'}")
        self.graph.blocks[block] = replace(
            instance, params={**instance.params, param: expr.single(float(value))})

    def apply_tuning(self, topic: str, message: dict[str, float]) -> bool:
        """Applies a tuning frame. True when this topic is the tuning channel."""
        tuning = self.binding.tuning
        if tuning is None or tuning.channel != topic:
            return False
        for name, (block, param) in tuning.targets().items():
            if name in message:
                self.tune(block, param, float(message[name]))
        return True

    def tick(self, event: str) -> list[dict[str, Any]]:
        """One timer expiry.

        Unlike a delivered message, a tick publishes whether or not the
        machine moved. A sample is not a state change: a node reporting a
        steady reading is the normal case for a sensor, and a device that only
        spoke when something happened would be indistinguishable from one that
        had stopped.
        """
        timer = next((t for t in self.binding.timers if t.event == event), None)
        if timer is None:
            raise DeviceError(
                f"no timer raises {event!r}; there is "
                f"{', '.join(t.event for t in self.binding.timers) or 'none'}")
        self.uptime_ms += timer.period_ms
        if (self.graph is not None and self.binding.compute is not None
                and event == self.binding.compute.on):
            inputs = {
                port: float(self.retained.get(source, 0.0))
                for port, source in self.binding.compute.inputs.items()
            }
            self.outputs = self.graph.step(**inputs)
        for name in self.run.machine.inputs:
            self.run.inputs[name] = float(self.outputs.get(name, 0.0))
        self.run.dispatch(event)
        return [self.telemetry()] if self.binding.telemetry is not None else []

    def deliver(self, topic: str, message: dict[str, float]) -> list[dict[str, Any]]:
        """Delivers one message and returns the telemetry it produces."""
        if self.apply_tuning(topic, message):
            return []
        self.retained.update({k: float(v) for k, v in message.items()})
        out = []
        for event in self.events_for(topic, message):
            # Graph first, then the machine, then publish -- the order the
            # generated device uses, and the only one where a published sample
            # is consistent with itself.
            if (self.graph is not None and self.binding.compute is not None
                    and event == self.binding.compute.on):
                inputs = {
                    port: float(message.get(source, 0.0))
                    for port, source in self.binding.compute.inputs.items()
                }
                self.outputs = self.graph.step(**inputs)
            # Hand the graph's outputs to the machine before it reacts, in the
            # same order and by the same copy the generated `dispatch` makes.
            for name in self.run.machine.inputs:
                self.run.inputs[name] = float(self.outputs.get(name, 0.0))
            if self.run.dispatch(event):
                out.append(self.telemetry())
        return out

    def telemetry(self) -> dict[str, Any]:
        """What the device should publish right now."""
        assert self.binding.telemetry is not None
        channel = self.channels.channels_by_name()[self.binding.telemetry.channel]
        message: MessageType = self.channels.types_by_name()[channel.type]
        env = dict(self.run.variables)
        env.update({name: float(value) for name, value in self.outputs.items()})
        env["state"] = float(self.run.state_ordinal)
        env["seq"] = float(self.seq)
        env["node"] = float(self.node_ordinal)
        env["uptime_ms"] = float(self.uptime_ms)
        # The counter lives at the width of the field that carries it, exactly
        # as the generated struct does. Held wider it would saturate at that
        # field's maximum and stop counting, which is the one thing a sequence
        # number must not do.
        self.seq = (self.seq + 1) % (1 << (SCALARS[self._seq_ty] * 8))
        values: dict[str, Any] = {}
        for f in message.fields:
            source = self.binding.telemetry.fields.get(f.name, "0")
            computed = float(expr.evaluate_source(source, env, precision="single"))
            values[f.name] = _coerce(computed, f.ty)
            # A clamp is the model publishing a number it did not compute, and
            # the part cannot notice: it has only the clamped value. The
            # oracle is the one that knows what was meant, so it is the one
            # that has to say. Comparing frames will not catch it -- both
            # halves clamp the same way, on purpose, so they agree on the
            # wrong answer.
            if f.ty not in ("f32", "f64", "bool") and computed == computed:
                low, high = field_range(f.ty)
                if computed < low or computed > high:
                    self.clamped.append({
                        "field": f.name, "ty": f.ty,
                        "computed": computed, "published": values[f.name],
                        "frame": self.seq,
                    })
        return values


# --------------------------------------------------------------------------
# JSON
# --------------------------------------------------------------------------


def device_from_dict(doc: dict[str, Any]) -> DeviceBinding:
    telemetry = doc.get("telemetry")
    tuning = doc.get("tuning")
    return DeviceBinding(
        chip=doc.get("chip", "esp32c3"),
        machine=doc.get("machine", ""),
        baud=int(doc.get("baud", 115200)),
        interface=doc.get("interface", "uart0"),
        inputs=[
            InputBinding(
                channel=i["channel"], event=i["event"],
                when=i.get("when", ""), doc=i.get("doc", ""),
            )
            for i in doc.get("inputs", [])
        ],
        timers=[
            Timer(event=t["event"], hz=float(t["hz"]), doc=t.get("doc", ""))
            for t in doc.get("timers", [])
        ],
        compute=Compute(
            on=doc["compute"]["on"],
            inputs=dict(doc["compute"].get("inputs", {})),
        ) if doc.get("compute") else None,
        telemetry=Telemetry(
            channel=telemetry["channel"], fields=dict(telemetry.get("fields", {}))
        ) if telemetry else None,
        node=doc.get("node", ""),
        i2c_address=int(doc.get("i2c_address", 0x42)),
        tuning=Tuning(
            channel=tuning["channel"], fields=dict(tuning.get("fields", {}))
        ) if tuning else None,
    )


def device_to_dict(binding: DeviceBinding) -> dict[str, Any]:
    out: dict[str, Any] = {
        "chip": binding.chip,
        "machine": binding.machine,
        "baud": binding.baud,
        "interface": binding.interface,
        "inputs": [
            {"channel": i.channel, "event": i.event,
             **({"when": i.when} if i.when else {}),
             **({"doc": i.doc} if i.doc else {})}
            for i in binding.inputs
        ],
    }
    if binding.timers:
        out["timers"] = [
            {"event": t.event, "hz": t.hz, **({"doc": t.doc} if t.doc else {})}
            for t in binding.timers
        ]
    if binding.compute is not None:
        out["compute"] = {"on": binding.compute.on,
                          "inputs": dict(binding.compute.inputs)}
    if binding.telemetry is not None:
        out["telemetry"] = {
            "channel": binding.telemetry.channel,
            "fields": dict(binding.telemetry.fields),
        }
    if binding.node:
        out["node"] = binding.node
    if binding.i2c_address != 0x42:
        out["i2c_address"] = binding.i2c_address
    if binding.tuning is not None:
        out["tuning"] = {
            "channel": binding.tuning.channel,
            "fields": dict(binding.tuning.fields),
        }
    return out
