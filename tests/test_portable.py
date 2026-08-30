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

    def test_no_generated_module_imports_a_vendor_crate(self):
        import re

        for path in (EXAMPLE, THERMOSTAT):
            for name, text in self.sources(path).items():
                if not name.endswith(".rs"):
                    continue
                used = set(re.findall(r"\buse ([a-z_0-9]+)::", text))
                with self.subTest(f"{path.name}:{name}"):
                    self.assertEqual(used - {"crate", "core", "self", "super", "libm"},
                                     set(), f"{name} reaches outside the model")

    def test_the_only_dependency_is_libm_and_only_when_needed(self):
        from model_based.project import needs_libm

        for path in (EXAMPLE, THERMOSTAT):
            document = document_from_dict(json.loads(path.read_text()))
            manifest = self.sources(path)["Cargo.toml"]
            with self.subTest(path.name):
                self.assertNotIn("esp", manifest.lower().replace("espflash", ""))
                self.assertEqual("libm" in manifest, needs_libm(document))

    def test_the_crate_is_no_std(self):
        for path in (EXAMPLE, THERMOSTAT):
            with self.subTest(path.name):
                self.assertIn("#![no_std]", self.sources(path)["src/lib.rs"])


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
                    self.assertIn("depends on `libm` and nothing else", text)
                else:
                    self.assertIn("no dependencies at all", text)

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
