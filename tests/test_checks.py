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
    Anchor,
    Check,
    Requirement,
    check_from_dict,
    check_to_dict,
    run_checks,
    validate_checks,
    verify,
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
        from model_based.simulate import run_scenario

        self.document = document_from_dict(json.loads(EXAMPLE.read_text()))
        self.up = next(s for s in self.document.scenarios if s.id == "step-up")
        self.trace = run_scenario(self.document.blocks, self.up)

    def test_every_requirement_is_verified_and_every_check_passes(self):
        from model_based.checks import verify

        from model_based.project import _verified_machine

        result = verify(self.document.blocks, self.document.scenarios,
                        self.document.checks,
                        machine=_verified_machine(self.document),
                        period=self.document.control_period(),
                        kinds=self.document.catalogue())
        self.assertTrue(result.ok, [r.message for _, r in result.failures])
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
        from model_based.simulate import run_scenario

        raw = json.loads(EXAMPLE.read_text())
        for block in raw["blocks"]["blocks"]:
            if block["id"] == "sat":
                block["params"] = {"lo": -100.0, "hi": 100.0}
        loosened = document_from_dict(raw)
        widened = run_scenario(loosened.blocks, self.up)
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


class TestScenarios(unittest.TestCase):
    """A requirement is almost never a claim about one run.

    "The commanded value never leaves the actuator's range" is a claim about
    every input the thing will ever see. Verifying it against a single step
    response is the same mistake as a limit check on a run that never
    approaches the limit -- not wrong, just much smaller than it looks.
    """

    def document(self, **edits):
        raw = json.loads(EXAMPLE.read_text())
        for block in raw["blocks"]["blocks"]:
            if block["id"] == "sat":
                block["params"].update(edits)
        return document_from_dict(raw)

    def verified(self, document, scenarios=None):
        from model_based.checks import verify
        from model_based.project import _verified_machine

        return verify(document.blocks,
                      scenarios if scenarios is not None else document.scenarios,
                      document.checks, machine=_verified_machine(document),
                      period=document.control_period(),
                      kinds=document.catalogue())

    def test_the_example_is_judged_under_every_scenario(self):
        document = self.document()
        result = self.verified(document)
        self.assertTrue(result.ok, [r.message for _, r in result.failures])
        self.assertEqual(set(result.by_scenario),
                         {"step-up", "step-down", "hard-over",
                          "open-the-hatch", "jammed"})
        self.assertEqual(result.total, 22)

    def test_a_check_scoped_to_scenarios_runs_only_in_those(self):
        """`x > 0` is a true requirement of a positive step and a false one of
        a negative step. Scoping is what lets both be written down."""
        result = self.verified(self.document())
        self.assertEqual(
            sorted(r.id for r in result.by_scenario["step-down"]),
            ["answers-at-once", "integral-term-acts",
             "never-opposes-the-error", "within-actuator-range"],
            "`responds-to-a-step` is scoped away from step-down, and so are "
            "the three that are about the supervisor")

    def test_only_the_lower_bound_breaking_is_invisible_to_one_scenario(self):
        """The case that justifies the whole idea.

        Raising only the lower saturation bound is an asymmetric typo nobody
        notices. Against the single positive step this project shipped one
        iteration ago it is completely invisible -- every check still passes.
        """
        document = self.document(lo=-100.0)
        upward = [s for s in document.scenarios if s.id == "step-up"]

        self.assertTrue(self.verified(document, upward).ok,
                        "the premise: one scenario cannot see this")

        result = self.verified(document)
        self.assertFalse(result.ok)
        self.assertIn(("step-down", "within-actuator-range"),
                      [(scenario, r.id) for scenario, r in result.failures])
        self.assertEqual(
            {"step-down"},
            {scenario for scenario, r in result.failures
             if r.id == "within-actuator-range"},
            "only the downward step reaches the bound that was widened")
        self.assertLess(result.failures[0][1].failed_value, -1.0)

    def test_a_check_naming_no_existing_scenario_never_runs_and_says_so(self):
        """A check nothing runs looks exactly like a check that passed."""
        from model_based.checks import verify
        from model_based.simulate import Scenario

        document = self.document()
        stray = Check("stray", "sat", "x > 0.0", scenarios=("nope",))
        result = verify(document.blocks, document.scenarios, [stray])
        self.assertIn("check-never-runs", [f.code for f in result.findings])
        self.assertFalse(result.ok)
        _ = Scenario

    def test_a_scenario_no_check_applies_to_is_a_warning(self):
        from model_based.checks import verify
        from model_based.simulate import Scenario

        document = self.document()
        idle = Scenario(id="idle", stimulus={"setpoint": "0.0", "measured": "0.0"})
        scoped = [c for c in document.checks if c.scenarios]
        result = verify(document.blocks, [idle], scoped)
        self.assertIn("scenario-unchecked", [f.code for f in result.findings])

    def test_an_unknown_scenario_is_caught_before_anything_runs(self):
        document = self.document()
        findings = validate_checks(
            document.requirements,
            [Check("c", "sat", "x > 0.0", scenarios=("ghost",))],
            document.blocks, document.scenarios)
        self.assertIn("unknown-scenario", [f.code for f in findings])

    def test_a_document_written_before_scenarios_still_runs(self):
        """The stimulus used to live on the graph. Those documents keep working."""
        raw = json.loads(EXAMPLE.read_text())
        raw.pop("scenarios")
        raw["blocks"]["stimulus"] = {"setpoint": "t < 0.05 ? 0.0 : 0.35",
                                     "measured": "0.0"}
        raw["checks"] = [c for c in raw["checks"] if not c.get("scenarios")]
        document = document_from_dict(raw)
        self.assertEqual([s.id for s in document.scenarios], ["default"])
        self.assertTrue(self.verified(document).ok)

    def test_a_verification_with_nothing_in_it_is_not_ok(self):
        from model_based.checks import verify

        self.assertFalse(verify(self.document().blocks, [], []).ok,
                         "no scenarios and no checks is not a pass")


