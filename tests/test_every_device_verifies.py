"""The gate this project rests on, applied to everything it should be.

`mbsys verify` is the claim: the generated firmware and the model agree,
frame for frame. `test_verify.py` ran it against one document -- the worked
example -- and every other shipped model with a device binding was outside
the gate. `examples/sensor-node.json`, the distributed sensor node, reported

    FAIL behaviour  0/19 telemetry frames match the model
    NOT VERIFIED (virtual device)

and had done so for as long as timers have existed. An evaluator generating
firmware for a devkit found it in forty minutes; the suite never had.

Two separate causes, and the first is this project's signature bug:

  * `DeviceRun.tick` -- the oracle's model of a timer expiry, written when
    timers were, documented, and covered by six tests -- had no caller in
    `verify.py`. The script delivered messages and never advanced the clock,
    so every frame a timer produced was one the model had not predicted.
  * The host simulator fired its timers on `Instant::now()`, so how many
    ticks landed between two arriving messages was a fact about how fast the
    harness happened to run. Nothing can predict that, and a comparison
    against it is not a test.
"""

import json
import unittest
from pathlib import Path

from model_based.project import document_from_dict
from model_based.verify import default_script as build_script
from model_based.verify import verify as run_verify

ROOT = Path(__file__).resolve().parents[1]

DOCUMENTS = sorted(
    list((ROOT / "examples").glob("*.json"))
    + list((ROOT / "src/model_based").glob("example-*.json")))


