"""A control law computing from a number nobody wrote.

`device.compute.inputs` maps a graph input to the name of a field it reads.
When a MESSAGE raises the compute, the sources were checked against that
message. When a TIMER raises it -- which is the ordinary shape of a sensor
node, and what `examples/sensor-node.json` does -- they were checked against
nothing at all, because the code took the triggering message's fields and a
timer has none.

The consequence of a one-character typo there:

  * `mbsys validate` reported `0 error(s), 0 warning(s)`;
  * `mbsys check` passed 3/3, because a scenario drives the block graph
    directly and never exercises the device binding at all;
  * `mbsys verify` failed at code generation with the whole of its
    explanation being `generator raised StopIteration`.

At runtime both halves read `retained.get(source, 0.0)`, so the oracle and
the firmware would have agreed on the same wrong number and the frame
comparison would have passed too, exactly as `clamped_in` describes for a
value that will not fit its field.

The namespace was known: the generator searched the union of the fields of
every message the device subscribes to, and raised when it found nothing. The
validator did not know it. And the reasoning was already written down one
finding away, for a port with no source -- "a law with an unbound input
computes from a zero nobody wrote" -- and applied only to missing ports, not
to misspelled sources.
"""

import json
import unittest
from pathlib import Path

from model_based.project import document_from_dict, validate_document

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"


def mutated(**compute_inputs) -> dict:
    raw = json.loads(NODE.read_text(encoding="utf-8"))
    raw["device"]["compute"]["inputs"] = compute_inputs
    return raw


def codes(raw: dict) -> list[str]:
    return [f.code for f in validate_document(document_from_dict(raw))]


class TestTheTimerDrivenComputeIsChecked(unittest.TestCase):
    def test_the_premise_that_a_timer_raises_it(self):
        """If the shipped example ever becomes message-driven this file is
        testing the branch that always worked."""
        document = document_from_dict(json.loads(NODE.read_text()))
        binding = document.device
        self.assertTrue(any(t.event == binding.compute.on
                            for t in binding.timers))
        self.assertFalse(any(i.event == binding.compute.on
                             for i in binding.inputs),
                         "no message raises it, which is the whole point")

    def test_the_good_document_is_silent(self):
        self.assertEqual([], codes(json.loads(NODE.read_text())))

    def test_a_source_naming_nothing_is_an_error(self):
        findings = validate_document(document_from_dict(
            mutated(raw="zzz_nothing_named_this")))
        bad = [f for f in findings if f.code == "unknown-field"]
        self.assertEqual(1, len(bad), [f.code for f in findings])
        self.assertEqual("ERROR", bad[0].severity)

    def test_it_says_what_would_happen(self):
        """Not just that the name is unknown: that the law would run on a
        zero. The two are different sentences to somebody deciding how much
        to care."""
        bad = [f for f in validate_document(document_from_dict(
            mutated(raw="nope"))) if f.code == "unknown-field"][0]
        self.assertIn("read as zero", bad.message)
        self.assertIn("nobody wrote", bad.message)

    def test_it_names_the_ones_that_would_work(self):
        bad = [f for f in validate_document(document_from_dict(
            mutated(raw="nope"))) if f.code == "unknown-field"][0]
        self.assertIn("raw", bad.message)

    def test_a_message_driven_compute_still_checks_its_own_message(self):
        """The branch that already worked must keep working."""
        raw = json.loads(NODE.read_text())
        raw["device"]["compute"]["on"] = "arrived"
        raw["device"]["compute"]["inputs"] = {"raw": "not_a_field"}
        found = [f for f in validate_document(document_from_dict(raw))
                 if f.code == "unknown-field"]
        self.assertEqual(1, len(found))
        self.assertIn("triggering message", found[0].message)

    def test_a_device_subscribing_to_nothing_says_so(self):
        """There is then no retained value for any source to name, and the
        message that lists candidates would list none."""
        raw = mutated(raw="anything")
        raw["device"]["inputs"] = []
        found = [f for f in validate_document(document_from_dict(raw))
                 if f.code == "unknown-field"]
        self.assertEqual(1, len(found))
        self.assertIn("subscribes to nothing", found[0].message)