class TestOneBadScenarioDoesNotHideTheRest(unittest.TestCase):
    def test_a_scenario_that_cannot_run_is_reported_beside_the_others(self):
        """A run that stops at the first broken scenario hides every verdict
        after it, and the point of the report is reading it all at once."""
        from model_based.checks import verify
        from model_based.simulate import Scenario

        document = document_from_dict(json.loads(EXAMPLE.read_text()))
        broken = Scenario(id="broken", stimulus={"setpoint": "t +"})
        good = next(s for s in document.scenarios if s.id == "step-up")
        result = verify(document.blocks, [broken, good],
                        [c for c in document.checks if not c.scenarios])

        self.assertIn("scenario-failed", [f.code for f in result.findings])
        self.assertEqual(result.by_scenario["broken"], [])
        self.assertTrue(all(r.ok for r in result.by_scenario["step-up"]),
                        "the good scenario still produced its verdicts")


class TestACheckWatchesTheInterfaceNotTheWiring(unittest.TestCase):
    """Found by building a second model and hitting it.

    A trace used to name a block's output by the block's id and not offer the
    model's declared outputs at all. So a machine input said `command` -- the
    output -- while a check watching the same signal had to say `sat`, the
    block that happened to feed it. Two names for one thing, and the one the
    author declared was the one that did not work.

    The cost is not the confusion. It is that a requirement written against a
    block id keeps passing after the output is rewired to come from somewhere
    else, still watching the old block, still reporting that the requirement
    holds.
    """

    def document(self):
        return document_from_dict(json.loads(EXAMPLE.read_text()))

    def test_a_declared_output_is_addressable(self):
        from model_based.simulate import run_scenario

        document = self.document()
        trace = run_scenario(document.blocks, document.scenarios[0])
        self.assertIn("command", trace.series)
        self.assertIn("sat", trace.series, "the blocks stay reachable too")
        self.assertEqual(trace.series["command"], trace.series["sat"],
                         "today they are the same signal")

    def test_rewiring_the_output_moves_the_check_with_it(self):
        """The case the old naming could not see.

        Point `command` at the unsaturated sum instead of the limiter -- a
        plausible mistake, and exactly the one the actuator-range requirement
        exists to catch. A check watching `sat` would still be watching the
        limiter and would still pass.
        """
        from model_based.checks import verify
        from model_based.simulate import run_scenario

        raw = json.loads(EXAMPLE.read_text())
        for connection in raw["blocks"]["connections"]:
            if connection["target"]["block"] is None:
                connection["source"]["block"] = "sum"
        rewired = document_from_dict(raw)

        trace = run_scenario(rewired.blocks, rewired.scenarios[0])
        self.assertNotEqual(trace.series["command"], trace.series["sat"],
                            "the premise: the output no longer comes from sat")
        self.assertTrue(all(abs(v) <= 1.0 for v in trace.series["sat"]),
                        "the limiter itself is still within range...")
        self.assertGreater(max(trace.series["command"]), 1.0,
                           "...while the model's output is not")

        result = verify(rewired.blocks, rewired.scenarios, rewired.checks)
        self.assertFalse(result.ok, "the requirement is broken and was not caught")
        self.assertIn("within-actuator-range",
                      [r.id for _, r in result.failures])

    def test_a_block_sharing_a_name_with_an_output_is_refused(self):
        """Otherwise every mention of it means two things."""
        from model_based.project import validate_document

        raw = json.loads(EXAMPLE.read_text())
        raw["blocks"]["outputs"] = ["sat"]
        for connection in raw["blocks"]["connections"]:
            if connection["target"]["block"] is None:
                connection["target"]["port"] = "sat"
        findings = validate_document(document_from_dict(raw))
        self.assertIn("output-shadows-block", [f.code for f in findings])


