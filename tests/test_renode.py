"""Renode as a substrate, checked without Renode.

Almost nothing here needs the simulator, and that is deliberate rather than a
compromise. The three things this integration can get wrong and not notice are
all decidable offline: a socket terminal that opens with telnet negotiation and
corrupts the first frame, a platform description more generous than the part it
claims to model, and a `Link` that loses bytes. The first two are text, and the
third is a socket an ordinary test can stand up for itself.

So the only case that needs `renode` on PATH is the one that cannot be faked:
that a machine built from this description actually boots an ELF. It skips
here, with the exact words CI greps for, and CI runs it.

The one thing none of this can check is silicon. Renode's `flash` is a
`MappedMemory` that accepts a write whatever the flash controller's lock bits
say and never asserts BSY, so firmware that forgets to unlock or erase passes
every test below and fails on a bench. `renode.py`'s docstring says so at
length; this note is here because a test file is where somebody looks for the
list of things that are covered.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import socket
import socketserver
import struct
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

import model_based
from model_based.device import CHIPS, Chip, DeviceError, MemoryLayout, Stm32
from model_based.renode import (
    MACHINE_NAME,
    RENODE_TARBALL,
    RENODE_VERSION,
    UART_PERIPHERAL,
    Renode,
    RenodeLink,
    free_port,
    install_hint,
    platform_attributes,
    platform_description,
    platform_disagreements,
    renode_binary,
    script_for,
    target_chip,
)
from model_based.stm32 import DEFAULT_USART, flat_image

ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "examples" / "sensor-node.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: What Renode's own `platforms/cpus/stm32f4.repl` says, at the pinned
#: version. Written down so the test that rejects them is a comparison against
#: a recorded fact rather than against two magic numbers.
RENODE_BUNDLED_FLASH = 0x200000      # 2 MiB: the biggest part in the family
RENODE_BUNDLED_SRAM = 0x40000        # 256 KiB: likewise
RENODE_BUNDLED_SYSTICK = 72_000_000  # and a clock this firmware never sets up

#: The datasheet's numbers for the part actually being modelled.
REAL_FLASH = 0x100000                # 1 MiB
REAL_SRAM = 0x20000                  # 128 KiB, contiguous, CCM excluded
HSI_HZ = 16_000_000                  # `embassy_stm32::init(Default::default())`


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def a_script() -> str:
    return script_for(Path("/tmp/firmware.elf"), 40001, monitor_port=40002)


def monitor_number(reply: str) -> int:
    """The number in a Monitor reply, as a number.

    The Monitor prints in hex and pads to the width of the underlying type, so
    `sysbus.flash Size` answers `0x0000000000100000`. Comparing against a
    rendered decimal never matches, and comparing a SUBSTRING of the rendering
    matches far too much -- `0x1000000`, sixteen times too large, contains the
    same digits. So it is parsed and compared as an integer.
    """
    match = re.search(r"0[xX][0-9a-fA-F]+", reply)
    if match is None:
        raise AssertionError(f"no number in the Monitor's reply: {reply!r}")
    return int(match.group(0), 16)


def socket_terminal_arguments(script: str) -> list[str]:
    """The tokens of the `CreateServerSocketTerminal` line, parsed not grepped."""
    for line in script.splitlines():
        if line.startswith("emulation CreateServerSocketTerminal"):
            return shlex.split(line)
    raise AssertionError("the script does not open a socket terminal at all")


def refuses_telnet_negotiation(script: str) -> bool:
    """Whether the script's socket terminal is told not to negotiate.

    A named predicate rather than an inline assertion, so the test below can
    show it answering `False` for a script with the argument dropped. An
    assertion nobody has watched fail is not evidence that it would.
    """
    arguments = socket_terminal_arguments(script)
    return len(arguments) == 5 and arguments[4] == "false"


def trivial_cortex_m_elf(
    stack_top: int = 0x20000000 + REAL_SRAM, base: int = 0x08000000
) -> bytes:
    """A whole ARM ELF that boots and then spins, in eighty-four bytes of header.

    Hand-built rather than compiled, because the thing being tested is that the
    platform description boots SOMETHING -- and a fixture that needs a
    cross-compiler could only ever skip on the machines that most need the
    check. The image is the two words every Cortex-M starts from, an initial
    stack pointer and a reset vector, followed by `b .`.

    The stack pointer defaults to the top of the SRAM this package's `.repl`
    describes, which is also the assertion: on Renode's bundled 256 KiB
    description this address would be in the middle of RAM and prove nothing.
    """
    body = struct.pack("<II", stack_top, base + 8 + 1) + b"\xfe\xe7"  # thumb `b .`
    body += b"\x00" * ((4 - len(body) % 4) % 4)
    header = b"\x7fELF" + bytes([1, 1, 1, 0]) + b"\x00" * 8
    header += struct.pack(
        "<HHIIIIIHHHHHH",
        2,            # e_type: ET_EXEC
        40,           # e_machine: EM_ARM
        1,            # e_version
        base + 8 + 1,  # e_entry, thumb bit set
        52,           # e_phoff
        0,            # e_shoff
        0x05000400,   # e_flags: EABI version 5, hard-float ABI
        52, 32, 1, 40, 0, 0,
    )
    program = struct.pack(
        "<IIIIIIII",
        1,            # PT_LOAD
        84,           # p_offset
        base, base,   # p_vaddr, p_paddr
        len(body), len(body),
        5,            # PF_R | PF_X
        4,
    )
    return header + program + body


class Echo(socketserver.BaseRequestHandler):
    """Echoes, one byte at a time, so a reader really does see partial data.

    Echoing the whole buffer back in one `sendall` would let a `Link` that
    only ever reads once look correct. The emulated UART delivers a byte at a
    time at the modelled baud rate, and this stands in for that.
    """

    #: Sending this makes the server hang up, so a test can see what a
    #: `Link` does when the emulation goes away underneath it.
    HANG_UP = 0x04

    def handle(self) -> None:
        self.request.settimeout(5.0)
        while True:
            try:
                data = self.request.recv(4096)
            except OSError:
                return
            if not data:
                return
            for byte in data:
                if byte == self.HANG_UP:
                    return
                try:
                    self.request.sendall(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.002)


class WithAnEchoServer(unittest.TestCase):
    """Stands up a plain TCP echo server and a `RenodeLink` onto it."""

    def setUp(self) -> None:
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.link = RenodeLink.connect(self.server.server_address[1], timeout=5.0)
        self.addCleanup(self.link.close)

    def drain(self, wanted: int, patience: float = 5.0) -> bytes:
        """Loops on `read_available` until `wanted` bytes have arrived."""
        out = bytearray()
        deadline = time.monotonic() + patience
        while len(out) < wanted and time.monotonic() < deadline:
            out += self.link.read_available()
        return bytes(out)


# --------------------------------------------------------------------------
# The script
# --------------------------------------------------------------------------


class TheGeneratedScript(unittest.TestCase):
    def test_the_socket_terminal_is_told_not_to_negotiate(self):
        """The third argument is what keeps the first frame intact.

        Without `false`, Renode's socket terminal greets whoever connects with
        IAC DO BINARY, IAC WILL ECHO, IAC WILL SUPPRESS_GO_AHEAD and IAC WONT
        LINEMODE -- twelve bytes on the same stream the firmware's first frame
        arrives on. The loader reads them as payload and reports a checksum
        failure on a frame that was never wrong.
        """
        arguments = socket_terminal_arguments(a_script())
        self.assertEqual(arguments[:2], ["emulation", "CreateServerSocketTerminal"])
        self.assertEqual(arguments[2], "40001")
        self.assertEqual(arguments[3], "uart")
        self.assertEqual(len(arguments), 5, "the third argument is missing")
        self.assertEqual(arguments[4], "false")

    def test_dropping_that_argument_is_something_this_file_would_catch(self):
        """The check above is load-bearing, and here it is failing."""
        self.assertTrue(refuses_telnet_negotiation(a_script()))
        without = a_script().replace(' "uart" false', ' "uart"')
        self.assertFalse(refuses_telnet_negotiation(without))

    def test_it_names_the_platform_description_this_package_ships(self):
        """Not Renode's bundled stm32f4, which describes a more generous part."""
        script = a_script()
        self.assertIn(f"machine LoadPlatformDescription @{platform_description()}",
                      script)
        self.assertNotIn("LoadPlatformDescription @platforms/cpus/stm32f4.repl",
                         script)

    def test_it_creates_a_machine_loads_the_elf_and_starts_it(self):
        script = a_script()
        self.assertIn(f'mach create "{MACHINE_NAME}"', script)
        self.assertIn("sysbus LoadELF @/tmp/firmware.elf", script)
        self.assertIn("\nstart\n", script)

    def test_the_order_is_platform_then_terminal_then_elf_then_start(self):
        """A connector made after `start` loses whatever was said before it."""
        script = a_script()
        order = [
            script.index("LoadPlatformDescription"),
            script.index("CreateServerSocketTerminal"),
            script.index("connector Connect"),
            script.index("sysbus LoadELF"),
            script.index("\nstart\n"),
        ]
        self.assertEqual(order, sorted(order))

    def test_it_connects_the_usart_the_generator_actually_configures(self):
        """`stm32.py` picks the USART; this must not pick a second time.

        Two independent answers to "which USART" is a machine that boots and
        says nothing, which reads exactly like firmware that crashed.
        """
        self.assertEqual(UART_PERIPHERAL,
                         f"sysbus.{DEFAULT_USART['peripheral'].lower()}")
        self.assertIn(f"connector Connect {UART_PERIPHERAL} uart", a_script())

    def test_the_monitor_port_is_recorded_in_the_script(self):
        """So a `.resc` found afterwards says which Monitor drove it."""
        self.assertIn("40002", a_script())

    def test_a_path_with_whitespace_in_it_is_refused(self):
        """Renode's `@path` form has no quoting, so whitespace truncates it."""
        with self.assertRaises(ValueError) as caught:
            script_for(Path("/tmp/some dir/firmware.elf"), 1, monitor_port=2)
        self.assertIn("whitespace", str(caught.exception))


