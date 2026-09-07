"""The generated model is not an ESP32 thing.

Everything visible about this project is ESP32: the flasher, the image
format, the Web Serial page, the worked example's chip. An embedded team on
STM32 or nRF reads that and leaves, and the reason they leave is wrong -- the
generated model crate depends on nothing but `libm`, and the ESP-specific half
is the convenience that flashes it, not the code that runs.

That was true by construction and had never been checked, which is the same
thing as not being true. These cases build the generated crate for a
completely different architecture: ARM Cortex-M0, no atomics, no floating
point unit, as far from an Xtensa or RISC-V ESP part as an embedded target
gets.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.project import document_from_dict, generate_sources, write_project

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src/model_based/example-system.json"
THERMOSTAT = ROOT / "examples/thermostat.json"
ATTITUDE = ROOT / "examples/attitude.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: Chosen for being unlike the parts this project flashes.
TARGET = "thumbv6m-none-eabi"


def has_target() -> bool:
    if CARGO is None:
        return False
    proc = subprocess.run(["rustup", "target", "list", "--installed"],
                          capture_output=True, text=True)
    return TARGET in proc.stdout


class TestTheModelCrateDependsOnNothingLocal(unittest.TestCase):
    """Checked by reading, so it holds even where no toolchain is installed."""

    def sources(self, path):
        return generate_sources(document_from_dict(json.loads(path.read_text())))

    #: The peripheral adapters, and nothing else, may name these. They are
    #: the traits the embedded Rust ecosystem agreed on -- the opposite of a
    #: vendor crate, and the reason the generated code is not tied to one.
    ECOSYSTEM = {"embedded_io", "embedded_hal"}

    def test_no_generated_module_imports_a_vendor_crate(self):
        import re

        for path in (EXAMPLE, THERMOSTAT):
            for name, text in self.sources(path).items():
                if not name.endswith(".rs"):
                    continue
                used = set(re.findall(r"\buse ([a-z_0-9]+)::", text))
                allowed = {"crate", "core", "self", "super", "libm"}
                if name == "src/hal.rs":
                    allowed |= self.ECOSYSTEM
                with self.subTest(f"{path.name}:{name}"):
                    self.assertEqual(used - allowed, set(),
                                     f"{name} reaches outside the model")

    def test_only_the_peripheral_adapter_names_a_peripheral_trait(self):
        """The model must not know a HAL exists.

        `hal.rs` is where the two meet, on purpose: everything above it --
        the blocks, the machine, the channels, the app -- is arithmetic and
        bytes, and stays portable to anything with a `Sink`.
        """
        import re

        for path in (EXAMPLE, THERMOSTAT):
            for name, text in self.sources(path).items():
                if not name.endswith(".rs") or name == "src/hal.rs":
                    continue
                used = set(re.findall(r"\buse ([a-z_0-9]+)::", text))
                with self.subTest(f"{path.name}:{name}"):
                    self.assertEqual(set(), used & self.ECOSYSTEM)

    def test_every_dependency_is_there_because_the_model_needs_it(self):
        """The rule libm established, applied to peripherals.

        `libm` appears when an equation calls a transcendental. The peripheral
        traits appear when the model binds to a device. A model that does
        neither is a crate with no dependencies at all, and no vendor is ever
        named.
        """
        from model_based.project import needs_libm

        for path in (EXAMPLE, THERMOSTAT, ATTITUDE):
            document = document_from_dict(json.loads(path.read_text()))
            manifest = self.sources(path)["Cargo.toml"]
            with self.subTest(path.name):
                self.assertNotIn("esp", manifest.lower().replace("espflash", ""))
                self.assertEqual("libm" in manifest, needs_libm(document))
                binds = document.device is not None
                self.assertEqual("embedded-io" in manifest, binds)
                self.assertEqual("embedded-hal" in manifest, binds)

    def test_a_model_that_binds_nothing_has_no_dependencies_at_all(self):
        document = document_from_dict(json.loads(ATTITUDE.read_text()))
        self.assertIsNone(document.device)
        manifest = self.sources(ATTITUDE)["Cargo.toml"]
        self.assertNotIn("embedded", manifest)
        self.assertNotIn("src/hal.rs", self.sources(ATTITUDE))

    def test_the_crate_is_no_std(self):
        for path in (EXAMPLE, THERMOSTAT):
            with self.subTest(path.name):
                self.assertIn("#![no_std]", self.sources(path)["src/lib.rs"])


class TestEachBinaryReachesOnlyWhatItIsAllowedTo(unittest.TestCase):
    """The rule above, extended to `src/bin/`, which it never scanned.

    `generate_sources` emits no binaries, so the cases above have only ever
    seen the library. That was fine while the only binaries were the chip's --
    where naming a vendor is the whole point -- and it stopped being fine the
    moment a THIRD binary appeared whose entire claim is that it names nobody.

    `src/bin/wasm.rs` passed the rule by not being looked at, which is the same
    thing as not passing it. So the allow-list is per binary and exhaustive: an
    unlisted binary fails loudly rather than being waved through, because a
    check that quietly ignores new files is a check that decays into a comment.
    """

    #: One entry per generated binary. `crate` stands for the generated crate's
    #: own name, which varies with the document.
    ALLOWED = {
        # The host simulator: `std`, because it is a process on a laptop.
        "src/bin/sim.rs": {"std", "crate"},
        # The chip's binary, and the ONE place a vendor may be named. Every
        # line of the model above it is portable precisely so that this file
        # can be the only one that is not.
        "src/bin/firmware.rs": {"esp_hal", "esp_bootloader_esp_idf", "crate"},
        # The browser's. `core` and the model, and nothing else -- no
        # `wasm_bindgen`, no allocator, no glue. This is the assertion that
        # keeps that a fact rather than a memory.
        "src/bin/wasm.rs": {"core", "crate"},
    }

    def binaries(self, path):
        from model_based.esp32 import firmware_sources

        document = document_from_dict(json.loads(path.read_text()))
        assert document.device is not None
        sources = firmware_sources(document, document.device)
        return document.crate_name, {
            name: text for name, text in sources.items()
            if name.startswith("src/bin/")
        }

    def test_every_generated_binary_is_on_the_list(self):
        """An unlisted binary is a hole, not an exemption."""
        for path in (EXAMPLE, THERMOSTAT):
            _crate, bins = self.binaries(path)
            with self.subTest(path.name):
                self.assertEqual(set(), set(bins) - set(self.ALLOWED),
                                 "a generated binary nothing checks")

    def test_every_entry_on_the_list_is_actually_generated(self):
        """And a list that outlives what it describes is a permission slip."""
        seen = set()
        for path in (EXAMPLE, THERMOSTAT):
            _crate, bins = self.binaries(path)
            seen |= set(bins)
        self.assertEqual(set(), set(self.ALLOWED) - seen)

    def test_no_binary_reaches_past_its_allowance(self):
        import re

        for path in (EXAMPLE, THERMOSTAT):
            crate, bins = self.binaries(path)
            for name, text in bins.items():
                used = set(re.findall(r"\buse ([a-z_0-9]+)::", text))
                used = {"crate" if item == crate else item for item in used}
                with self.subTest(f"{path.name}:{name}"):
                    self.assertEqual(set(), used - self.ALLOWED[name],
                                     f"{name} reaches outside its allowance")

    def test_the_browser_binary_names_no_binding_generator(self):
        """Said separately from the import rule, because it is the CLAIM.

        `wasm-bindgen` exists to marshal `String`, `Vec` and closures. None of
        those appear in an interface that takes one byte per call and returns a
        count, so the tool would buy nothing and would cost a second host CLI
        pinned to the crate version, a JavaScript glue module in an editor that
        has no build step, and an allocator in a crate that advertises none.
        """
        for path in (EXAMPLE, THERMOSTAT):
            _crate, bins = self.binaries(path)
            with self.subTest(path.name):
                self.assertNotIn("wasm_bindgen", bins["src/bin/wasm.rs"])
                self.assertNotIn("wasm-bindgen", bins["src/bin/wasm.rs"])
                self.assertNotIn("extern crate alloc", bins["src/bin/wasm.rs"])


@unittest.skipUnless(has_target(), f"{TARGET} not installed")
class TestItBuildsForAnUnrelatedArchitecture(unittest.TestCase):
    def build(self, path, extra=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(document_from_dict(json.loads(path.read_text())), tmp)
            if extra:
                (Path(root) / "src" / "consumer.rs").write_text(extra)
                lib = Path(root) / "src" / "lib.rs"
                lib.write_text(lib.read_text() + "\npub mod consumer;\n")
            proc = subprocess.run(
                [CARGO, "build", "--offline", "--release", "--target", TARGET],
                cwd=root, capture_output=True, text=True, timeout=900)
        return proc

    def test_the_worked_example_builds_for_cortex_m0(self):
        proc = self.build(EXAMPLE)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])

    def test_the_second_model_builds_for_cortex_m0(self):
        proc = self.build(THERMOSTAT)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])

    def test_somebody_elses_peripherals_drive_it(self):
        """The claim that the generated code is not ESP-only.

        Nothing here is a real HAL: it is two stubs implementing the traits
        every HAL implements, on an architecture the project has never run on.
        If the adapters named a vendor type, or the app insisted on one, this
        would not build -- and the alternative is what every team on another
        part had to do instead, which is write this adapter themselves.
        """
        consumer = '''
//! Peripherals from a HAL that is not the one this was developed against.
use embedded_hal::i2c::{ErrorType as I2cErrorType, I2c, Operation, SevenBitAddress};
use embedded_io::{ErrorType as IoErrorType, Write};

use crate::app::App;
use crate::hal::{I2cLink, Serial};

/// These stubs cannot fail, and the traits still want an error type.
#[derive(Debug)]
pub struct Never;

impl core::fmt::Display for Never {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        f.write_str("this cannot happen")
    }
}

// `embedded-io` 0.7 requires `Error: core::error::Error`, which 0.6 did not.
// The generated crate asks for `>=0.6, <0.8` -- it names no HAL, so pinning
// one would decide for a team which ecosystem they are allowed to be in --
// and cargo resolves the newest that fits unless somebody else's HAL pins
// lower. So a consumer has to satisfy the stricter bound, and this stub is
// the project's own worked example of what one looks like.
impl core::error::Error for Never {}

impl embedded_io::Error for Never {
    fn kind(&self) -> embedded_io::ErrorKind {
        embedded_io::ErrorKind::Other
    }
}

impl embedded_hal::i2c::Error for Never {
    fn kind(&self) -> embedded_hal::i2c::ErrorKind {
        embedded_hal::i2c::ErrorKind::Other
    }
}

pub struct TheirUart {
    pub sent: usize,
}

impl IoErrorType for TheirUart {
    type Error = Never;
}

impl Write for TheirUart {
    fn write(&mut self, bytes: &[u8]) -> Result<usize, Never> {
        self.sent += bytes.len();
        Ok(bytes.len())
    }
    fn flush(&mut self) -> Result<(), Never> {
        Ok(())
    }
}

pub struct TheirI2c {
    pub spoke_to: u8,
}

impl I2cErrorType for TheirI2c {
    type Error = Never;
}

impl I2c<SevenBitAddress> for TheirI2c {
    fn transaction(
        &mut self,
        address: SevenBitAddress,
        _operations: &mut [Operation<\'_>],
    ) -> Result<(), Never> {
        self.spoke_to = address;
        Ok(())
    }
}

/// The model, on those peripherals. No adapter written by hand.
pub fn run(uart: TheirUart, bus: TheirI2c) -> (usize, u8) {
    let mut app = App::new();
    let mut serial = Serial::new(uart);
    let mut i2c = I2cLink::new(bus);
    // A frame delimiter, which the decoder answers by doing nothing -- the
    // point is that both peripherals are valid places to answer into.
    app.push(0x00, &mut serial);
    app.push(0x00, &mut i2c);
    (serial.release().sent, i2c.bus.spoke_to)
}
'''
        proc = self.build(EXAMPLE, consumer)
        self.assertEqual(proc.returncode, 0, proc.stderr[-4000:])

    def test_somebody_elses_firmware_can_call_it(self):
        """Building is not the same as being usable.

        This is the shape of the code a team on another part would write: a
        module of theirs that steps the control law, dispatches an event and
        encodes a message, with no ESP anything in sight. If the generated API
        needed the firmware crate around it, this would not compile.
        """
        consumer = '''
//! What a team on some other part would write.
use crate::blocks::Model;
use crate::hatch::{Event, Hatch, State};
use crate::channels;

pub struct Controller {
    law: Model,
    supervisor: Hatch,
}

impl Controller {
    pub const fn new() -> Self {
        Self { law: Model::new(), supervisor: Hatch::new() }
    }

    /// One control period, driven by whatever clock they already have.
    pub fn tick(&mut self, setpoint: f32, measured: f32, out: &mut [u8]) -> usize {
        let command = self.law.step(setpoint, measured);
        self.supervisor.command = command;
        self.supervisor.dispatch(Event::Tick);
        let status = channels::Telemetry {
            pos: 0.0,
            current_ma: (command * 1000.0) as i16,
            state: self.supervisor.state() as u8,
            seq: 0,
        };
        status.encode(out).unwrap_or(0)
    }

    pub fn faulted(&self) -> bool {
        self.supervisor.state() == State::Fault
    }
}
'''
        proc = self.build(EXAMPLE, extra=consumer)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])


class TestThePeripheralAdapters(unittest.TestCase):
    """`src/hal.rs`: the piece every team on another part used to write."""

    def hal(self, address=None):
        raw = json.loads(EXAMPLE.read_text())
        if address is not None:
            raw["device"]["i2c_address"] = address
        return generate_sources(document_from_dict(raw))["src/hal.rs"]

    def test_the_modelled_i2c_address_reaches_the_adapter(self):
        """It is where the peer listens. Defaulting it in the generated code
        would mean the model said one thing and the binary did another."""
        self.assertIn("address: 0x42", self.hal())
        self.assertIn("address: 0x1c", self.hal(0x1C))

    def test_it_binds_traits_rather_than_a_vendor(self):
        text = self.hal()
        self.assertIn("impl<T: embedded_io::Write> Sink for Serial<T>", text)
        self.assertIn("impl<T: embedded_hal::i2c::I2c> Sink for I2cLink<T>", text)
        self.assertNotIn("esp", text.lower())

    def test_it_says_what_it_cannot_do(self):
        """`embedded-hal` models no I2C target, so the far side of an I2C link
        is not generated. Saying so beats generating something that works on
        one HAL and nowhere else."""
        self.assertIn("no I2C target", self.hal())


class TestTheCrateExplainsItself(unittest.TestCase):
    """The artifact a team receives may be the only thing they read.

    Everything else about this project is ESP32, and an evaluator on another
    part who opens the generated crate should not have to infer that none of
    that applies to them.
    """

    def readme(self, path):
        """Whitespace-normalised: where a sentence wraps is not the claim."""
        text = generate_sources(
            document_from_dict(json.loads(path.read_text())))["README.md"]
        return " ".join(text.split())

    def test_a_generated_crate_carries_one(self):
        for path in (EXAMPLE, THERMOSTAT):
            with self.subTest(path.name):
                self.assertIn("# ", self.readme(path))

    def test_it_says_the_esp_half_is_optional(self):
        text = self.readme(EXAMPLE)
        self.assertIn("not a requirement", text)
        self.assertIn("any `no_std` target", text)

    def test_it_names_the_dependency_truthfully(self):
        from model_based.project import needs_libm

        for path in (EXAMPLE, THERMOSTAT):
            document = document_from_dict(json.loads(path.read_text()))
            text = self.readme(path)
            with self.subTest(path.name):
                if needs_libm(document):
                    self.assertIn("depends on `libm`", text)
                else:
                    self.assertIn("not even `libm`", text)
                # And what binding to a peripheral pulls in, which is the
                # other half of the same honesty.
                self.assertEqual(document.device is not None,
                                 "embedded-hal" in text,
                                 "the README has to say what it pulls in")

    def test_it_names_the_surface_that_exists(self):
        text = self.readme(EXAMPLE)
        self.assertIn("blocks::Model", text)
        self.assertIn("hatch::Hatch", text)

    def test_it_is_written_out_with_the_crate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(
                document_from_dict(json.loads(EXAMPLE.read_text())), tmp)
            self.assertTrue((Path(root) / "README.md").exists())


@unittest.skipUnless(has_target(), f"{TARGET} not installed")
class TestTheApplicationLayerComesWithIt(unittest.TestCase):
    """The piece it would be reasonable to expect a tool to write.

    The model alone is arithmetic and a jump table; something still has to
    decode a frame, work out which events it raises, run the graph, dispatch
    and publish. That loop existed, mentioned no chip, and was generated only
    inside the ESP32 firmware crate -- so a team on any other part received
    the model and wrote the loop themselves, from an example they could not
    build.

    It is now part of an ordinary `generate`, and all that is left for them is
    the HAL binding: one `Sink`, however their UART works.
    """

    def build_with(self, path, consumer):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(document_from_dict(json.loads(path.read_text())), tmp)
            (Path(root) / "src" / "port.rs").write_text(consumer)
            lib = Path(root) / "src" / "lib.rs"
            lib.write_text(lib.read_text() + "\npub mod port;\n")
            return subprocess.run(
                [CARGO, "build", "--offline", "--release", "--target", TARGET],
                cwd=root, capture_output=True, text=True, timeout=900)

    def test_a_hal_binding_is_all_that_is_left_to_write(self):
        port = '''
//! Everything a team on another part has to supply: somewhere to put bytes.
use crate::app::{App, Sink};

/// Their UART, whatever it is. A fixed buffer here stands in for it.
pub struct Uart {
    pub out: [u8; 256],
    pub used: usize,
}

impl Sink for Uart {
    fn write(&mut self, bytes: &[u8]) {
        let end = (self.used + bytes.len()).min(self.out.len());
        self.out[self.used..end].copy_from_slice(&bytes[..end - self.used]);
        self.used = end;
    }
}

pub struct Firmware {
    app: App,
    uart: Uart,
}

impl Firmware {
    pub fn new() -> Self {
        Self { app: App::new(), uart: Uart { out: [0; 256], used: 0 } }
    }

    /// Called from their interrupt, their RTOS task, their `loop {}`.
    /// A byte at a time, which is what a UART hands you.
    pub fn on_bytes(&mut self, chunk: &[u8]) {
        for byte in chunk {
            self.app.push(*byte, &mut self.uart);
        }
    }

    pub fn sent(&self) -> &[u8] {
        &self.uart.out[..self.uart.used]
    }
}
'''
        proc = self.build_with(EXAMPLE, port)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])

    def test_the_second_model_gets_one_too(self):
        """Different machine, different channels, same shape of binding."""
        port = '''
use crate::app::{App, Sink};

pub struct Nowhere;
impl Sink for Nowhere {
    fn write(&mut self, _bytes: &[u8]) {}
}

pub fn drive(app: &mut App, chunk: &[u8]) {
    for byte in chunk {
        app.push(*byte, &mut Nowhere);
    }
}
'''
        proc = self.build_with(THERMOSTAT, port)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])


class TestTheLayerIsNotChipSpecific(unittest.TestCase):
    """Checked by reading, so it holds where no toolchain is installed."""

    def sources(self, path):
        return generate_sources(document_from_dict(json.loads(path.read_text())))

    def test_the_application_layer_is_generated(self):
        for path in (EXAMPLE, THERMOSTAT):
            with self.subTest(path.name):
                sources = self.sources(path)
                self.assertIn("src/app.rs", sources)
                self.assertIn("src/framing.rs", sources)

    def test_it_names_no_chip(self):
        import re

        for path in (EXAMPLE, THERMOSTAT):
            text = self.sources(path)["src/app.rs"]
            with self.subTest(path.name):
                self.assertEqual(
                    re.findall(r"esp_hal|esp_bootloader|xtensa|riscv", text), [])

    def test_a_document_with_no_device_gets_only_the_model(self):
        """A feature that rewrites models which do not use it is not a feature."""
        raw = json.loads(EXAMPLE.read_text())
        raw.pop("device")
        sources = generate_sources(document_from_dict(raw))
        self.assertNotIn("src/app.rs", sources)
        self.assertNotIn("src/framing.rs", sources)

    def test_the_readme_says_what_is_left_to_write(self):
        from model_based.project import generate_sources as gen

        text = " ".join(gen(document_from_dict(
            json.loads(EXAMPLE.read_text())))["README.md"].split())
        self.assertIn("What is left for you to write", text)
        self.assertIn("impl app::Sink", text)
        self.assertIn("push(byte", text)

    def test_a_model_with_no_device_does_not_promise_one(self):
        from model_based.project import generate_sources as gen

        raw = json.loads(EXAMPLE.read_text())
        raw.pop("device")
        text = gen(document_from_dict(raw))["README.md"]
        self.assertNotIn("What is left for you to write", text)
        self.assertNotIn("app::Sink", text)


class TestATimerIsPartOfTheModel(unittest.TestCase):
    """A control law runs on a period, whether or not anything arrived.

    Every way into the application used to be a byte. The worked example's
    "tick" was a message with a non-zero field, which works because a test
    harness sends those messages and cannot express the ordinary shape of
    embedded control. A block could already declare `rate_hz` and the schedule
    already divided down from a base clock; nothing connected that to anything
    that ran.
    """

    def timed(self, hz=100.0, event="tick"):
        raw = json.loads(EXAMPLE.read_text())
        raw["device"]["timers"] = [{"event": event, "hz": hz,
                                    "doc": "the control period"}]
        return raw

    def app(self, raw):
        return generate_sources(document_from_dict(raw))["src/app.rs"]

    def test_it_generates_an_entry_point_and_says_how_often(self):
        text = self.app(self.timed())
        self.assertIn("pub fn on_tick<S: Sink>", text)
        self.assertIn("pub const TICK_HZ: f32 = 100.0;", text)
        self.assertIn("Raised every 10 ms", text)

    def test_the_period_reaches_the_generated_constant(self):
        self.assertIn("pub const TICK_HZ: f32 = 20.0;", self.app(self.timed(hz=20.0)))

    def test_a_timed_control_law_runs_on_the_freshest_sample(self):
        """A timer has no message behind it. Reading the one that last arrived
        is what a real device does: samples come when they come."""
        text = self.app(self.timed())
        self.assertIn("self.last = message;", text)
        self.assertIn("self.blocks.step((self.last.open", text)
        self.assertIn("pub fn on_tick", text)

    def test_a_model_with_no_timer_is_generated_exactly_as_before(self):
        plain = self.app(json.loads(EXAMPLE.read_text()))
        self.assertNotIn("on_tick", plain)
        self.assertNotIn("self.last", plain)

    def test_a_timer_on_an_event_the_machine_lacks_is_refused(self):
        from model_based.project import validate_document

        findings = validate_document(document_from_dict(self.timed(event="nope")))
        self.assertIn("unknown-event",
                      [f.code for f in findings if f.subject.startswith("device:timers")])

    def test_a_rate_of_zero_is_refused(self):
        from model_based.project import validate_document

        findings = validate_document(document_from_dict(self.timed(hz=0.0)))
        self.assertIn("bad-rate",
                      [f.code for f in findings if f.subject.startswith("device:timers")])

    def test_an_event_raised_by_both_a_timer_and_a_message_is_flagged(self):
        """It runs at the period plus whatever arrives, which is rarely meant."""
        from model_based.project import validate_document

        findings = validate_document(document_from_dict(self.timed()))
        self.assertIn("event-from-two-sources", [f.code for f in findings])


@unittest.skipUnless(has_target(), f"{TARGET} not installed")
class TestATimedFirmwareBuildsForCortexM0(unittest.TestCase):
    def test_a_periodic_control_law_needs_only_a_timer_and_a_sink(self):
        raw = json.loads(EXAMPLE.read_text())
        raw["device"]["timers"] = [{"event": "tick", "hz": 100.0}]
        port = '''
//! A periodic control law on somebody else's part. No messages required.
use crate::app::{App, Sink};

pub struct Uart;
impl Sink for Uart {
    fn write(&mut self, _bytes: &[u8]) { /* their HAL */ }
}

pub struct Firmware { app: App, uart: Uart }

impl Firmware {
    pub fn new() -> Self { Self { app: App::new(), uart: Uart } }

    /// Their timer interrupt, configured from the model's own constant.
    pub fn on_timer(&mut self) {
        self.app.on_tick(&mut self.uart);
    }

    /// How often they must call it, according to the model.
    pub const fn hz() -> f32 { App::TICK_HZ }

    /// Bytes still arrive when they arrive.
    pub fn on_byte(&mut self, byte: u8) {
        self.app.push(byte, &mut self.uart);
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(document_from_dict(raw), tmp)
            (Path(root) / "src" / "port.rs").write_text(port)
            lib = Path(root) / "src" / "lib.rs"
            lib.write_text(lib.read_text() + "\npub mod port;\n")
            proc = subprocess.run(
                [CARGO, "build", "--offline", "--release", "--target", TARGET],
                cwd=root, capture_output=True, text=True, timeout=900)
        self.assertEqual(proc.returncode, 0, proc.stderr[-3000:])