class TestARequirementCanBeAboutAState(unittest.TestCase):
    """The hole the second model found and could not work around.

    "The heater never chatters" is a statement about a state machine, and a
    scenario used to run only the block graph -- so a requirement about what
    mode the system is in had nothing to attach to, and the thermostat's
    requirements had to be written about its conditioned error instead. Honest,
    and not the requirement anyone would have wanted.
    """

    THERMOSTAT = Path(__file__).resolve().parents[1] / "examples" / "thermostat.json"

    def document(self, **machine_edits):
        raw = json.loads(self.THERMOSTAT.read_text())
        raw["machines"][0].update(machine_edits)
        return document_from_dict(raw)

    def verified(self, document):
        from model_based.checks import verify

        return verify(document.blocks, document.scenarios, document.checks,
                      machine=document.machines[0])

    def test_a_scenario_that_names_an_event_runs_the_machine(self):
        from model_based.simulate import run_scenario

        document = self.document()
        warming = next(s for s in document.scenarios if s.id == "warming")
        trace = run_scenario(document.blocks, warming, machine=document.machines[0])
        self.assertIn("state:heating", trace.series)
        self.assertIn("state:idle", trace.series)
        self.assertIn("deadband", trace.series, "machine variables too")

    def test_a_scenario_with_no_event_still_runs_only_the_graph(self):
        """Models that say nothing about a machine keep behaving as they did."""
        import dataclasses

        from model_based.simulate import run_scenario

        document = self.document()
        quiet = dataclasses.replace(document.scenarios[0], event=None)
        trace = run_scenario(document.blocks, quiet, machine=document.machines[0])
        self.assertFalse([k for k in trace.series if k.startswith("state:")])

    def test_the_supervisor_actually_switches(self):
        """A machine that never left its initial state would satisfy any check
        written about that state, which is the vacuity trap one level up."""
        from model_based.simulate import run_scenario

        document = self.document()
        for scenario in document.scenarios:
            if scenario.id == "noisy":
                continue
            trace = run_scenario(document.blocks, scenario,
                                 machine=document.machines[0])
            heating = trace.series["state:heating"]
            with self.subTest(scenario.id):
                self.assertNotEqual(heating[0], heating[-1],
                                    "the thermostat never switched")

    def test_the_example_meets_its_hysteresis_requirement(self):
        result = self.verified(self.document())
        self.assertTrue(result.ok, [r.message for _, r in result.failures])
        self.assertEqual(
            result.total,
            sum(1 for s in self.document().scenarios
                for c in self.document().checks
                if not c.scenarios or s.id in c.scenarios),
            "every check that applies to a scenario was judged under it")

    def test_removing_the_deadband_makes_it_chatter_and_fails(self):
        """The classic bug the requirement exists to catch.

        With no deadband the guards meet at zero, so noise smaller than
        anything still flips the supervisor on every sample.
        """
        broken = self.document(variables=[{"name": "deadband", "initial": 0.0}])
        result = self.verified(broken)
        self.assertFalse(result.ok)
        self.assertIn(("noisy", "noise-never-switches-it"),
                      [(s, r.id) for s, r in result.failures])

    def test_a_check_on_a_state_that_does_not_exist_is_caught(self):
        document = self.document()
        findings = validate_checks(
            document.requirements, [Check("c", "state:nonesuch", "x == 0.0")],
            document.blocks, document.scenarios, document.machines[0])
        self.assertIn("unknown-signal", [f.code for f in findings])

    def test_a_variable_sharing_a_name_with_a_signal_is_refused(self):
        from model_based.project import validate_document

        document = self.document(variables=[{"name": "filtered", "initial": 0.0}])
        self.assertIn("variable-shadows-signal",
                      [f.code for f in validate_document(document)])


