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