# --------------------------------------------------------------------------
# The platform description
# --------------------------------------------------------------------------


class ThePlatformDescription(unittest.TestCase):
    """Renode's bundled F4 is 2 MiB and 256 KiB. This part is not.

    `platforms/cpus/stm32f4.repl` describes the largest member of the family.
    Accepting it would let an image that does not fit the real F407VG link,
    load and run green here and then overflow on a bench -- and the whole
    reason to run a simulator is to find that before the bench does. So these
    assert the numbers, parsed out of the description, rather than grepping
    for a hex string that could appear in a comment.
    """

    def setUp(self) -> None:
        self.attributes = platform_attributes()

    def test_it_includes_renodes_description_rather_than_restating_it(self):
        text = platform_description().read_text(encoding="utf-8")
        self.assertIn('using "platforms/cpus/stm32f4.repl"', text)

    def test_flash_is_the_megabyte_the_part_actually_has(self):
        self.assertEqual(self.attributes["flash"]["size"], REAL_FLASH)
        self.assertNotEqual(self.attributes["flash"]["size"], RENODE_BUNDLED_FLASH)

    def test_sram_is_the_hundred_and_twenty_eight_kilobytes_it_actually_has(self):
        """CCM is excluded on purpose: it is not on the AHB bus and not heap."""
        self.assertEqual(self.attributes["sram"]["size"], REAL_SRAM)
        self.assertNotEqual(self.attributes["sram"]["size"], RENODE_BUNDLED_SRAM)

    def test_the_systick_clock_is_the_one_the_firmware_runs_at(self):
        """16 MHz HSI, because the generated firmware never starts the PLL.

        Renode's bundled 72 MHz would make every SysTick-derived interval in
        the firmware elapse four and a half times too quickly, and a model
        with timers would be compared against a run whose clock was wrong.
        """
        systick = self.attributes["nvic"]["systickFrequency"]
        self.assertEqual(systick, HSI_HZ)
        self.assertNotEqual(systick, RENODE_BUNDLED_SYSTICK)

    def test_the_parser_reads_numbers_and_not_substrings(self):
        """Guards the assertions above: a loose match would pass on a comment."""
        parsed = platform_attributes(
            "// flash size 0x200000 is wrong\n"
            'using "x.repl"\n'
            "flash:\n"
            "    size: 0x100000\n"
            "nvic:\n"
            "    systickFrequency: 16000000\n"
        )
        self.assertEqual(parsed["flash"]["size"], REAL_FLASH)
        self.assertEqual(parsed["nvic"]["systickFrequency"], HSI_HZ)

    def test_it_ships_inside_the_package_and_not_beside_the_repository(self):
        """A wheel carries the package directory; it does not carry the repo.

        Resolved relative to the installed package, so `pip install` puts the
        description wherever the modules went. A path computed from the
        repository root would work in a checkout and be missing in a wheel,
        which is the failure that only ever shows up for somebody else.
        """
        path = platform_description()
        self.assertTrue(path.is_file(), f"{path} is missing")
        package = Path(model_based.__file__).resolve().parent
        self.assertEqual(path.parent.parent, package)
        self.assertEqual(path.suffix, ".repl")


