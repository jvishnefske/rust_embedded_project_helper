"""The oracle: the generated crate must compile, and then must BEHAVE.

Compiling is the cheaper half and catches most generator bugs -- a bad float
literal, a wrong arity, a variant that does not exist. It cannot catch the
expensive half. Emitting `pos` where the model said `step`, or trying rows in
the wrong order, or writing the wire format big-endian all compile perfectly
and are wrong, so the machine and the channels are exercised through a real
`Transport` implementation and asserted against the model.

The equations get the strongest check of the three: the same expression is
evaluated by rustc and by this module's own interpreter, and the two must
agree. That is the language-agnostic claim, tested rather than asserted.

Everything here skips cleanly without cargo, so the suite still runs anywhere.
"""

import json
import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based import expr
from model_based.project import document_from_dict, generate_sources, write_project

CARGO = os.environ.get("CARGO") or shutil.which("cargo")
EXAMPLE = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-system.json"

#: The generated crate needs `libm`, which a machine that has never fetched it
#: cannot resolve offline. That is an environment problem rather than a model
#: problem, so it skips rather than fails.
UNRESOLVED = "no matching package"


def example():
    return document_from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


def cargo(*args, cwd=None):
    return subprocess.run([CARGO, *args], capture_output=True, text=True,
                          timeout=600, cwd=cwd)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestGeneratedCrate(unittest.TestCase):
    def test_the_example_document_compiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(example(), tmp)
            proc = cargo("build", "--release", "--manifest-path", str(root / "Cargo.toml"))
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_the_machine_and_the_channels_behave_as_modelled(self):
        """Rows in order, entry actions on entry, and a byte-exact round trip."""
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(example(), tmp)
            (root / "tests").mkdir()
            (root / "tests" / "behaviour.rs").write_text(BEHAVIOUR, encoding="utf-8")
            proc = cargo("test", "--manifest-path", str(root / "Cargo.toml"))
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_rust_and_python_agree_on_every_equation(self):
        """The whole language-agnostic claim, checked against two runtimes.

        The Rust half is compiled and run; the Python half is this package's
        interpreter. A renderer that drops parentheses or picks the wrong
        `libm` symbol disagrees here.
        """
        document = example()
        bindings = {"r": 2.5, "target": 1.0, "current": 0.25, "rate": 4.0,
                    "dt": 0.05, "a": 2.0, "x": -9.0}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "Cargo.toml").write_text(
                '[package]\nname = "check"\nversion = "0.1.0"\nedition = "2021"\n\n'
                '[dependencies]\nlibm = "0.2"\n', encoding="utf-8")
            (root / "src" / "equations.rs").write_text(
                generate_sources(document)["src/equations.rs"], encoding="utf-8")

            calls = []
            for equation in document.equations:
                args = ", ".join(f"{bindings[p]}f32" for p in equation.parameters())
                calls.append(
                    f'    println!("{equation.name} {{:?}}", equations::{equation.name}({args}));'
                )
            (root / "src" / "main.rs").write_text(
                "mod equations;\n\nfn main() {\n" + "\n".join(calls) + "\n}\n",
                encoding="utf-8")

            proc = cargo("run", "--quiet", "--manifest-path", str(root / "Cargo.toml"))
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(proc.returncode, 0, proc.stderr)

        printed = dict(line.split(" ", 1) for line in proc.stdout.strip().splitlines())
        for equation in document.equations:
            with self.subTest(equation.name):
                expected = expr.evaluate(equation.ast, bindings)
                actual = printed[equation.name]
                if isinstance(expected, bool):
                    self.assertEqual(actual, "true" if expected else "false")
                else:
                    # f32 against Python's f64: the tolerance is single
                    # precision, not a fudge factor.
                    self.assertTrue(
                        math.isclose(float(actual), expected, rel_tol=1e-6, abs_tol=1e-6),
                        f"rust said {actual}, python said {expected}",
                    )


BEHAVIOUR = r"""
// Written by the Python test suite. The crate under test is `no_std`; this
// harness is not, which is the normal relationship between the two.
use hatch::channels::{self, ChannelError, Endpoint, Telemetry, Transport};
use hatch::hatch::{Event, Hatch, State};

/// The smallest transport that can be wrong: one message, straight back.
struct Loopback(Vec<u8>);

impl Transport for Loopback {
    fn send(&mut self, _endpoint: &Endpoint, bytes: &[u8]) -> Result<(), ChannelError> {
        self.0 = bytes.to_vec();
        Ok(())
    }
    fn recv(&mut self, _endpoint: &Endpoint, buf: &mut [u8])
        -> Result<Option<usize>, ChannelError> {
        if self.0.is_empty() {
            return Ok(None);
        }
        let n = self.0.len();
        buf[..n].copy_from_slice(&self.0);
        self.0.clear();
        Ok(Some(n))
    }
}

#[test]
fn the_machine_follows_its_table() {
    let mut machine = Hatch::new();
    assert_eq!(machine.state(), State::Closed);
    assert!(!machine.dispatch(Event::Tick), "closed ignores tick");
    assert!(machine.dispatch(Event::CmdOpen));
    assert_eq!(machine.state(), State::Opening);

    // The guarded rows are tried in order: the internal one runs while
    // `pos < 1`, and the second carries it to `open` once it is not.
    for _ in 0..40 {
        machine.dispatch(Event::Tick);
    }
    assert_eq!(machine.state(), State::Open);
    assert!(machine.dispatch(Event::CmdClose));
    assert_eq!(machine.state(), State::Closed);
}

#[test]
fn entry_actions_run_on_entry() {
    let mut machine = Hatch::new();
    machine.dispatch(Event::CmdOpen);
    machine.dispatch(Event::Tick);
    assert!(machine.pos > 0.0);
    machine.dispatch(Event::Overcurrent);
    assert_eq!(machine.state(), State::Fault);
    assert_eq!(machine.pos, 0.0, "fault's entry action resets travel");
}

#[test]
fn a_channel_round_trips_byte_for_byte() {
    let mut transport = Loopback(Vec::new());
    let sent = Telemetry { pos: 0.75, current_ma: -1234, state: 2, seq: 9 };
    assert_eq!(Telemetry::WIRE_SIZE, 8, "one classic CAN frame");
    channels::hatch_telemetry::publish(&mut transport, &sent).unwrap();
    assert_eq!(transport.0.len(), 8, "no padding on the wire");
    let received = channels::hatch_telemetry::poll(&mut transport).unwrap().unwrap();
    assert_eq!(received, sent);
    assert_eq!(channels::hatch_telemetry::poll(&mut transport).unwrap(), None,
               "nothing waiting is Ok(None), not an error");
}

#[test]
fn endpoints_are_constants_taken_from_the_model() {
    assert_eq!(channels::hatch_command::ENDPOINT.id, 291);
    assert_eq!(channels::hatch_command::ENDPOINT.topic, "hatch.command");
    assert_eq!(channels::vehicle_pose::ENDPOINT.port, 9000);
    assert_eq!(channels::ENDPOINTS.len(), 3);
    assert_eq!(channels::TransportKind::Can.max_payload(), Some(8));
    assert!(!channels::TransportKind::Udp.is_reliable());
}
"""


if __name__ == "__main__":
    unittest.main()
