"""An STM32 as a codegen target: the machinery, and what it does not claim.

`stm32f407vg` is NOT in `CHIPS`, and these tests do not put it there. That is
the point. `device.py` says listing a part nobody has run is how a catalogue
becomes a promise it cannot keep, and nobody has run this one -- so the
generator, the family dispatch and the observe-only ledger all land, tested,
while the catalogue goes on promising exactly what it promised before.

Everything here therefore builds its own `Chip` and patches it into `CHIPS`
for the duration of one test. Reading that as "nearly ready" is right; reading
it as "supported" is what the absent catalogue entry exists to prevent.

The one thing these cases cannot check is a board. Nothing below says the
firmware runs, that the pins are the right pins, or that a part flashed this
way answers -- and `verify`'s `provenance` stage says the same thing in the
report, which is where somebody will actually read it.
"""

import json
import os
import shutil
import subprocess
import unittest
import unittest.mock
from pathlib import Path

from model_based.device import CHIPS, Chip, DeviceError, MemoryLayout, Stm32
from model_based.project import document_from_dict
from model_based.stm32 import (
    DEFAULT_USART,
    STM32_HAL_DEPENDENCIES,
    flat_image,
    firmware_sources,
)

ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "examples" / "sensor-node.json"
THERMOSTAT = ROOT / "examples" / "thermostat.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")
TARGET = "thumbv7em-none-eabihf"

#: The part these tests pretend exists. Deliberately assembled here rather
#: than imported, so that the day it moves into `CHIPS` is a deliberate edit
#: in `device.py` and not something that happened because a test wanted it.
F407 = Chip(
    "stm32f407vg", "stm32", TARGET,
    flash_method="probe-rs",
    flash_bytes=1024 * 1024,
    ram_bytes=192 * 1024,
    stm32=Stm32(hal_feature="stm32f407vg", probe_target="STM32F407VGTx"),
    memory=MemoryLayout(0x08000000, 1024 * 1024, 0x20000000, 128 * 1024),
    doc="Cortex-M4F; NOT in the shipped catalogue -- no board has answered",
)