class TheCatalogueEntry(unittest.TestCase):
    """`stm32f407vg` may or may not be in `CHIPS`, and both are handled.

    At the time this was written it was not, because `device.py` refuses to
    list a part nobody has run. Renode does not need the entry to boot an ELF
    -- the platform description is enough -- but every limit an image could be
    checked against comes from it, and defaulting those to zero would turn "we
    do not know whether it fits" into "it fits".
    """

    def test_an_absent_entry_is_refused_with_a_message_that_names_it(self):
        with unittest.mock.patch.dict(CHIPS, {}, clear=True):
            with self.assertRaises(DeviceError) as caught:
                target_chip()
        message = str(caught.exception)
        self.assertIn("stm32f407vg", message)
        self.assertIn("device.CHIPS", message)

    def test_the_description_and_the_catalogue_describe_the_same_part(self):
        """Two descriptions of one memory map eventually disagree. Not silently."""
        entry = Chip(
            "stm32f407vg", "stm32", "thumbv7em-none-eabihf",
            flash_method="probe-rs",
            flash_bytes=REAL_FLASH,
            ram_bytes=192 * 1024,
            stm32=Stm32(hal_feature="stm32f407vg", probe_target="STM32F407VGTx"),
            memory=MemoryLayout(0x08000000, REAL_FLASH, 0x20000000, REAL_SRAM),
        )
        with unittest.mock.patch.dict(CHIPS, {entry.name: entry}):
            self.assertEqual(platform_disagreements(), [])

    def test_the_shipped_catalogue_agrees_once_the_part_is_listed(self):
        """Against `CHIPS` as it really is, not a fixture.

        `stm32f407vg` arrived in the catalogue after this module was written.
        The moment it did, the description and the entry became two statements
        about one part's memory map, and this is what stops them drifting.
        """
        if "stm32f407vg" not in CHIPS:
            self.assertRaises(DeviceError, platform_disagreements)
            return
        self.assertEqual(platform_disagreements(), [])

    def test_a_catalogue_that_disagreed_would_be_reported(self):
        """The check above is load-bearing; here it is catching something."""
        wrong = Chip(
            "stm32f407vg", "stm32", "thumbv7em-none-eabihf",
            flash_bytes=RENODE_BUNDLED_FLASH,
            stm32=Stm32(hal_feature="stm32f407vg", probe_target="STM32F407VGTx"),
            memory=MemoryLayout(0x08000000, RENODE_BUNDLED_FLASH,
                                0x20000000, RENODE_BUNDLED_SRAM),
        )
        with unittest.mock.patch.dict(CHIPS, {wrong.name: wrong}):
            disagreements = platform_disagreements()
        self.assertEqual(len(disagreements), 2, disagreements)
        self.assertTrue(any("flash" in d for d in disagreements))
        self.assertTrue(any("sram" in d for d in disagreements))