class TestTheGeneratorStopsRaisingStopIteration(unittest.TestCase):
    """A backstop, for somebody who generates without validating. `generator
    raised StopIteration` is not an answer to anything."""

    def test_it_raises_something_that_says_what_is_wrong(self):
        from model_based.device import DeviceError
        from model_based.esp32 import generate_app_rs

        document = document_from_dict(mutated(raw="zzz"))
        with self.assertRaises(DeviceError) as caught:
            generate_app_rs(document, document.device)
        self.assertIn("zzz", str(caught.exception))
        self.assertIn("subscribes to", str(caught.exception))

    def test_it_is_not_a_stopiteration(self):
        from model_based.esp32 import generate_app_rs

        document = document_from_dict(mutated(raw="zzz"))
        try:
            generate_app_rs(document, document.device)
        except StopIteration:  # pragma: no cover - the bug
            self.fail("a bare StopIteration reaches the verification report")
        except Exception:
            pass

    def test_the_good_document_still_generates(self):
        from model_based.esp32 import generate_app_rs

        document = document_from_dict(json.loads(NODE.read_text()))
        self.assertIn("pub fn on_sample", generate_app_rs(document, document.device))


class TestTheOtherGatesWereNoHelp(unittest.TestCase):
    """Recorded because it is the reason this had to be caught at `validate`
    and could not be left to the ones downstream."""

    def test_a_scenario_never_exercises_the_compute_binding(self):
        """`check` drives the block graph from the scenario's stimulus, so a
        broken device binding is invisible to it. This is correct -- a
        scenario is about the model, not the wiring -- and it is why the
        binding needs its own gate."""
        from model_based.simulate import run_scenario

        document = document_from_dict(mutated(raw="zzz_nothing_named_this"))
        trace = run_scenario(document.blocks, document.scenarios[0],
                             kinds=document.catalogue())
        self.assertIn("filtered", trace.series)
        self.assertNotEqual(0.0, max(trace.series["filtered"]),
                            "the graph still ran, from the stimulus")

    def test_both_halves_would_read_the_same_zero(self):
        """So the frame comparison cannot catch it either: the oracle and the
        firmware are wrong identically, which is the shape `clamped_in`
        exists for."""
        from model_based.device import DeviceRun

        document = document_from_dict(mutated(raw="zzz_nothing_named_this"))
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks, document.catalogue())
        run.deliver("sensor.reading", {"raw": 40.0})
        frames = run.tick("sample")
        self.assertEqual(0.0, frames[0]["filtered"],
                         "a reading of 40 arrived and the law saw zero")


if __name__ == "__main__":
    unittest.main()


def tuned(**edits) -> dict:
    raw = json.loads(NODE.read_text(encoding="utf-8"))
    raw["device"]["tuning"].update(edits)
    return raw


class TestTuningIsCheckedAtAll(unittest.TestCase):
    """The worst of the family, and it was checked nowhere.

    A misspelled channel emits no handler; a misspelled field key matches
    nothing; a target without a dot is dropped by `Tuning.targets()`. The
    device then accepts the channel, publishes it in `channels`, documents it
    -- and ignores every frame written to it. An operator turns a knob on a
    running fleet and nothing moves.

    Invisible at every gate, including the deepest: `DeviceRun.apply_tuning`
    uses the same channel guard, the same `targets()` and the same skip, so
    the oracle is wrong identically and `verify` reports agreement even
    against real hardware.
    """

    def test_the_premise_that_the_example_tunes_something(self):
        document = document_from_dict(json.loads(NODE.read_text()))
        self.assertIsNotNone(document.device.tuning)
        self.assertTrue(document.device.tuning.targets())

    def test_a_channel_that_is_not_declared(self):
        found = [f for f in validate_document(document_from_dict(
            tuned(channel="sensor.tunee"))) if f.code == "unknown-channel"]
        self.assertEqual(1, len(found))
        self.assertIn("nothing would ever be tuned", found[0].message)
        self.assertIn("sensor.tune", found[0].message, "and what would work")

    def test_a_field_the_message_does_not_carry(self):
        found = [f for f in validate_document(document_from_dict(
            tuned(fields={"alfa": "lp.a"}))) if f.code == "unknown-field"]
        self.assertEqual(1, len(found))
        self.assertIn("leave this parameter alone", found[0].message)

    def test_a_target_with_no_dot_in_it(self):
        found = [f for f in validate_document(document_from_dict(
            tuned(fields={"alpha": "lp_a"})))
            if f.code == "bad-tuning-target"]
        self.assertEqual(1, len(found))
        self.assertIn("silently dropped", found[0].message)

    def test_a_block_that_is_not_in_the_graph(self):
        found = [f for f in validate_document(document_from_dict(
            tuned(fields={"alpha": "nosuch.a"}))) if f.code == "unknown-block"]
        self.assertEqual(1, len(found))

    def test_a_parameter_the_block_does_not_have(self):
        found = [f for f in validate_document(document_from_dict(
            tuned(fields={"alpha": "lp.nosuch"})))
            if f.code == "unknown-parameter"]
        self.assertEqual(1, len(found))
        self.assertIn("it has", found[0].message)

    def test_the_oracle_really_does_ignore_it(self):
        """The premise for all of the above: this is not a hypothetical."""
        from model_based.device import DeviceRun

        document = document_from_dict(tuned(fields={"alfa": "lp.a"}))
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks, document.catalogue())
        before = run.graph.blocks["lp"].params["a"]
        run.deliver("sensor.tune", {"alpha": 0.9, "gain": 1.0})
        self.assertEqual(before, run.graph.blocks["lp"].params["a"],
                         "the write was silently discarded")


