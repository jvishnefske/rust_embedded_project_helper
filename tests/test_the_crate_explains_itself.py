"""A directory of Rust handed to somebody holding a board.

A subagent received `mbsys firmware examples/sensor-node.json -o …` cold --
forbidden from reading this repository, the README, the tool source, or
running the generator again -- and was told "get it on a board". Its verdict:

    this crate documents its own concurrency, numerics, framing and failure
    modes better than most production firmware, and then says nothing
    whatsoever about how to put it on a chip. Every hard question I had was
    answered except the easy ones.

Ranked, what it could not find: the flashing tool and invocation; the flash
offset, and that the linked ELF is not itself flashable; the build command
stated as a command rather than as prose inside a comment; which USB socket on
a two-socket devkit; a byte layout including the leading index byte; `rustup
target add`; that a host simulator existed at all.

Every one of those was data the generator already held and threw away.
"""

import json
import unittest
from pathlib import Path

from model_based.esp32 import CHIPS
# The DISPATCHER, not `esp32.firmware_sources`. This file loops over the whole
# catalogue, and importing one family's generator directly made every part in
# it an ESP part by assumption -- which was invisible while every part was one,
# and became `stm32f407vg is a stm32 part: it has no ESP flash description`
# the moment one was not. `firmware.py` exists to ask "which family is this"
# in a single place; a test that bypasses it is testing a path no caller uses.
from model_based.firmware import firmware_sources
from model_based.project import document_from_dict

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"
THERMOSTAT = ROOT / "examples" / "thermostat.json"


def crate(path: Path = NODE) -> dict:
    document = document_from_dict(json.loads(path.read_text(encoding="utf-8")))
    return firmware_sources(document, document.device)


class TestItSaysHowToBuildAndFlashIt(unittest.TestCase):
    def setUp(self):
        self.sources = crate()
        self.readme = self.sources["README.md"]

    def test_there_is_a_readme_at_all(self):
        self.assertIn("README.md", self.sources)

    def test_it_names_the_target_and_how_to_install_it(self):
        chip = CHIPS["esp32c3"]
        self.assertIn(chip.target, self.readme)
        self.assertIn(f"rustup target add {chip.target}", self.readme)

    def test_it_gives_the_build_command_as_a_command(self):
        """It existed only as prose inside a Cargo.toml comment, with the
        triple written as `<chip>` and never substituted."""
        self.assertIn(
            "cargo build --release --bin firmware --target "
            "riscv32imc-unknown-none-elf", self.readme)

    def test_it_warns_that_bare_cargo_build_fails_and_why(self):
        """Cargo's own suggested fix corrupts the manifest, so the warning has
        to name the suggestion, not merely the symptom."""
        self.assertIn("cargo add esp_hal", self.readme)
        self.assertIn("Do not run", self.readme)
        self.assertIn("--target", self.readme)

    def test_it_names_a_flashing_tool_and_the_offset(self):
        self.assertIn("espflash", self.readme)
        self.assertIn(f"0x{CHIPS['esp32c3'].flash_offset:x}", self.readme)

    def test_it_says_the_elf_is_not_itself_flashable(self):
        self.assertIn("not** itself flashable", self.readme)

    def test_the_offset_comes_from_the_chip_table(self):
        """Not typed twice. The flasher and the README must agree by
        construction or the README is a second thing to keep right."""
        self.assertEqual(65536, CHIPS["esp32c3"].flash_offset)
        self.assertIn("0x10000", self.readme)


class TestTheCableTrap(unittest.TestCase):
    """The failure that costs the most: on a two-socket devkit the wrong
    socket FLASHES SUCCESSFULLY, so you believe you are fine, and the port is
    silent forever. You then debug the firmware, which is not the fault."""

    def test_a_usb_serial_jtag_build_warns_about_the_two_sockets(self):
        readme = crate()["README.md"]
        self.assertIn("two USB sockets", readme)
        self.assertIn("flashes successfully", readme.lower())

    def test_a_uart_build_warns_about_its_own_trap_instead(self):
        readme = crate(THERMOSTAT)["README.md"]
        document = document_from_dict(json.loads(THERMOSTAT.read_text()))
        self.assertEqual("uart0", document.device.interface, "the premise")
        self.assertIn("USB-serial bridge", readme)
        self.assertIn("say nothing", readme)
        self.assertNotIn("two USB sockets", readme,
                         "that trap belongs to the other interface")