# --------------------------------------------------------------------------
# Ports
# --------------------------------------------------------------------------


class AllocatingPorts(unittest.TestCase):
    def test_successive_calls_return_different_numbers(self):
        """The UART and the Monitor must not land on the same port.

        They would if `free_port` trusted the kernel to hand out a fresh
        number each time -- which it usually does, and "usually" is not what
        this needs: the symptom of a collision is Renode answering Monitor
        commands with firmware output.
        """
        ports = [free_port() for _ in range(6)]
        self.assertEqual(len(set(ports)), len(ports))

    def test_what_it_returns_can_actually_be_bound(self):
        port = free_port()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", port))
            listener.listen(1)
            self.assertEqual(listener.getsockname()[1], port)

    def test_the_numbers_are_in_the_ephemeral_range(self):
        """Binding 0 is the whole mechanism; a privileged port would mean it
        silently did something else."""
        self.assertGreater(free_port(), 1024)


# --------------------------------------------------------------------------
# The link
# --------------------------------------------------------------------------


class TheLinkOverASocket(WithAnEchoServer):
    """`RenodeLink` against a plain socket, with no Renode anywhere.

    The interface it implements is `esp_rom.Link`, which is what makes the
    exchange loop, the comparison against the model and every existing test
    written against a `Link` work over this substrate unchanged. So what is
    checked here is the interface's contract, not Renode's behaviour.
    """

    def test_bytes_written_come_back(self):
        self.link.write(b"hello")
        self.assertEqual(self.drain(5), b"hello")

    def test_read_available_returns_what_is_there_and_does_not_wait(self):
        """A short read is the normal case, not an error.

        The emulated UART delivers a byte at a time at the modelled baud rate.
        A `Link` that blocked until a whole frame arrived would hang whenever
        the firmware chose to say nothing, which is most of the time.
        """
        started = time.monotonic()
        self.assertEqual(self.link.read_available(), b"")
        self.assertLess(time.monotonic() - started, 0.5)

        self.link.write(b"0123456789")
        first = b""
        while not first:
            first = self.link.read_available()
        self.assertLess(len(first), 10, "the echo server sends a byte at a time")
        self.assertEqual(first + self.drain(10 - len(first)), b"0123456789")

    def test_several_writes_arrive_in_order(self):
        for chunk in (b"one", b"two", b"three"):
            self.link.write(chunk)
        self.assertEqual(self.drain(11), b"onetwothree")

    def test_closing_makes_reads_empty_and_writes_refuse(self):
        self.link.close()
        self.assertEqual(self.link.read_available(), b"")
        with self.assertRaises(RuntimeError):
            self.link.write(b"anything")

    def test_the_peer_going_away_reads_as_no_more_bytes(self):
        """Renode closes the socket terminal when the emulation is torn down.

        A caller polling for telemetry should see that as the stream ending,
        and find out what happened from the log -- not as an exception out of
        the middle of a comparison.
        """
        self.link.write(bytes([Echo.HANG_UP]))
        deadline = time.monotonic() + 5.0
        while not self.link.closed and time.monotonic() < deadline:
            self.link.read_available()
        self.assertTrue(self.link.closed)
        self.assertEqual(self.link.read_available(), b"")

    def test_resetting_into_a_bootloader_that_does_not_exist_is_refused(self):
        """There is no ROM serial loader on an STM32F407VG, and none in Renode.

        Answering an ESP-shaped request with a plain reset would hand the
        caller a running application while it sat waiting for a loader to
        say hello.
        """
        with self.assertRaises(RuntimeError) as caught:
            self.link.reset(into_bootloader=True)
        self.assertIn("ROM serial loader", str(caught.exception))

    def test_a_link_with_no_emulation_behind_it_cannot_reset(self):
        """`machine Reset` is a Monitor command, not something a socket can do."""
        with self.assertRaises(RuntimeError) as caught:
            self.link.reset(into_bootloader=False)
        self.assertIn("Monitor", str(caught.exception))