class TestAWindowAnchoredToAnEvent(unittest.TestCase):
    """A window pinned to the clock detaches from what it is about.

    `start: 0.85` was chosen because the thermostat switched at 0.80. Change
    the stimulus and that number means nothing -- and it goes wrong quietly:
    start the room one degree warmer and the heater never turns on at all,
    while "from 0.85 s, not heating" stays green over a run where the thing
    the requirement is about never happened.
    """

    def test_a_window_can_start_when_something_happens(self):
        run = trace(y=[0.0, 0.0, 5.0, 5.0, 5.0], z=[9.0, 9.0, 1.0, 1.0, 1.0])
        result = run_checks(run, [Check("c", "z", "x < 2.0",
                                        after=Anchor("y", "x > 1.0"))])[0]
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.samples, 3)
        self.assertIn("after y first satisfies", result.message)

    def test_offsets_are_measured_from_the_anchor(self):
        run = trace(y=[0.0, 5.0, 5.0, 5.0], z=[0.0, 9.0, 1.0, 1.0])
        # The anchor is at 0.1; the window starts one step later.
        result = run_checks(run, [Check("c", "z", "x < 2.0", start=0.1,
                                        after=Anchor("y", "x > 1.0"))])[0]
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.samples, 2)

    def test_an_anchor_that_never_happens_fails(self):
        """The whole reason this exists. An absolute window over a run where
        the anchoring event never occurred is simply green."""
        run = trace(y=[0.0, 0.0, 0.0], z=[1.0, 1.0, 1.0])
        result = run_checks(run, [Check("c", "z", "x < 2.0",
                                        after=Anchor("y", "x > 1.0"))])[0]
        self.assertFalse(result.ok)
        self.assertIn("never happens", result.message)
        self.assertIn("not a requirement that was met", result.message)

    def test_an_anchor_on_a_signal_that_is_not_there_fails(self):
        run = trace(z=[1.0])
        result = run_checks(run, [Check("c", "z", "x < 2.0",
                                        after=Anchor("nope", "x > 1.0"))])[0]
        self.assertFalse(result.ok)
        self.assertIn("not a signal", result.message)


class TestEventually(unittest.TestCase):
    """"Reaches ready within 200 ms" is not a claim about every sample."""

    def test_one_matching_sample_is_enough(self):
        run = trace(y=[0.0, 0.0, 1.0, 0.0])
        result = run_checks(run, [Check("c", "y", "x == 1.0", mode="eventually")])[0]
        self.assertTrue(result.ok, result.message)
        self.assertIn("1 of 4 samples", result.message)

    def test_none_matching_fails_and_says_what_it_saw(self):
        run = trace(y=[0.0, 0.0, 0.0])
        result = run_checks(run, [Check("c", "y", "x == 1.0", mode="eventually")])[0]
        self.assertFalse(result.ok)
        self.assertIn("never holds", result.message)
        self.assertIn("[0, 0]", result.message)

    def test_it_still_needs_samples_to_look_at(self):
        """`eventually` over an empty window is the vacuity trap again."""
        run = trace(y=[1.0, 1.0])
        result = run_checks(run, [Check("c", "y", "x == 1.0", mode="eventually",
                                        start=99.0)])[0]
        self.assertFalse(result.ok)
        self.assertIn("verified nothing", result.message)

    def test_a_mode_that_is_not_a_mode_is_caught(self):
        findings = validate_checks([], [Check("c", "y", "x > 0.0", mode="sometimes")])
        self.assertIn("bad-mode", [f.code for f in findings])