class TestANodeIdentityThatNamesNothing(unittest.TestCase):
    """It became ordinal 0 -- the identity of whichever node is first. A fleet
    flashed from documents differing only in `node` would all report as the
    same one, and the field that exists so a reading can say where it came
    from would lie."""

    def test_it_is_an_error(self):
        raw = json.loads(NODE.read_text())
        raw["device"]["node"] = "sensor_aa"
        found = [f for f in validate_document(document_from_dict(raw))
                 if f.code == "unknown-node"]
        self.assertEqual(1, len(found))
        self.assertIn("whichever node is first", found[0].message)
        self.assertIn("sensor_a", found[0].message)

    def test_the_real_one_is_silent(self):
        self.assertNotIn("unknown-node", codes(json.loads(NODE.read_text())))


class TestARateThatIsNotARate(unittest.TestCase):
    """`device.timers[].hz <= 0` was refused; its siblings were not."""

    def test_a_baud_of_zero(self):
        raw = json.loads(NODE.read_text())
        raw["device"]["baud"] = 0
        self.assertIn("bad-rate", codes(raw))

    def test_a_negative_channel_rate(self):
        raw = json.loads(NODE.read_text())
        raw["channels"]["channels"][0]["rate_hz"] = -50
        found = [f for f in validate_document(document_from_dict(raw))
                 if f.code == "bad-rate"]
        self.assertEqual(1, len(found))
        self.assertIn("bus-load", found[0].message)

    def test_the_timer_rule_that_already_existed_still_works(self):
        raw = json.loads(NODE.read_text())
        raw["device"]["timers"][0]["hz"] = 0
        self.assertIn("bad-rate", codes(raw))


class TestDuplicateRequirementIds(unittest.TestCase):
    """Two branches each add REQ-042. Duplicate check, scenario, block,
    channel and machine ids were all refused; requirement ids were not, and
    everything downstream keys requirements by id."""

    def test_it_is_an_error(self):
        raw = json.loads(NODE.read_text())
        raw["requirements"].append({"id": raw["requirements"][0]["id"],
                                    "text": "a different sentence"})
        found = [f for f in validate_document(document_from_dict(raw))
                 if f.code == "duplicate-requirement"]
        self.assertEqual(1, len(found))

    def test_distinct_ids_are_silent(self):
        self.assertNotIn("duplicate-requirement",
                         codes(json.loads(NODE.read_text())))


class TestEveryShippedDocumentSurvives(unittest.TestCase):
    """Six new rules, and the examples are the only proof they are not
    over-eager."""

    def test_they_all_still_validate_silently(self):
        for path in sorted((ROOT / "examples").glob("*.json")) + list(
                (ROOT / "src" / "model_based").glob("example-*.json")):
            with self.subTest(path.name):
                self.assertEqual([], codes(json.loads(path.read_text())))