# --------------------------------------------------------------------------
# Finding Renode
# --------------------------------------------------------------------------


class FindingRenode(unittest.TestCase):
    def test_nothing_on_an_empty_path_and_no_environment_variable(self):
        with unittest.mock.patch.dict(os.environ, {"PATH": ""}, clear=False):
            os.environ.pop("RENODE", None)
            self.assertIsNone(renode_binary())

    def test_the_environment_variable_wins(self):
        """The portable tarball is unpacked where somebody chose, not on PATH."""
        with unittest.mock.patch.dict(os.environ, {"RENODE": "/opt/renode/renode"}):
            self.assertEqual(renode_binary(), "/opt/renode/renode")

    def test_the_hint_names_the_pinned_version_and_the_exact_tarball(self):
        """A pointer to a download page is not an install instruction."""
        hint = install_hint()
        self.assertIn(RENODE_VERSION, hint)
        self.assertIn(RENODE_TARBALL, hint)
        self.assertIn("renode-1.17.0.linux-portable.tar.gz", hint)
        self.assertIn(
            "https://github.com/renode/renode/releases/download/v1.17.0/", hint)
        self.assertIn("RENODE", hint)

    def test_the_tarball_is_the_portable_build(self):
        """The other Linux tarball wants a system .NET, which CI does not have."""
        self.assertEqual(RENODE_TARBALL,
                         f"renode-{RENODE_VERSION}.linux-portable.tar.gz")

    def test_starting_without_it_refuses_with_the_install_instructions(self):
        """The refusal is the hint. "Renode not found" helps nobody."""
        with unittest.mock.patch.dict(os.environ, {"PATH": ""}, clear=False):
            os.environ.pop("RENODE", None)
            with self.assertRaises(RuntimeError) as caught:
                Renode.start(__file__)
        self.assertIn(RENODE_TARBALL, str(caught.exception))


