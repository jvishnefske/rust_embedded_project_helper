"""A document that loads but will not run has to say so.

Iteration 42 made a document that cannot LOAD explain itself. This is the
next silence along: a document that loads clean, validates clean, and does
not do what it plainly says it does.

An evaluator grew `mbsys new`'s output into a supervisor in 146 seconds --
the schema was discoverable, because a wrong key lists the right ones and a
wrong signal lists every signal. Then they shipped a model whose machine
never stepped, believed a device timer drove it, and found out only because
they ablated their own document. `validate` had said `0 error(s), 0
warning(s)` on a two-state machine no scenario would ever tick.

Every other dead structure here is reported -- terminal states, unreachable
states, unread inputs, guardless rows, unbounded checks. The one that makes
the machine not exist at runtime was not.
"""

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from model_based.project import document_from_dict, validate_document
from model_based.schema import wrong_shapes
from model_based.simulate import run_scenario
from model_based.checks import run_checks
from model_based.system_cli import STARTER, TOUR


def supervised(**machine_edits) -> dict:
    """`mbsys new`, grown into the thing a Stateflow user came here for."""
    document = json.loads(json.dumps(dict(STARTER)))
    document["machines"] = [{
        "name": "monitor", "initial": "quiet",
        "states": [{"name": "quiet"}, {"name": "alarm"}],
        "events": ["sample"],
        "inputs": ["filtered"],
        "transitions": [
            {"state": "quiet", "event": "sample", "target": "alarm",
             "guard": "filtered > 0.8"},
            {"state": "alarm", "event": "sample", "target": "alarm",
             "internal": True},
            {"state": "quiet", "event": "sample", "target": "quiet",
             "internal": True},
        ],
    }]
    document["machines"][0].update(machine_edits)
    document["scenarios"][0]["event"] = "sample"
    return document


def codes(document: dict) -> list[str]:
    return [f.code for f in validate_document(document_from_dict(document))]


class TestAMachineNothingFires(unittest.TestCase):
    def test_a_driven_machine_is_silent(self):
        self.assertEqual([], codes(supervised()))

    def test_an_undriven_one_is_warned_about(self):
        document = supervised()
        document["scenarios"][0].pop("event")
        found = [f for f in validate_document(document_from_dict(document))
                 if f.code == "machine-never-driven"]
        self.assertEqual(1, len(found), codes(document))
        self.assertEqual("WARNING", found[0].severity)
        self.assertIn("sample", found[0].message,
                      "it must name the event that would work")

    def test_the_wrong_event_name_counts_as_undriven(self):
        """The likely spelling of this mistake, and the one that looks most
        like it should work."""
        document = supervised()
        document["scenarios"][0]["event"] = "tick"
        self.assertIn("machine-never-driven", codes(document))

    def test_the_premise_it_was_silent_about(self):
        """What the document actually does when nothing fires it: the machine
        is inert and the check fails as though the signal were misspelled."""
        document = supervised()
        document["scenarios"][0].pop("event")
        doc = document_from_dict(document)
        trace = run_scenario(doc.blocks, doc.scenarios[0], machine=None)
        self.assertNotIn("state:alarm", trace.series)

    def test_the_check_failure_points_at_the_cause(self):
        """"no signal named 'state:alarm'" reads as a typo in the check --
        which is the one place the fault is not."""
        document = supervised()
        document["checks"].append(
            {"id": "alarm-raised", "signal": "state:alarm", "expect": "x == 1.0",
             "mode": "eventually", "end": 1.0})
        document["scenarios"][0].pop("event")
        doc = document_from_dict(document)
        trace = run_scenario(doc.blocks, doc.scenarios[0])
        result = [r for r in run_checks(trace, doc.checks)
                  if r.id == "alarm-raised"][0]
        self.assertFalse(result.ok)
        self.assertIn("never stepped", result.message)

    def test_a_machine_with_nothing_at_all_to_fire_it(self):
        """No scenario, no device: incomplete, and the sentence is true."""
        document = supervised()
        document.pop("scenarios")
        document.pop("checks")
        self.assertIn("machine-never-driven", codes(document))

    def test_a_machine_driven_only_by_the_device_is_left_alone(self):
        """The false positive this rule had in its first draft, and the exact
        mistake the `inputs-never-handed-over` repair in this same iteration
        is about: a sentence true of one half of the tool, said as though it
        were true everywhere.

        The worked example's machine is fired by arriving messages on a device
        input and exercised by `verify` against the firmware; its scenarios
        test only the block graph. "No scenario fires it" is true of that
        document and is not a defect in it.
        """
        document = json.loads(
            (ROOT / "src/model_based/example-system.json").read_text())
        # Built rather than borrowed: the worked example now DOES drive its
        # supervisor from a scenario, and a test of "the device is the only
        # driver" must construct that rather than depend on an example
        # staying incomplete.
        for scenario in document["scenarios"]:
            scenario.pop("event", None)
            scenario.pop("raises", None)
        document["checks"] = [c for c in document["checks"]
                              if not c["signal"].startswith("state:")]
        document["requirements"] = [
            r for r in document["requirements"]
            if r["id"] in {c.get("verifies") for c in document["checks"]}]
        self.assertEqual([], [f.code for f in validate_document(
            document_from_dict(document))])
        # The premise, so this test cannot quietly stop testing anything.
        machine = document["machines"][0]
        handled = {t["event"] for t in machine["transitions"] if t.get("event")}
        self.assertTrue(handled)
        self.assertEqual(set(), handled & {s.get("event")
                                           for s in document["scenarios"]})
        self.assertTrue(handled & {i["event"]
                                   for i in document["device"]["inputs"]})

    def test_a_check_on_an_undriven_state_is_certain_to_fail(self):
        """So it gets its own finding, which says what the reader will
        otherwise see: a failure that looks like a misspelling."""
        document = supervised()
        document["checks"].append(
            {"id": "alarm-raised", "signal": "state:alarm", "expect": "x == 1.0",
             "mode": "eventually", "end": 1.0})
        document["scenarios"][0].pop("event")
        found = [f for f in validate_document(document_from_dict(document))
                 if f.code == "checked-machine-never-driven"]
        self.assertEqual(1, len(found), codes(document))
        self.assertIn("state:alarm", found[0].message)
        self.assertIn("looks like a typo", found[0].message)