class TestTheWireFormatIsUsable(unittest.TestCase):
    """`state == 2` looks entirely plausible: the machine has two states so
    STATE_COUNT is 2, and `node` is hardcoded to 2 and sits one byte earlier.
    Off-by-one on the channel-index prefix yields a legitimate-looking state,
    which is the worst kind of wrong answer."""

    def setUp(self):
        self.readme = crate()["README.md"]

    def test_offsets_include_the_index_byte(self):
        self.assertIn("include the", self.readme)
        self.assertIn("| 0 | *channel index* | u8 |", self.readme)
        self.assertIn("| 1 | `node` | u8 |", self.readme,
                      "the first real field is at offset 1, not 0")

    def test_the_offsets_are_right(self):
        """Derived from the message type, so they cannot drift from the
        encoder that writes them."""
        for row in ("| 2..6 | `uptime_ms` | f32 |",
                    "| 6..10 | `filtered` | f32 |",
                    "| 10..12 | `readings` | u16 |",
                    "| 12 | `state` | u8 |",
                    "| 13 | `seq` | u8 |"):
            self.assertIn(row, self.readme)

    def test_it_names_the_states_rather_than_numbering_them(self):
        self.assertIn("`0` = nominal", self.readme)
        self.assertIn("`1` = alarm", self.readme)

    def test_it_disarms_the_off_by_one(self):
        self.assertIn("off by one on the index byte", self.readme)
        self.assertIn("There is no state 2", self.readme)


class TestItSaysWhatHealthyLooksLike(unittest.TestCase):
    """The difference between confidence and guessing in the first thirty
    seconds, and it is free: the same oracle `verify` compares the device
    against can simply be asked."""

    def test_the_signature_is_there(self):
        readme = crate()["README.md"]
        self.assertIn("What a healthy board looks like", readme)
        self.assertIn("state=0(nominal)", readme)

    def test_it_came_from_the_model_not_from_prose(self):
        """Three ticks of the model's own device oracle, so the README and
        the verification cannot disagree about what the part should say."""
        from model_based.esp32 import _healthy_signature
        document = document_from_dict(json.loads(NODE.read_text()))
        lines = _healthy_signature(document, document.device)
        self.assertEqual(3, len(lines))
        stamps = [float(part.split("=")[1])
                  for line in lines for part in line.split()
                  if part.startswith("uptime_ms=")]
        self.assertEqual([50.0, 100.0, 150.0], stamps)

    def test_a_model_with_no_timer_gets_no_signature(self):
        """It would be a promise about a part that only speaks when spoken
        to, which is a different thing entirely."""
        from model_based.esp32 import _healthy_signature
        document = document_from_dict(json.loads(THERMOSTAT.read_text()))
        self.assertFalse(document.device.timers, "the premise")
        self.assertEqual([], _healthy_signature(document, document.device))


class TestCargoRunFlashes(unittest.TestCase):
    """`.cargo/config.toml` configured the target and omitted the one line
    that turns the whole exercise into `cargo run`. Without it, `cargo run
    --target <the chip>` tries to execute a RISC-V ELF on your laptop."""

    def test_the_chip_target_has_a_runner(self):
        config = crate()[".cargo/config.toml"]
        self.assertIn('runner = "espflash flash --monitor"', config)

    def test_only_the_chip_target_has_one(self):
        """`cargo run --bin sim` must still run on the host."""
        config = crate()[".cargo/config.toml"]
        self.assertEqual(1, config.count("runner ="))
        self.assertIn(f"[target.{CHIPS['esp32c3'].target}]", config)

    def test_there_is_still_no_default_target(self):
        """The property the runner must not trample: this crate builds for
        the chip AND for the host."""
        config = crate()[".cargo/config.toml"]
        self.assertNotIn("[build]", config)


class TestEveryGeneratedFileSaysWhatItIs(unittest.TestCase):
    """`src/blocks.rs` opened straight into `pub struct Lowpass`."""

    def test_no_rust_file_lacks_a_header(self):
        for path, text in sorted(crate().items()):
            if not path.endswith(".rs"):
                continue
            with self.subTest(path):
                self.assertTrue(
                    any(line.startswith("//!") for line in text.splitlines()[:16]),
                    f"{path} does not say what it is")

    def test_the_block_diagram_says_it_is_one(self):
        blocks = crate()["src/blocks.rs"]
        self.assertIn("the block diagram, as straight-line Rust", blocks)
        self.assertIn("Schedule: lp -> trim", blocks,
                      "and the order, which is the thing the file encodes")

    def test_the_library_crate_root_is_still_valid_rust(self):
        """An inner doc comment may precede `#![no_std]`; emitting it after
        would be a compile error."""
        from model_based.codegen import generate_lib_rs
        document = document_from_dict(json.loads(NODE.read_text()))
        out = generate_lib_rs(document.blocks, document.catalogue(),
                              crate_attrs=True)
        self.assertLess(out.index("//! `"), out.index("#![no_std]"))