class TheHandBuiltElf(unittest.TestCase):
    """The fixture the boot test uses, checked where Renode is not available."""

    def test_it_parses_as_an_image_linked_into_the_parts_flash(self):
        image, base = flat_image(trivial_cortex_m_elf())
        self.assertEqual(base, 0x08000000)
        self.assertLess(len(image), REAL_FLASH)
        stack, entry = struct.unpack_from("<II", image, 0)
        # The top of the SRAM this package's description models. On Renode's
        # bundled 256 KiB it would land in the middle of RAM and prove nothing.
        self.assertEqual(stack, 0x20000000 + REAL_SRAM)
        self.assertEqual(entry & 1, 1, "Cortex-M reset vectors carry the thumb bit")


# --------------------------------------------------------------------------
# The pipeline stage this substrate needs
# --------------------------------------------------------------------------


class StoppingAfterTheHostBuild(unittest.TestCase):
    """`build_pipeline(..., stop_after="build-host")` returns there.

    The stage exists for the same reason `"build-wasm"` does: a caller that
    only wants the host simulator and the exchange script has no use for the
    browser's artefact or the chip's, and on a machine without the chip's
    toolchain the chip build is a minute of failing at something nobody asked
    for.
    """

    def setUp(self) -> None:
        if CARGO is None:
            self.skipTest("cargo is not on PATH")
        import json

        from model_based.project import document_from_dict

        self.document = document_from_dict(
            json.loads(SENSOR.read_text(encoding="utf-8")))

    def test_it_stops_at_the_host_build_and_still_returns_a_script(self):
        from model_based.verify import build_pipeline

        report, image, steps = build_pipeline(
            self.document, self.document.device, stop_after="build-host")
        self.assertEqual([stage.name for stage in report.stages],
                         ["model", "generate", "build-host"])
        self.assertTrue(report.ok, [s.detail for s in report.stages if not s.ok])
        self.assertIsNone(image)
        self.assertTrue(steps, "the exchange script is the point of stopping here")

    def test_it_returns_the_same_script_the_other_stages_would_have(self):
        from model_based.verify import build_pipeline, default_script

        _report, _image, steps = build_pipeline(
            self.document, self.document.device, stop_after="build-host")
        expected = default_script(self.document, self.document.device)
        self.assertEqual([s.frame for s in steps], [s.frame for s in expected])


# --------------------------------------------------------------------------
# The one case that needs the simulator
# --------------------------------------------------------------------------