class TestTheDeviceWarningIsTrue(unittest.TestCase):
    """It said graph outputs "stay at zero" for a machine with no device
    binding. They do not -- the simulator hands them over, which is how the
    supervised starter above passes its checks with no device at all. Believing
    it cost an evaluator six commands spent writing `device`, `compute`,
    `timers` and `channels`, none of which `check` reads."""

    def test_no_device_means_no_warning(self):
        self.assertNotIn("inputs-never-handed-over", codes(supervised()))

    def test_the_values_really_do_arrive(self):
        """The fact the old warning denied."""
        document = supervised()
        doc = document_from_dict(document)
        trace = run_scenario(doc.blocks, doc.scenarios[0],
                             machine=doc.machines[0])
        self.assertEqual(1.0, max(trace.series["state:alarm"]),
                         "the guard reads `filtered`, so it was handed over")

    def test_a_device_without_compute_is_still_warned_about(self):
        """The case the warning was written for, and it stays."""
        document = json.loads(
            (ROOT / "examples/thermostat.json").read_text())
        document["device"].pop("compute")
        found = [f for f in validate_document(document_from_dict(document))
                 if f.code == "inputs-never-handed-over"]
        self.assertEqual(1, len(found))
        self.assertIn("FIRMWARE", found[0].message,
                      "and it says which half of the tool it is about")


class TestAWrongTypeIsNotAPythonError(unittest.TestCase):
    """Every wrong KEY produced a sentence naming the right ones. Every wrong
    TYPE produced the loader's own exception -- and the first one an evaluator
    hit, `AttributeError: 'str' object has no attribute 'get'`, actively
    misled them: `.get` reads as "so it wants a mapping", so they wrote
    `machines` keyed by name, which is also wrong."""

    def test_a_list_written_as_a_string(self):
        self.assertEqual([("machines", "a list", "a string")],
                         wrong_shapes({"machines": "BOGUS"}))

    def test_a_list_written_as_an_object(self):
        self.assertEqual([("machines", "a list", "an object")],
                         wrong_shapes({"machines": {"sup": {}}}))

    def test_an_object_written_as_a_list(self):
        self.assertEqual([("blocks", "an object", "a list")],
                         wrong_shapes({"blocks": []}))

    def test_it_reaches_the_findings(self):
        findings = validate_document(document_from_dict({"machines": "BOGUS"}))
        bad = [f for f in findings if f.code == "wrong-shape"]
        self.assertEqual(1, len(bad), [f.code for f in findings])
        self.assertEqual("ERROR", bad[0].severity)
        self.assertIn("machines is a list", bad[0].message)

    def test_the_misleading_exception_does_not_survive_beside_it(self):
        findings = validate_document(document_from_dict({"machines": "BOGUS"}))
        text = " ".join(f.message for f in findings)
        self.assertNotIn("AttributeError", text)
        self.assertNotIn("has no attribute", text)

    def test_a_document_with_no_other_explanation_still_carries_it(self):
        """Dropping the exception is only safe where something else named the
        cause; a raise nothing predicted must still be reported."""
        doc = document_from_dict({"machines": "BOGUS"})
        self.assertIsNotNone(doc.unreadable)

    def test_the_shapes_are_derived_not_tabulated(self):
        """The premise. A second hand-written table would drift from the
        loaders exactly as the key vocabulary did; this reads the shape off
        the vocabulary the register already keeps honest."""
        from model_based import schema
        self.assertNotIn("SHAPE", dir(schema))
        self.assertIn("machines[]", schema.SCHEMA,
                      "which is what makes `machines` a list")

    def test_every_shipped_document_is_shaped_right(self):
        for path in sorted((ROOT / "examples").glob("*.json")):
            with self.subTest(path.name):
                self.assertEqual([], wrong_shapes(json.loads(path.read_text())))


class TestTheTourSaysHowAMachineRuns(unittest.TestCase):
    """`new` printed eleven lines about UnitDelay closing the loop and did not
    mention that machines exist. A Stateflow user runs it to find out where
    the chart goes."""

    def test_it_names_the_event(self):
        self.assertIn("event", TOUR)
        self.assertIn("machines", TOUR)

    def test_it_says_how_a_check_watches_a_state(self):
        self.assertIn("state:alarm", TOUR)

    def test_it_says_the_errors_are_the_reference(self):
        """The property that made the schema discoverable in 146 seconds, and
        which nothing told anybody about."""
        self.assertIn("the errors are the reference", TOUR)


if __name__ == "__main__":
    unittest.main()