class TestTheStimulusCannotSilentlyWeakenTheThermostat(unittest.TestCase):
    """The case that motivated all of the above, end to end."""

    THERMOSTAT = Path(__file__).resolve().parents[1] / "examples" / "thermostat.json"

    def retimed(self, reading):
        import copy

        raw = copy.deepcopy(json.loads(self.THERMOSTAT.read_text()))
        for scenario in raw["scenarios"]:
            if scenario["id"] == "warming":
                scenario["stimulus"]["reading"] = reading
        return document_from_dict(raw)

    def verified(self, document):
        from model_based.checks import verify

        return verify(document.blocks, document.scenarios, document.checks,
                      machine=document.machines[0])

    def test_the_example_passes_as_shipped(self):
        result = self.verified(self.retimed("18.0 + 4.0 * t"))
        self.assertTrue(result.ok, [r.message for _, r in result.failures])

    def test_a_stimulus_that_never_reaches_the_situation_now_fails(self):
        """One degree warmer and the heater never turns on. Every check about
        it being off is then true, and true about nothing."""
        result = self.verified(self.retimed("19.0 + 4.0 * t"))
        self.assertFalse(result.ok)
        self.assertIn("heater-turns-on-when-cold",
                      [r.id for _, r in result.failures])

    def test_delaying_the_ramp_still_passes(self):
        """And the other half: a window anchored to an event survives being
        retimed, where an absolute one would have moved out from under it."""
        result = self.verified(
            self.retimed("18.0 + 4.0 * (t < 0.5 ? 0.0 : t - 0.5)"))
        self.assertTrue(result.ok, [r.message for _, r in result.failures])


class TestTheTraceRunsAtTheDeploymentsClock(unittest.TestCase):
    """The plot and the board have to agree about how long a step is.

    A graph says how often a block runs *relative to a base clock*; a device
    timer says how often that clock ticks. Only the second is a duration. With
    a graph that declares no rates the scope assumed 100 Hz while a 20 Hz timer
    ran the board -- so every settling time, every integrator rate and every
    anchored timing check on the plot was wrong by five times, silently,
    because both halves stayed internally consistent and only the axis moved.
    """

    THERMOSTAT = Path(__file__).resolve().parents[1] / "examples" / "thermostat.json"

    def timed(self, hz=20.0):
        raw = json.loads(self.THERMOSTAT.read_text())
        raw["device"]["timers"] = [{"event": "sample", "hz": hz}]
        raw["device"]["inputs"] = []
        return document_from_dict(raw)

    def test_the_document_reports_the_deployments_period(self):
        self.assertAlmostEqual(self.timed(hz=20.0).control_period(), 0.05)
        self.assertAlmostEqual(self.timed(hz=250.0).control_period(), 0.004)

    def test_a_document_with_no_timer_has_no_period_to_report(self):
        plain = document_from_dict(json.loads(self.THERMOSTAT.read_text()))
        self.assertIsNone(plain.control_period())

    def test_a_scenario_without_a_dt_takes_the_deployments(self):
        import dataclasses

        from model_based.simulate import run_scenario

        document = self.timed(hz=20.0)
        bare = dataclasses.replace(document.scenarios[0], dt=None)
        trace = run_scenario(document.blocks, bare, machine=document.machines[0],
                             period=document.control_period())
        self.assertAlmostEqual(trace.dt, 0.05)

    def test_a_scenario_that_states_its_own_dt_keeps_it(self):
        """Somebody wrote that down on purpose."""
        from model_based.simulate import run_scenario

        document = self.timed(hz=250.0)
        stated = document.scenarios[0]
        self.assertIsNotNone(stated.dt)
        trace = run_scenario(document.blocks, stated, machine=document.machines[0],
                             period=document.control_period())
        self.assertAlmostEqual(trace.dt, stated.dt)