class BootingUnderRenode(unittest.TestCase):
    """Renode actually builds the machine and runs an image on it.

    Everything above is text and sockets. This is the assertion none of that
    can make: that `stm32f407vg.repl` parses, that Renode's bundled
    description accepts the overridden sizes, that the socket terminal opens
    where the script says, and that a Cortex-M image loaded into the trimmed
    flash starts executing.

    It skips wherever Renode is absent -- which is most machines, and is why
    the rest of this file was written not to need it.
    """

    def setUp(self) -> None:
        if renode_binary() is None:
            self.skipTest("renode not on PATH")
        self.elf = Path(self.enterContext(
            tempfile.TemporaryDirectory(prefix="mbsys-renode-elf-")))
        self.image = self.elf / "trivial.elf"
        self.image.write_bytes(trivial_cortex_m_elf())

    def test_a_machine_from_this_description_boots_an_image(self):
        """Executing, not merely loaded.

        The first time this ran it found `0xEFFFFFFE` -- the Cortex-M lockup
        address. Renode does not model the F407's BOOT-pin alias of flash into
        0x00000000, guessed the vector table at 0x0, read zero for both the
        initial stack pointer and the reset vector, and locked up. Nothing
        reported a failure; the machine simply executed nothing. So the
        assertion is on the program counter, and it is inside the flash.
        """
        with Renode.start(self.image) as emulation:
            log = emulation.log()
            self.assertNotIn("Errors:", log, log)
            pc = monitor_number(emulation.monitor("sysbus.cpu PC"))
            self.assertGreaterEqual(pc, 0x08000000, f"{pc:#x}\n\nlog:\n{log}")
            self.assertLess(pc, 0x08000000 + REAL_FLASH, f"{pc:#x}\n\nlog:\n{log}")

    def test_the_vector_table_is_where_the_description_puts_it(self):
        """The regression guard for the lockup above.

        `InitVectorTableOffset` is set in the `.repl` rather than poked in from
        the script, because `CortexM` re-applies it out of its reset path --
        and a Monitor poke would be undone by the first `machine Reset`, which
        is the operation this whole substrate exists to support.
        """
        with Renode.start(self.image) as emulation:
            offset = monitor_number(emulation.monitor("sysbus.cpu VectorTableOffset"))
            self.assertEqual(offset, 0x08000000, f"log:\n{emulation.log()}")

    def test_the_description_gives_the_machine_the_parts_real_memory(self):
        """The check the whole `.repl` exists for, made against a live machine.

        Compared as numbers. The Monitor prints `0x0000000000100000`, so an
        assertion against a decimal string never matches and one against a
        substring of the hex would also accept `0x1000000`.
        """
        with Renode.start(self.image) as emulation:
            flash = monitor_number(emulation.monitor("sysbus.flash Size"))
            sram = monitor_number(emulation.monitor("sysbus.sram Size"))
            self.assertEqual(flash, REAL_FLASH, f"log:\n{emulation.log()}")
            self.assertEqual(sram, REAL_SRAM, f"log:\n{emulation.log()}")
            self.assertNotEqual(flash, RENODE_BUNDLED_FLASH)
            self.assertNotEqual(sram, RENODE_BUNDLED_SRAM)

    def test_a_reset_keeps_what_is_in_flash(self):
        """`machine Reset` is the power-cycle test for a stored payload.

        The read is checked against the value that is actually supposed to be
        there, not merely against itself: two reads of a locked-up machine
        agree perfectly and mean nothing, which is exactly what the first
        version of this test was doing. The word at the bottom of flash is the
        image's initial stack pointer, and the core is asserted to be running
        in flash on both sides of the reset.

        Honest limit, repeated because it is the one that matters: Renode's
        flash is a `MappedMemory`. It accepts a write whatever the flash
        controller's lock bits say and never asserts BSY, so this shows the
        bytes survive a reset and says nothing about whether the firmware's
        programming sequence would work on silicon.
        """
        expected = 0x20000000 + REAL_SRAM
        with Renode.start(self.image) as emulation:
            before = monitor_number(emulation.monitor("sysbus ReadDoubleWord 0x08000000"))
            self.assertEqual(before, expected, f"log:\n{emulation.log()}")
            running = monitor_number(emulation.monitor("sysbus.cpu PC"))
            self.assertGreaterEqual(running, 0x08000000)

            emulation.reset()

            after = monitor_number(emulation.monitor("sysbus ReadDoubleWord 0x08000000"))
            self.assertEqual(after, expected, f"log:\n{emulation.log()}")
            again = monitor_number(emulation.monitor("sysbus.cpu PC"))
            self.assertGreaterEqual(again, 0x08000000, "the reset left it in lockup")
            self.assertLess(again, 0x08000000 + REAL_FLASH)

    def test_the_uart_socket_is_open_and_is_a_link(self):
        with Renode.start(self.image) as emulation:
            link = emulation.link()
            # Nothing is expected back: the image spins and says nothing. What
            # is being checked is that the socket exists, accepts bytes and
            # does not negotiate telnet at whoever connects.
            self.assertEqual(link.read_available(), b"")
            link.write(b"\x00")

    def test_an_image_renode_cannot_load_is_a_failure_and_not_a_pass(self):
        """The worst failure mode this wrapper had, and the guard against it.

        `sysbus LoadELF` on something that is not an ELF aborts the rest of the
        script -- but the socket terminal is created a line earlier and is
        already listening, and Renode keeps running. So `start` used to connect
        to that socket, find it healthy, and return an emulation that had
        loaded nothing and never started. Every Renode test downstream would
        then have gone green against a machine executing no code at all.

        The message has to name the image, because "Renode did not start" sends
        somebody looking at Renode.
        """
        broken = self.elf / "not-an-elf.bin"
        broken.write_bytes(b"this is not an ELF file")
        with self.assertRaises(RuntimeError) as caught:
            with Renode.start(broken, timeout=30.0):
                pass
        message = str(caught.exception)
        self.assertIn("not-an-elf.bin", message)
        self.assertIn("LoadELF", message)
        self.assertIn("Renode's log said", message)

    def test_a_missing_image_is_refused_before_renode_is_launched(self):
        """Cheaper and clearer than letting the Monitor discover it."""
        with self.assertRaises(FileNotFoundError):
            Renode.start(self.elf / "there-is-no-such-file.elf")