def has_target() -> bool:
    if CARGO is None:
        return False
    try:
        done = subprocess.run(["rustup", "target", "list", "--installed"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return TARGET in done.stdout


def bound(path: Path = SENSOR, chip: str = "stm32f407vg",
          interface: str | None = None):
    """The example document, rebound to the imaginary part.

    The interface has to be rebound too. `sensor-node.json` asks for
    `usb-serial-jtag`, which is an ESP peripheral; asking an STM32 for it is
    now a validation ERROR rather than a firmware that quietly comes out as a
    UART.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["device"]["chip"] = chip
    if interface is not None:
        raw["device"]["interface"] = interface
    elif chip.startswith("stm32") or chip == "imaginary":
        raw["device"]["interface"] = "uart0"
    return document_from_dict(raw)


class WithTheImaginaryPart(unittest.TestCase):
    """Patches `CHIPS` for the duration, and puts it back."""

    def setUp(self):
        patch = unittest.mock.patch.dict(CHIPS, {F407.name: F407})
        patch.start()
        self.addCleanup(patch.stop)

    def sources(self, path: Path = SENSOR) -> dict[str, str]:
        document = bound(path)
        return firmware_sources(document, document.device)


class TestAnInterfaceThisProjectCannotEmitIsRefused(WithTheImaginaryPart):
    """The USB spike is not done, and the model must not be able to ask for it.

    `embassy-usb`'s `CdcAcmClass` is async-only and has not been wrapped into
    the blocking `embedded_io::Write` that `hal.rs` binds to. Until somebody
    does that on a board, a binding asking an STM32 for USB would generate a
    UART firmware -- which runs perfectly and says nothing into the socket
    being watched, and reads exactly like a crash.
    """

    def test_usb_on_an_stm32_is_an_error_with_a_reason(self):
        from model_based.device import validate_device

        document = bound(SENSOR, interface="usb-serial-jtag")
        codes = [f.code for f in validate_device(
            document.device, document.machines, document.channels,
            document.blocks)]
        self.assertIn("unsupported-interface", codes)

    def test_a_uart_binding_is_accepted(self):
        from model_based.device import validate_device

        document = bound(SENSOR, interface="uart0")
        codes = [f.code for f in validate_device(
            document.device, document.machines, document.channels,
            document.blocks)]
        self.assertNotIn("unsupported-interface", codes)

    def test_the_esp_family_still_offers_both(self):
        """Or the check above is enforcing a restriction nobody chose."""
        from model_based.device import INTERFACES_BY_FAMILY

        self.assertEqual(("uart0", "usb-serial-jtag"),
                         INTERFACES_BY_FAMILY["esp"])


class TestTheCatalogueStillPromisesNothing(unittest.TestCase):

    def test_the_one_stm32_offered_is_the_one_acknowledged_here(self):
        """The promise, made on purpose, in the place that exists to make it.

        This test used to assert the list was EMPTY, and the assertion carried
        a message saying that if an STM32 ever entered the catalogue this is
        where it would get acknowledged. That has now happened, so the
        acknowledgement is written out rather than the check deleted.

        What is being promised is narrower than for the ESP parts, and the
        narrowness is the point. `stm32f407vg` has run under Renode, in CI, on
        every pull request. No physical board has answered for it. An emulator
        does not model the flash controller's lock bits or its BSY flag, so
        the one thing a Renode run cannot check is the programming sequence --
        which is precisely the thing a payload loader spends its time doing.

        So the rule this enforces is not "an STM32 may be listed" but "an
        STM32 may be listed once its `doc` says which substrate answered for
        it". A part added later with a confident-sounding doc string fails
        here, which is the drift this file exists to catch.
        """
        offered = [c for c in CHIPS.values() if c.family == "stm32"]
        self.assertEqual(
            ["stm32f407vg"], [c.name for c in offered],
            "an STM32 entered or left the catalogue; that is a promise a "
            "substrate has to have answered for, and this test is where it "
            "gets acknowledged")
        for chip in offered:
            with self.subTest(chip.name):
                self.assertIn(
                    "RENODE", chip.doc.upper(),
                    f"{chip.name} is offered without its doc saying which "
                    "substrate answered for it. No physical board has run "
                    "any STM32 here; a doc string that does not say so turns "
                    "this catalogue into a promise it cannot keep.")

    def test_the_generator_exists_anyway(self):
        """The machinery is worth landing before the promise is."""
        from model_based import stm32

        self.assertTrue(callable(stm32.firmware_sources))


class TestTheCrateIsTheSameCrate(WithTheImaginaryPart):
    """What differs between families is the wrapper, and only the wrapper."""

    def test_the_model_and_the_application_are_byte_for_byte_the_esp_ones(self):
        """The whole claim `test_portable.py` exists to keep true.

        If a second family needed even one line of the application layer
        changed, the layer was never portable and the crate a team receives
        would depend on which part they bought.
        """
        from model_based.esp32 import firmware_sources as esp_sources

        esp = bound(chip="esp32c3", interface="uart0")
        theirs = esp_sources(esp, esp.device)
        ours = self.sources()
        for shared in ("src/app.rs", "src/framing.rs", "src/channels.rs",
                       "src/blocks.rs", "src/hal.rs", "src/bin/sim.rs",
                       "src/bin/wasm.rs"):
            with self.subTest(shared):
                self.assertEqual(theirs[shared], ours[shared])

    def test_only_the_wrapper_differs(self):
        from model_based.esp32 import firmware_sources as esp_sources

        esp = bound(chip="esp32c3", interface="uart0")
        theirs = esp_sources(esp, esp.device)
        ours = self.sources()
        differing = {name for name in set(theirs) & set(ours)
                     if theirs[name] != ours[name]}
        self.assertEqual(
            {"Cargo.toml", ".cargo/config.toml", "src/bin/firmware.rs",
             "src/lib.rs", "README.md"},
            differing)

    def test_it_carries_all_three_binaries(self):
        sources = self.sources()
        for binary in ("src/bin/firmware.rs", "src/bin/sim.rs", "src/bin/wasm.rs"):
            self.assertIn(binary, sources)
        manifest = sources["Cargo.toml"]
        for name in ("firmware", "sim", "wasm"):
            self.assertIn(f'name = "{name}"', manifest)


class TestTheManifestNamesWhatThisFamilyNeeds(WithTheImaginaryPart):

    def test_embassy_is_a_dependency_of_the_chip_target_only(self):
        """Or a host build of the simulator pulls in a HAL it cannot use, and
        the wasm build pulls in one that does not exist for it."""
        manifest = self.sources()["Cargo.toml"]
        head, _, tail = manifest.partition(f"[target.{TARGET}.dependencies]")
        # Dependency lines only: the comment above the section says the word.
        declared = [line for line in head.splitlines()
                    if line and not line.startswith("#")]
        self.assertEqual([], [line for line in declared if "embassy" in line])
        self.assertIn("embassy-stm32", tail)
        self.assertIn('"stm32f407vg"', tail, "the part's own cargo feature")

    def test_embedded_io_is_pinned_to_what_this_familys_hal_uses(self):
        """The finding that cost the first build of this.

        `embedded-io` went to 0.7 and the HALs did not move together: esp-hal
        carries both behind features, embassy-stm32 takes 0.7 only. Two
        versions of one trait crate in a graph do not unify, and the failure
        reads as `BufferedUartTx: embedded_io::Write is not satisfied` -- about
        a trait that is manifestly implemented -- with the note about multiple
        versions several lines further down where it is easy to skim past.
        """
        self.assertEqual(("embedded-io", "0.7"), STM32_HAL_DEPENDENCIES[0])
        manifest = self.sources()["Cargo.toml"]
        self.assertIn('embedded-io = "0.7"', manifest)
        self.assertIn('embedded-io-async = "0.7"', manifest)

    def test_the_portable_crate_asks_for_a_range_instead(self):
        """It names no HAL, so pinning one would choose a team's ecosystem
        for them."""
        from model_based.codegen_hal import PORTABLE_DEPENDENCIES
        from model_based.project import generate_cargo_toml

        self.assertEqual(("embedded-io", ">=0.6, <0.8"), PORTABLE_DEPENDENCIES[0])
        self.assertIn('embedded-io = ">=0.6, <0.8"',
                      generate_cargo_toml(bound(chip="esp32c3", interface="uart0")))

    def test_the_linker_script_is_named_and_the_reason_is_written_down(self):
        config = self.sources()[".cargo/config.toml"]
        self.assertIn("-Tlink.x", config)
        self.assertIn("STILL SUCCEEDS", config,
                      "the failure mode has to be next to the flag that avoids it")
        self.assertIn("probe-rs run --chip STM32F407VGTx", config)

    def test_no_memory_x_is_generated(self):
        """embassy-stm32's `memory-x` feature writes one from the chip feature.

        Writing a second would be two descriptions of one part's memory map,
        and the day they disagreed it would present as a board that links and
        will not boot.
        """
        sources = self.sources()
        self.assertNotIn("memory.x", sources)
        self.assertNotIn("build.rs", sources)
        self.assertIn('"memory-x"', sources["Cargo.toml"])


class TestTheChipBinary(WithTheImaginaryPart):

    def test_it_names_the_peripheral_and_the_pins_from_one_table(self):
        firmware = self.sources()["src/bin/firmware.rs"]
        for value in DEFAULT_USART.values():
            self.assertIn(value, firmware)

    def test_it_warns_that_the_usb_socket_will_show_nothing(self):
        """The failure that costs the most: the firmware runs perfectly and
        says nothing into the socket somebody is watching."""
        firmware = self.sources()["src/bin/firmware.rs"]
        self.assertIn("own USB socket", firmware)

    def test_a_model_with_timers_waits_for_a_byte_or_a_timer_whichever_first(self):
        """A blocking read would stop the clock on a quiet bus.

        `verify` reported 0/19 on this project's own sensor-node example for
        as long as timers had existed, for the neighbouring reason. A control
        law that only runs when a message arrives is not a control law.
        """
        document = bound(SENSOR)
        self.assertTrue(document.device.timers, "the premise of this test")
        firmware = self.sources(SENSOR)["src/bin/firmware.rs"]
        self.assertIn("select(", firmware)
        self.assertIn("Timer::at(next)", firmware)
        for timer in document.device.timers:
            self.assertIn(f"app.on_{timer.event}(&mut port)", firmware)
            self.assertIn(f"due_{timer.event} += every_{timer.event}", firmware)

    def test_a_model_with_no_timers_has_no_clock_at_all(self):
        document = bound(THERMOSTAT)
        if document.device.timers:
            self.skipTest("the thermostat now declares timers")
        firmware = self.sources(THERMOSTAT)["src/bin/firmware.rs"]
        self.assertNotIn("Timer::at", firmware)
        self.assertNotIn("embassy_time", firmware)

    def test_the_sink_is_the_generated_adapter_and_not_a_hand_written_one(self):
        """`codegen_hal.py` exists so that an STM32 team does not write this.

        Its docstring names this exact case. If the STM32 binary had needed
        its own `impl Sink`, the file would have been wrong about its own
        purpose.
        """
        firmware = self.sources()["src/bin/firmware.rs"]
        self.assertIn("Serial::new(uart_tx)", firmware)
        self.assertNotIn("impl Sink", firmware)


class TestTheReadmeIsHonestAboutTheFlash(WithTheImaginaryPart):

    def test_it_names_the_route_a_person_can_actually_take(self):
        readme = self.sources()["README.md"]
        self.assertIn("probe-rs", readme)
        self.assertIn("SWD", readme)
        self.assertIn("STM32F407VGTx", readme)

    def test_it_says_the_running_image_is_not_attested(self):
        readme = self.sources()["README.md"]
        self.assertIn("SPI_FLASH_MD5", readme)
        # Wrapped across a line in the prose, so compare on the flattened text.
        self.assertIn("cannot attest", " ".join(readme.split()))
        self.assertIn("compared: false", readme)


class TestFlatImage(unittest.TestCase):
    """The ELF reader, and the failure it exists to catch."""

    def test_it_refuses_something_that_is_not_an_elf(self):
        with self.assertRaises(ValueError):
            flat_image(b"not an ELF at all, not even close")

    def test_an_elf_with_nothing_loadable_names_the_likely_cause(self):
        """The whole reason this function is in the pipeline.

        Without `-Tlink.x` the linker keeps no vector table, garbage-collects
        the program, and still produces a valid ELF. Build, flash and verify
        all report success and the board does nothing.
        """
        import struct

        header = bytearray(52)
        header[:4] = b"\x7fELF"
        header[4], header[5] = 1, 1                       # 32-bit, little
        struct.pack_into("<I", header, 0x1C, 52)          # e_phoff
        struct.pack_into("<HH", header, 0x2A, 32, 0)      # phentsize, phnum
        with self.assertRaises(ValueError) as raised:
            flat_image(bytes(header))
        self.assertIn("link.x", str(raised.exception))


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{TARGET} not installed")
class TestItCompilesForTheRealTarget(WithTheImaginaryPart):
    """The one claim about the generated Rust that a reading test cannot make.

    Still not a claim about a board: this says the crate compiles, links and
    holds a plausible amount of code. Whether the pins are the right pins, and
    whether the part answers, needs hardware and is stated as untested in
    `verify`'s report.
    """

    @classmethod
    def setUpClass(cls):
        cls._patch = unittest.mock.patch.dict(CHIPS, {F407.name: F407})
        cls._patch.start()
        from model_based.verify import build_pipeline

        cls.document = bound(SENSOR)
        cls.report, _image, cls.steps = build_pipeline(cls.document)

    @classmethod
    def tearDownClass(cls):
        cls._patch.stop()

    def setUp(self):
        pass          # the patch is class-scoped here

    def stage(self, name):
        return next((s for s in self.report.stages if s.name == name), None)

    def test_the_firmware_builds(self):
        built = self.stage("build-firmware")
        self.assertIsNotNone(built, [s.name for s in self.report.stages])
        self.assertTrue(built.ok, built.detail[-3000:])
        self.assertEqual(TARGET, built.evidence["target"])

    def test_the_image_is_measured_and_fits(self):
        artifact = self.stage("artifact")
        self.assertIsNotNone(artifact, [s.name for s in self.report.stages])
        self.assertTrue(artifact.ok, artifact.detail)
        self.assertGreater(artifact.evidence["image_bytes"], 512)
        self.assertLess(artifact.evidence["image_bytes"], F407.flash_bytes)
        self.assertEqual("0x08000000", artifact.evidence["base"])

    def test_no_esp_image_stage_ran(self):
        """`image` builds an ESP-IDF container. There is nothing to contain."""
        self.assertIsNone(self.stage("image"))


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{TARGET} not installed")
class TestTheLedgerSaysWhatItCannotProve(WithTheImaginaryPart):
    """Observe-only, and the missing link STATED rather than omitted."""

    @classmethod
    def setUpClass(cls):
        cls._patch = unittest.mock.patch.dict(CHIPS, {F407.name: F407})
        cls._patch.start()
        from model_based.verify import verify

        cls.report = verify(bound(SENSOR))

    @classmethod
    def tearDownClass(cls):
        cls._patch.stop()

    def setUp(self):
        pass

    def names(self):
        return [s.name for s in self.report.stages]

    def test_the_stages_that_would_be_meaningless_are_absent(self):
        """Producing them anyway would be evidence-shaped and not evidence.

        There is no chip-detect register to read, nothing was written to
        flash, and no device computes a digest of its own storage.
        """
        for absent in ("identify", "flash", "verify-flash", "image"):
            self.assertNotIn(absent, self.names())

    def test_provenance_is_a_stage_rather_than_a_silence(self):
        stage = next(s for s in self.report.stages if s.name == "provenance")
        self.assertIs(False, stage.evidence["compared"])
        self.assertIn("cannot attest", stage.detail)
        self.assertIn("SPI_FLASH_MD5", stage.detail)
        self.assertIn("probe-rs", stage.detail)

    def test_the_run_does_not_claim_to_have_compared_anything(self):
        """`Report.uncompared` already means this, and already blocks a
        VERIFIED claim. Reusing it beat inventing a second mechanism."""
        self.assertIn("provenance", [s.name for s in self.report.uncompared])
        self.assertFalse(self.report.as_dict()["compared"])

    def test_the_behaviour_stage_still_ran_and_still_means_something(self):
        """"Not attested" is not "not tested". The part's behaviour against
        the model is a real result; it is a different one."""
        stage = next(s for s in self.report.stages if s.name == "behaviour")
        self.assertTrue(stage.ok, stage.detail)
        self.assertTrue(stage.evidence.get("rows"))
        self.assertTrue(all(row["match"] for row in stage.evidence["rows"]))

    def test_the_boot_stage_does_not_imply_the_built_image_is_running(self):
        stage = next(s for s in self.report.stages if s.name == "boot")
        self.assertIn("HOST BUILD", stage.detail)
        self.assertIn("not executed here", stage.evidence["note"])


class TestTheFamilyDispatchHasNoDefault(unittest.TestCase):
    """A fallback would generate an esp-hal manifest for a Cortex-M part."""

    def test_an_unknown_family_is_refused_by_name(self):
        from model_based.firmware import firmware_sources as dispatch

        stranger = Chip("imaginary", "nrf", "thumbv7em-none-eabihf")
        with unittest.mock.patch.dict(CHIPS, {stranger.name: stranger}):
            document = bound(chip="imaginary")
            with self.assertRaises(DeviceError) as raised:
                dispatch(document, document.device)
        self.assertIn("nrf", str(raised.exception))

    def test_each_known_family_reaches_its_own_generator(self):
        from model_based import esp32, stm32
        from model_based.firmware import firmware_sources as dispatch

        with unittest.mock.patch.dict(CHIPS, {F407.name: F407}):
            document = bound(chip="stm32f407vg")
            self.assertEqual(
                stm32.firmware_sources(document, document.device),
                dispatch(document, document.device))
        esp = bound(chip="esp32c3", interface="uart0")
        self.assertEqual(dispatch(esp, esp.device),
                         esp32.firmware_sources(esp, esp.device))


if __name__ == "__main__":
    unittest.main()