class TestAContradictedClockIsRefused(unittest.TestCase):
    EXAMPLE = Path(__file__).resolve().parents[1] / "src/model_based/example-system.json"

    def document(self, block_hz, timer_hz):
        raw = json.loads(self.EXAMPLE.read_text())
        for block in raw["blocks"]["blocks"]:
            block["rate_hz"] = block_hz
        raw["device"]["timers"] = [{"event": "tick", "hz": timer_hz}]
        return document_from_dict(raw)

    def codes(self, document):
        from model_based.project import validate_document

        return [f.code for f in validate_document(document)]

    def test_a_graph_and_a_timer_that_disagree_is_an_error(self):
        self.assertIn("clock-disagrees", self.codes(self.document(100, 20.0)))

    def test_agreeing_is_silent(self):
        self.assertNotIn("clock-disagrees", self.codes(self.document(20, 20.0)))

    def test_the_message_says_neither_side_can_be_trusted(self):
        from model_based.project import validate_document

        finding = next(f for f in validate_document(self.document(100, 20.0))
                       if f.code == "clock-disagrees")
        self.assertIn("100", finding.message)
        self.assertIn("20", finding.message)
        self.assertIn("nothing downstream can tell which", finding.message)


class TestAConditionCanRelateTwoSignals(unittest.TestCase):
    """The requirement a controls engineer actually writes.

    A condition used to be typechecked against exactly `{"x", "t"}`, so it
    could only ever be about the one signal it watched. "The output tracks the
    setpoint", "the two channels never disagree by more than X", "the error
    stays inside the band" -- the ordinary shape of a real requirement -- were
    not expressible at all, and the tool's whole claim is that requirements
    are verified against the model.
    """

    def trace(self):
        document = document_from_dict(
            json.loads(EXAMPLE.read_text(encoding="utf-8")))
        scenario = document.scenarios[0]
        return run(document.blocks, dict(scenario.stimulus),
                   steps=scenario.steps, dt=scenario.dt,
                   kinds=document.catalogue())

    def judged(self, expect, signal="command"):
        return run_checks(self.trace(),
                          [Check(id="c", signal=signal, expect=expect)])[0]

    def test_a_condition_may_name_another_signal(self):
        result = self.judged("x * (in_setpoint - in_measured) >= 0.0")
        self.assertTrue(result.ok, result.message)

    def test_a_model_input_is_spelled_the_way_the_generated_step_spells_it(self):
        """`codegen` emits `in_setpoint: f32` as the parameter, so a check and
        the firmware use one word for one thing."""
        from model_based.codegen import generate_lib_rs

        document = document_from_dict(
            json.loads(EXAMPLE.read_text(encoding="utf-8")))
        self.assertIn("in_setpoint: f32",
                      generate_lib_rs(document.blocks, document.catalogue()))
        self.assertTrue(self.judged("in_setpoint >= 0.0").ok)

    def test_the_colon_spelling_is_not_the_expression_spelling(self):
        """`in:setpoint` is how the trace keys it and is not an identifier."""
        result = self.judged("in:setpoint >= 0.0")
        self.assertFalse(result.ok)
        self.assertIn("does not parse", result.message)

    def test_a_name_no_signal_answers_to_still_fails(self):
        result = self.judged("x < nonesuch")
        self.assertFalse(result.ok)
        self.assertIn("nonesuch", result.message)

    def test_the_verdict_reports_every_signal_the_condition_read(self):
        """One signal's range is not evidence for a condition about two.

        This is the case it exists for: the check passes, and the reason it
        passes is that `measured` never moved -- which the verdict says.
        """
        result = self.judged("x * (in_setpoint - in_measured) >= 0.0")
        self.assertIn("in_measured ranged [0, 0]", result.message)
        self.assertIn("in_setpoint ranged", result.message)
        self.assertEqual({"in_measured", "in_setpoint"}, set(result.ranges))

    def test_a_failure_names_the_other_signal_s_value(self):
        """A failure that omitted the number which made it false would send
        somebody hunting the wrong signal."""
        result = self.judged("fabs(x - in_setpoint) < 0.5")
        self.assertFalse(result.ok)
        self.assertIn("in_setpoint =", result.message)

    def test_a_single_signal_condition_is_unchanged(self):
        result = self.judged("fabs(x) <= 1.0")
        self.assertTrue(result.ok)
        self.assertEqual({}, result.ranges)
        self.assertIn("over which command ranged [0, 1]", result.message)


