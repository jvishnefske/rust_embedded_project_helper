"""Requirements, and the checks that verify them.

Everything else in this project answers "does the code match the model".
Nothing answered "is the model right", and the two are different questions: a
control law can be generated faithfully, flashed bit-exactly and confirmed
frame-by-frame against a device, and still overshoot by forty percent.

The cases here are mostly about the ways a verification tool lies. A check
that runs against no samples, a check that watches a signal that is not there,
a check that passes because the run never went anywhere near it -- each looks
exactly like success in any summary that counts passes.
"""

import json
import unittest
from pathlib import Path

from model_based.checks import (
    Check,
    Requirement,
    check_from_dict,
    check_to_dict,
    run_checks,
    validate_checks,
)
from model_based.project import document_from_dict
from model_based.simulate import Trace, run

EXAMPLE = Path(__file__).resolve().parents[1] / "src/model_based/example-system.json"


def trace(**series) -> Trace:
    length = len(next(iter(series.values())))
    return Trace(t=[i * 0.1 for i in range(length)], series=series, dt=0.1)


class TestAPassIsEarned(unittest.TestCase):
    def test_a_condition_true_at_every_sample_passes(self):
        result = run_checks(trace(y=[1.0, 2.0, 3.0]), [Check("c", "y", "x > 0.0")])[0]
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.samples, 3)

    def test_one_bad_sample_fails_and_says_which(self):
        """A verdict without a witness is not actionable."""
        result = run_checks(trace(y=[1.0, 2.0, -1.0]), [Check("c", "y", "x > 0.0")])[0]
        self.assertFalse(result.ok)
        self.assertEqual(result.failed_at, 0.2)
        self.assertEqual(result.failed_value, -1.0)
        self.assertIn("x > 0.0", result.message)

    def test_the_window_is_respected_at_both_ends(self):
        run = trace(y=[-5.0, 1.0, 2.0, 3.0, -5.0])
        inside = run_checks(run, [Check("c", "y", "x > 0.0", start=0.1, end=0.3)])[0]
        self.assertTrue(inside.ok, inside.message)
        self.assertEqual(inside.samples, 3)
        self.assertFalse(run_checks(run, [Check("c", "y", "x > 0.0")])[0].ok)


class TestTheWaysAVerdictCanLie(unittest.TestCase):
    """Each of these once looked like -- or would look like -- a pass."""

    def test_a_window_with_no_samples_fails(self):
        """Vacuous truth is the most dangerous result a checker can return.

        `for every sample in an empty set` is true, and in a summary that
        counts passes it is indistinguishable from a requirement that was
        actually verified.
        """
        result = run_checks(trace(y=[1.0, 2.0]), [Check("c", "y", "x > 0.0",
                                                        start=99.0)])[0]
        self.assertFalse(result.ok)
        self.assertEqual(result.samples, 0)
        self.assertIn("verified nothing", result.message)

    def test_a_window_that_ends_before_it_starts_is_refused_up_front(self):
        findings = validate_checks([], [Check("c", "y", "x > 0.0", start=2.0, end=1.0)])
        self.assertIn("empty-window", [f.code for f in findings])

    def test_watching_a_signal_that_is_not_there_fails_rather_than_passes(self):
        """A typo in a signal name must not read as a verified requirement."""
        result = run_checks(trace(y=[1.0]), [Check("c", "nope", "x > 0.0")])[0]
        self.assertFalse(result.ok)
        self.assertIn("no signal named", result.message)
        self.assertIn("y", result.message, "it should say what there is instead")

    def test_a_condition_that_does_not_parse_fails_rather_than_passes(self):
        result = run_checks(trace(y=[1.0]), [Check("c", "y", "x >")])[0]
        self.assertFalse(result.ok)
        self.assertIn("does not parse", result.message)

    def test_a_pass_reports_what_the_run_actually_exercised(self):
        """The subtlest lie of all, and one this tool shipped for an hour.

        A limit of one, verified by a run whose signal never passed a tenth of
        it, is theatre. Nothing about that check is wrong -- it is the
        stimulus that fails to exercise it -- so the verdict alone cannot show
        it and the observed range is reported beside it.
        """
        result = run_checks(trace(y=[0.01, 0.02, 0.03]),
                            [Check("c", "y", "fabs(x) <= 1.0")])[0]
        self.assertTrue(result.ok)
        self.assertEqual((result.low, result.high), (0.01, 0.03))
        self.assertIn("0.01", result.message)
        self.assertIn("0.03", result.message)

    def test_one_broken_check_does_not_hide_the_others(self):
        results = run_checks(trace(y=[1.0]), [
            Check("broken", "y", "x >"), Check("fine", "y", "x > 0.0")])
        self.assertEqual([r.ok for r in results], [False, True])