def load(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


class TestEveryShippedDeviceVerifies(unittest.TestCase):
    """Slow -- it compiles a crate per document -- and the only test that
    would have caught this, because the defect is in the harness rather than
    in anything a unit test drives."""

    def test_the_premise(self):
        """That some shipped document actually binds a device, and that at
        least one of them declares a timer. Without both this file passes by
        checking nothing."""
        bound = [p for p in DOCUMENTS if load(p).device is not None]
        self.assertTrue(bound, "no shipped document binds a device")
        timed = [p for p in bound if load(p).device.timers]
        self.assertTrue(timed, "no shipped document declares a timer, so the "
                               "timer path is untested whatever this says")

    def test_each_one_agrees_with_the_model(self):
        for path in DOCUMENTS:
            document = load(path)
            if document.device is None:
                continue
            with self.subTest(path.name):
                report = run_verify(document, document.device)
                behaviour = next((s for s in report.stages
                                  if s.name == "behaviour"), None)
                trail = "; ".join(f"{st.name}={'ok' if st.ok else 'FAIL'} "
                                  f"{st.detail}" for st in report.stages)
                self.assertIsNotNone(
                    behaviour, f"the chain stopped before the comparison: {trail}")
                self.assertTrue(behaviour.ok, trail)


class TestTheScriptAdvancesTheClock(unittest.TestCase):
    """Fast, and pins the cause rather than the symptom."""

    def timed(self):
        document = load(ROOT / "examples/sensor-node.json")
        self.assertTrue(document.device.timers, "the premise")
        return document

    def test_a_timer_puts_frames_in_the_expectation(self):
        document = self.timed()
        steps = build_script(document, document.device)
        self.assertTrue(steps)
        self.assertTrue(any(step.expected for step in steps),
                        "no step expects a frame, so nothing is compared")

    def test_the_clock_actually_moves(self):
        """`uptime_ms` was 0 on every predicted frame, which is what a model
        that never ticks predicts."""
        document = self.timed()
        stamps = [frame["uptime_ms"]
                  for step in build_script(document, document.device)
                  for frame in step.expected if "uptime_ms" in frame]
        self.assertTrue(stamps, "no predicted frame carries uptime")
        self.assertGreater(max(stamps), 0.0,
                           "the model predicts a device whose clock never runs")
        self.assertEqual(sorted(stamps), stamps, "and it only goes forwards")

    def test_a_model_with_timers_and_no_inbound_binding_still_has_a_script(self):
        """A sensor that only reports is the ordinary shape of one, and it
        used to produce no steps at all -- which `verify` scored as a
        failure, having compared nothing."""
        document = self.timed()
        binding = document.device
        object.__setattr__(binding, "inputs", ())
        steps = build_script(document, binding)
        self.assertTrue(steps, "a timer-only device has nothing to compare")
        self.assertTrue(all(step.expected for step in steps))


class TestTheSimulatorIsReproducible(unittest.TestCase):
    """The host simulator is an instrument, so its clock belongs to the
    harness. The firmware's belongs to the chip, and must keep doing so."""

    def sources(self, name: str) -> dict:
        from model_based.esp32 import firmware_sources
        document = load(ROOT / name)
        return firmware_sources(document, document.device)

    def test_the_simulator_offers_a_clock_the_harness_owns(self):
        sim = self.sources("examples/sensor-node.json")["src/bin/sim.rs"]
        self.assertIn("--clock=stream", sim)
        self.assertIn("byte[0] == 0", sim,
                      "the frame delimiter is what advances it")

    def test_it_keeps_the_wall_clock_as_its_default(self):
        """The live view needs a node that reports without being asked, which
        is the whole point of a timer. Determinism is what `verify` needs, and
        it is the caller's to ask for."""
        sim = self.sources("examples/sensor-node.json")["src/bin/sim.rs"]
        self.assertIn("Instant::now()", sim)

    def test_verify_asks_for_the_deterministic_one(self):
        """The link between the two halves of this fix. Without it the
        harness predicts ticks the device never took."""
        import inspect
        from model_based import verify as module
        self.assertIn('"--clock=stream"', inspect.getsource(module.verify))

    def test_the_firmware_still_does(self):
        """The point of the simulator is that it is NOT the device. If this
        ever stops being true the tool is verifying itself."""
        firmware = self.sources(
            "examples/sensor-node.json")["src/bin/firmware.rs"]
        self.assertIn("Instant::now()", firmware)

    def test_a_model_without_timers_is_untouched(self):
        sim = self.sources("examples/thermostat.json")["src/bin/sim.rs"]
        self.assertNotIn("on_", sim.split("fn main")[1])


class TestTheReportSaysWhatItDidNotTest(unittest.TestCase):
    """Replacing the clock buys an exact comparison and costs the one thing a
    timer is for. `verify` and `equivalence` already refuse to overclaim; a
    change to what the instrument does has to change what the report says."""

    def test_a_timed_model_says_the_period_is_untested(self):
        document = load(ROOT / "examples/sensor-node.json")
        report = run_verify(document, document.device)
        boot = next(s for s in report.stages if s.name == "boot")
        self.assertIn("clock by the input stream", boot.detail)
        self.assertIn("PERIOD is not tested", boot.evidence["note"])

    def test_an_untimed_model_does_not(self):
        """It would be a caveat about something the document does not have."""
        document = load(ROOT / "examples/thermostat.json")
        self.assertFalse(document.device.timers, "the premise")
        report = run_verify(document, document.device)
        boot = next(s for s in report.stages if s.name == "boot")
        self.assertNotIn("clock by the input stream", boot.detail)
        self.assertNotIn("PERIOD", boot.evidence["note"])


if __name__ == "__main__":
    unittest.main()


class TestARunThatComparedNothingIsNotAPass(unittest.TestCase):
    """A real board runs its own clock, so the frames it volunteers between
    the harness's are not ours to predict. That is neither a pass nor a
    failure, and reporting either would be a lie about a different thing."""

    def report(self, name: str, port: str | None):
        document = load(ROOT / name)
        return run_verify(document, document.device, build=False, port=port)

    def test_a_timed_model_on_a_port_refuses_the_comparison(self):
        from model_based.verify import uncomparable
        binding = load(ROOT / "examples/sensor-node.json").device
        self.assertTrue(binding.timers, "the premise")
        why = uncomparable(binding, "/dev/ttyUSB0")
        self.assertIsNotNone(why)
        self.assertIn("its own clock", why)

    def test_the_same_model_without_a_port_is_compared(self):
        from model_based.verify import uncomparable
        binding = load(ROOT / "examples/sensor-node.json").device
        self.assertIsNone(uncomparable(binding, None))

    def test_an_untimed_model_on_a_port_is_compared(self):
        """The refusal is about timers, not about boards."""
        from model_based.verify import uncomparable
        binding = load(ROOT / "examples/thermostat.json").device
        self.assertFalse(binding.timers, "the premise")
        self.assertIsNone(uncomparable(binding, "/dev/ttyUSB0"))

    def test_the_dict_says_whether_anything_was_compared(self):
        document = load(ROOT / "examples/sensor-node.json")
        report = run_verify(document, document.device)
        self.assertTrue(report.as_dict()["compared"])
        self.assertEqual([], report.uncompared)