class TheBuiltFirmwareUnderRenode(unittest.TestCase):
    """The generated firmware itself, when somebody has built it.

    Separate from the hand-built ELF above because it needs two things rather
    than one, and they go missing independently: Renode, and a chip build of
    the generated crate. Each says exactly what is absent.
    """

    def setUp(self) -> None:
        if renode_binary() is None:
            self.skipTest("renode not on PATH")
        if CARGO is None:
            self.skipTest("the host firmware was not built")
        import json

        from model_based.project import document_from_dict
        from model_based.verify import artifact, build_root

        raw = json.loads(SENSOR.read_text(encoding="utf-8"))
        raw["device"]["chip"] = "stm32f407vg"
        raw["device"]["interface"] = "uart0"
        document = document_from_dict(raw)
        if document.device.chip not in CHIPS:
            self.skipTest("the host firmware was not built")
        built = artifact(build_root(document, document.device), "firmware")
        if not built.is_file():
            self.skipTest("the host firmware was not built")
        self.firmware = built

    def test_it_boots_and_opens_its_uart(self):
        """The generated embassy-stm32 firmware, executing, for the first time.

        The assertion is the program counter, not the absence of a complaint.
        A machine in lockup reports nothing wrong and runs nothing, which is
        precisely what the trivial-ELF case found before the vector table was
        fixed -- so "it started and said no errors" is not a claim worth making.
        """
        with Renode.start(self.firmware) as emulation:
            self.assertIsNotNone(emulation.link())
            log = emulation.log()
            self.assertNotIn("Errors:", log, log)
            pc = monitor_number(emulation.monitor("sysbus.cpu PC"))
            self.assertGreaterEqual(pc, 0x08000000, f"{pc:#x}\n\nlog:\n{log}")
            self.assertLess(pc, 0x08000000 + REAL_FLASH, f"{pc:#x}\n\nlog:\n{log}")


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