class TestStructure(unittest.TestCase):
    def test_a_check_verifying_an_unknown_requirement_is_an_error(self):
        findings = validate_checks([Requirement("R1", "..")],
                                   [Check("c", "y", "x > 0.0", verifies="R2")])
        self.assertEqual([f.code for f in findings if f.severity == "ERROR"],
                         ["check-verifies-nothing"])

    def test_a_requirement_nothing_verifies_is_a_warning(self):
        """Not an error: an unverified requirement is the normal state of a
        system under design. But silence about it is how it stays that way."""
        findings = validate_checks([Requirement("R1", "..")], [])
        self.assertEqual([(f.severity, f.code) for f in findings],
                         [("WARNING", "requirement-unverified")])

    def test_a_check_watching_a_signal_the_graph_lacks_is_caught_before_running(self):
        document = document_from_dict(json.loads(EXAMPLE.read_text()))
        findings = validate_checks([], [Check("c", "nonesuch", "x > 0.0")],
                                   document.blocks)
        self.assertIn("unknown-signal", [f.code for f in findings])

    def test_a_check_round_trips_through_json(self):
        original = Check("c", "y", "x > 0.0", verifies="R1", start=0.5, end=2.0)
        self.assertEqual(check_from_dict(check_to_dict(original)), original)

    def test_the_optional_parts_stay_out_of_the_json_when_unset(self):
        """So a document does not fill with defaults nobody typed."""
        self.assertEqual(set(check_to_dict(Check("c", "y", "x > 0.0"))),
                         {"id", "signal", "expect"})


class TestTheWorkedExample(unittest.TestCase):
    """The example has to verify its own requirements, and mean it."""

    def setUp(self):
        self.document = document_from_dict(json.loads(EXAMPLE.read_text()))
        self.trace = run(self.document.blocks, dict(self.document.blocks.stimulus),
                         steps=200, dt=0.01)

    def test_every_requirement_is_verified_and_every_check_passes(self):
        results = run_checks(self.trace, self.document.checks)
        self.assertTrue(all(r.ok for r in results),
                        [r.message for r in results if not r.ok])
        self.assertEqual({c.verifies for c in self.document.checks},
                         {r.id for r in self.document.requirements})

    def test_the_stimulus_actually_drives_the_signal_to_its_limit(self):
        """Otherwise the limit check below would pass on any model at all."""
        self.assertGreaterEqual(max(self.trace.series["sat"]), 1.0)

    def test_widening_the_saturation_limits_fails_the_check(self):
        """The gate has to catch a regression somebody would plausibly cause.

        Raising a saturation bound while tuning is an ordinary edit, and it
        silently breaks a safety requirement about actuator range. This is the
        whole reason the check exists, so it is asserted rather than assumed.
        """
        raw = json.loads(EXAMPLE.read_text())
        for block in raw["blocks"]["blocks"]:
            if block["id"] == "sat":
                block["params"] = {"lo": -100.0, "hi": 100.0}
        loosened = document_from_dict(raw)
        widened = run(loosened.blocks, dict(loosened.blocks.stimulus),
                      steps=200, dt=0.01)
        results = {r.id: r for r in run_checks(widened, loosened.checks)}
        self.assertFalse(results["within-actuator-range"].ok)
        self.assertGreater(results["within-actuator-range"].failed_value, 1.0)


class TestWindowBoundariesAreFloats(unittest.TestCase):
    """A boundary typed as `0.3` is not the float the run produced there.

    Sample times come out of `index * dt`, so the step a person calls "0.3
    seconds" is 0.30000000000000004 and a naive `t <= 0.3` drops it. The
    sample silently outside the window is the same vacuity bug in miniature:
    the check still passes, having tested one fewer thing than it claimed.
    """

    def test_the_sample_on_the_boundary_is_inside_the_window(self):
        run = trace(y=[9.0, 1.0, 1.0, 1.0, 9.0])
        self.assertNotEqual(run.t[3], 0.3, "the premise: 0.3 is not 0.3 here")
        result = run_checks(run, [Check("c", "y", "x < 5.0", start=0.1, end=0.3)])[0]
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.samples, 3)

    def test_the_sample_past_the_boundary_is_still_outside(self):
        """The grace is half a step, so it cannot swallow the next sample."""
        run = trace(y=[9.0, 1.0, 1.0, 1.0, 9.0])
        result = run_checks(run, [Check("c", "y", "x < 5.0", start=0.1, end=0.3)])[0]
        self.assertEqual(result.samples, 3, "0.4 should not be in [0.1, 0.3]")