class TestASignalThatIsNotInThisRun(unittest.TestCase):
    """Signals come and go between scenarios, and a check runs in all of them.

    A machine's `state:*` series exist only when the scenario raises an event.
    So one check, applicable everywhere, can name a signal that two scenarios
    have and a third does not -- and the tempting behaviour, reading a missing
    signal as zero the way an undriven input is held at zero, would make a
    tracking condition pass whenever the output happened to be small.
    """

    def test_it_fails_in_the_scenario_that_lacks_the_signal(self):
        from model_based.simulate import Scenario

        document = document_from_dict(
            json.loads((Path(__file__).resolve().parents[1]
                        / "examples/thermostat.json").read_text(encoding="utf-8")))
        # The same document, with one scenario that raises nothing, so the
        # machine never runs and its states are not in the trace.
        quiet = Scenario(id="quiet", stimulus=dict(document.scenarios[0].stimulus),
                         steps=20, dt=document.scenarios[0].dt, event=None)
        check = Check(id="cross", signal="filtered", expect="state_heating < 0.5")
        result = verify(document.blocks, [document.scenarios[0], quiet], [check],
                        known={"warming", "quiet"}, machine=document.machines[0],
                        document=document)

        verdicts = {name: results[0] for name, results in result.by_scenario.items()
                    if results}
        self.assertFalse(verdicts["quiet"].ok,
                         "a signal this run never produced was read as something")
        self.assertIn("state_heating", verdicts["quiet"].message)
        # And the scenario that does have it is judged on its merits, not
        # excused along with the other.
        self.assertIn("state_heating", verdicts["warming"].message)


class TestNamesThatWouldMeanTwoThings(unittest.TestCase):
    """Widening the namespace makes two latent ambiguities real."""

    def document(self, mutate):
        raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        mutate(raw)
        return document_from_dict(raw)

    def rename_block(self, raw, old, new):
        for block in raw["blocks"]["blocks"]:
            if block["id"] == old:
                block["id"] = new
        for wire in raw["blocks"]["connections"]:
            for end in (wire["source"], wire["target"]):
                if end.get("block") == old:
                    end["block"] = new
        for check in raw["checks"]:
            if check["signal"] == old:
                check["signal"] = new

    def codes(self, mutate):
        from model_based.project import validate_document

        return {f.code for f in validate_document(self.document(mutate))}

    def test_a_block_named_like_a_constant_is_refused(self):
        """The silent one. `atom` resolves a constant before a variable, so a
        block called `e` would make every condition writing `e` mean 2.718 --
        with no diagnostic at all."""
        self.assertIn("signal-shadows-the-language",
                      self.codes(lambda raw: self.rename_block(raw, "err", "e")))

    def test_a_block_named_x_or_t_is_refused(self):
        for name in ("x", "t"):
            with self.subTest(name):
                self.assertIn(
                    "signal-shadows-the-language",
                    self.codes(lambda raw, n=name: self.rename_block(raw, "err", n)))

    def test_a_block_that_collides_with_an_alias_is_refused(self):
        """Input `setpoint` is spelled `in_setpoint`, and so is a block of
        that name. The alias map is a dict, so the two collapse into one entry
        before anything can see them -- which is why this is detected by
        counting keys per alias, not by reading the map."""
        codes = self.codes(
            lambda raw: self.rename_block(raw, "err", "in_setpoint"))
        self.assertIn("alias-shadows-signal", codes)

    def test_the_shipped_example_is_clean(self):
        from model_based.project import validate_document

        self.assertEqual([], validate_document(self.document(lambda raw: None)))