class TestEveryChipGetsAReadmeThatFits(unittest.TestCase):
    @staticmethod
    def _for_chip(raw, name, chip):
        """The worked example retargeted at ``chip``, interface included.

        Setting only `chip` was enough while every part was an ESP32: the
        example asks for `usb-serial-jtag`, and every ESP part offers it. An
        STM32 does not -- `INTERFACES_BY_FAMILY` says so, and the binding is
        refused with "would otherwise produce a firmware that runs and says
        nothing into the port you are watching", which is the refusal doing
        exactly its job. The test wants a README, not an argument about
        interfaces, so it asks for the one the part actually has.
        """
        raw["device"]["chip"] = name
        raw["device"]["interface"] = chip.default_interface
        return document_from_dict(raw)

    def test_each_chip_names_its_own_toolchain_route(self):
        raw = json.loads(NODE.read_text())
        for name, chip in sorted(CHIPS.items()):
            with self.subTest(name):
                document = self._for_chip(raw, name, chip)
                readme = firmware_sources(document, document.device)["README.md"]
                self.assertIn(chip.target, readme)
                if chip.toolchain == "stable":
                    self.assertIn(f"rustup target add {chip.target}", readme)
                else:
                    self.assertIn("espup install", readme)

    #: Family -> what its README must name so a person can get an image onto
    #: the part. Explicit and exhaustive: a fallback here would let a family
    #: ship a README that describes somebody else's flashing route, which is
    #: worse than one that describes none.
    ROUTES = {
        "esp": ("espflash", "0x"),
        "stm32": ("probe-rs", "SWD"),
    }

    def test_each_readme_names_its_own_familys_flashing_route(self):
        """The crate is the only thing some teams will ever read.

        `firmware_sources` is the whole deliverable for a team that got a
        model and a part, and the README is its front page. A README that
        names no way to write the flash leaves them with a correct ELF and no
        next step.
        """
        raw = json.loads(NODE.read_text())
        for name, chip in sorted(CHIPS.items()):
            with self.subTest(name):
                self.assertIn(chip.family, self.ROUTES,
                              f"{name} is a {chip.family} part and this test "
                              "has never seen that family's flashing route")
                document = self._for_chip(raw, name, chip)
                readme = firmware_sources(document, document.device)["README.md"]
                for token in self.ROUTES[chip.family]:
                    self.assertIn(token, readme)

    def test_the_premise_that_the_chips_differ(self):
        """If every part ever needs the same toolchain, the branch above is
        testing nothing."""
        self.assertEqual({"stable", "esp"},
                         {c.toolchain for c in CHIPS.values()})

    def test_every_route_the_table_names_is_reachable(self):
        """The other half of the same rule as `test_device.TOOLCHAINS`.

        `stm32` used to sit in `ROUTES` with no STM32 in `CHIPS`: the
        generator existed and was tested, but nothing could reach it. This
        test held that gap open and said that the day it closed was a day
        somebody should notice.

        That day has come. `stm32f407vg` is in the catalogue, so every route
        the table names is now reachable and the expected difference is empty
        in BOTH directions -- no family with a part but no route, and none
        with a route but no part.

        Keeping the second assertion rather than deleting it is the point. It
        now catches the opposite drift: a route added in anticipation of a
        family, which is how the first gap appeared. If that is deliberate
        again, this docstring is where it gets written down, and the expected
        set is where it gets named.
        """
        catalogued = {c.family for c in CHIPS.values()}
        self.assertEqual(
            set(), catalogued - set(self.ROUTES),
            "a part is catalogued whose family has no flashing route, so its "
            "README cannot tell anybody how to get an image onto it")
        self.assertEqual(
            set(), set(self.ROUTES) - catalogued,
            "the set of families with a route but no part in the catalogue "
            "changed; if a route was added ahead of a part, say so here")


if __name__ == "__main__":
    unittest.main()
