"""A supervisor that no scenario could ever exercise.

`mbsys mutate` reported that on the worked example, every mutation of the
`hatch` machine -- every guard forced true, forced false, negated or relaxed
-- was "not exercised": no run distinguished the mutant from the model. All
four guards could be inverted and nothing in the tool would notice.

That was not laziness in the example. A scenario could name exactly ONE event
and it was raised every step, so a machine that needs a command and THEN a
run of ticks could never leave its initial state. `hatch` starts `closed`,
needs `cmd_open` to reach `opening`, and then needs `tick` after `tick` to
travel. With one event per scenario there is no way to write that, so the
half of this tool that competes with Stateflow was structurally untestable
from `check`.

`raises` is the fix: `event` is the clock -- what happens every period -- and
`raises` is the operator pressing a button, at a time.
"""

import json
import unittest
from pathlib import Path

from model_based.project import _verified_machine, document_from_dict
from model_based.simulate import run_scenario, scenario_from_dict, scenario_to_dict

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src" / "model_based" / "example-system.json"


def document():
    return document_from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


def trace(scenario_id: str):
    doc = document()
    scenario = next(s for s in doc.scenarios if s.id == scenario_id)
    return run_scenario(doc.blocks, scenario, machine=_verified_machine(doc),
                        period=doc.control_period(), kinds=doc.catalogue())


class TestTheSupervisorIsNowReachable(unittest.TestCase):
    def test_the_premise_that_one_event_is_not_enough(self):
        """`hatch` needs a command and then ticks. Ticking alone from the
        initial state does nothing at all."""
        doc = document()
        machine = doc.machines[0]
        self.assertEqual("closed", machine.initial_state())
        from_closed = {t.event for t in machine.transitions
                       if t.state == "closed"}
        self.assertEqual({"cmd_open"}, from_closed,
                         "a tick-only scenario cannot leave `closed`")

    def test_a_command_then_ticks_opens_it(self):
        got = trace("open-the-hatch")
        self.assertEqual(1.0, max(got.series["state:opening"]))
        self.assertEqual(1.0, max(got.series["state:open"]),
                         "the hatch never finished opening")
        self.assertEqual(0.0, max(got.series["state:fault"]))

    def test_the_command_arrives_when_it_says(self):
        got = trace("open-the-hatch")
        opening = got.series["state:opening"]
        self.assertAlmostEqual(0.05, got.t[opening.index(1.0)], places=6)

    def test_a_jam_is_detected(self):
        """The control law pinned against its limit for three periods. This
        is the supervisor's whole reason to exist and no run had ever reached
        it."""
        got = trace("jammed")
        self.assertEqual(1.0, max(got.series["state:fault"]))
        self.assertEqual(0.0, max(got.series["state:open"]))
        self.assertEqual(3.0, max(got.series["hard"]))

    def test_the_two_scenarios_differ_only_in_the_stimulus(self):
        """So the fault is caused by the hatch being stuck, not by the
        scenario being written differently."""
        doc = document()
        a = next(s for s in doc.scenarios if s.id == "open-the-hatch")
        b = next(s for s in doc.scenarios if s.id == "jammed")
        self.assertEqual(a.event, b.event)
        self.assertEqual(a.raises, b.raises)
        self.assertNotEqual(a.stimulus, b.stimulus)


class TestTheScheduleItself(unittest.TestCase):
    def test_it_round_trips(self):
        scenario = scenario_from_dict({
            "id": "s", "event": "tick",
            "raises": [{"at": 0.05, "event": "cmd_open"}]})
        self.assertEqual(((0.05, "cmd_open"),), scenario.raises)
        self.assertEqual([{"at": 0.05, "event": "cmd_open"}],
                         scenario_to_dict(scenario)["raises"])

    def test_a_scenario_without_one_is_unchanged(self):
        scenario = scenario_from_dict({"id": "s", "event": "tick"})
        self.assertEqual((), scenario.raises)
        self.assertNotIn("raises", scenario_to_dict(scenario))

    def test_an_unknown_event_is_refused(self):
        from model_based.expr import ExprError

        doc = document()
        scenario = scenario_from_dict({
            "id": "s", "event": "tick",
            "raises": [{"at": 0.05, "event": "nonesuch"}]})
        with self.assertRaises(ExprError) as caught:
            run_scenario(doc.blocks, scenario, machine=_verified_machine(doc),
                         period=doc.control_period(), kinds=doc.catalogue())
        self.assertIn("nonesuch", str(caught.exception))

    def test_a_schedule_alone_runs_the_machine(self):
        """Without a periodic event at all: some supervisors only react."""
        doc = document()
        scenario = scenario_from_dict({
            "id": "s", "steps": 20, "dt": 0.01,
            "raises": [{"at": 0.05, "event": "cmd_open"}]})
        got = run_scenario(doc.blocks, scenario, machine=_verified_machine(doc),
                           period=doc.control_period(), kinds=doc.catalogue())
        self.assertIn("state:opening", got.series)
        self.assertEqual(1.0, max(got.series["state:opening"]))

    def test_the_command_lands_in_its_own_period_and_not_before(self):
        """A schedule that drifted by a period would still open the hatch,
        so the timing has to be asserted rather than inferred from the end
        state."""
        doc = document()
        scenario = scenario_from_dict({
            "id": "s", "event": "tick", "steps": 20, "dt": 0.01,
            "raises": [{"at": 0.05, "event": "cmd_open"}]})
        got = run_scenario(doc.blocks, scenario, machine=_verified_machine(doc),
                           period=doc.control_period(), kinds=doc.catalogue())
        opening = got.series["state:opening"]
        self.assertEqual(1.0, opening[5], "not in the period it was asked for")
        self.assertEqual(0.0, opening[4], "and not in the one before")


class TestTheGuardsAreNowConstrained(unittest.TestCase):
    """The point of the exercise: mutation said the machine was invisible."""

    def test_the_machine_mutants_are_no_longer_all_unexercised(self):
        from model_based.mutate import mutations, run

        raw = json.loads(EXAMPLE.read_text())
        report = run(raw, jobs=1)
        machine = {m.where for m in mutations(raw) if "hatch" in m.where}
        self.assertTrue(machine, "the premise: the machine has mutants")
        unexercised = {o.mutant.where for o in report.unexercised}
        self.assertNotEqual(machine, machine & unexercised,
                            "every mutation of the supervisor is still "
                            "invisible, so the scenarios do not reach it")

    def test_a_guard_forced_true_is_caught(self):
        from model_based.mutate import _apply, judge, mutations

        raw = json.loads(EXAMPLE.read_text())
        forced = [m for m in mutations(raw)
                  if m.where.startswith("hatch[") and m.how == "always true"]
        self.assertTrue(forced)
        caught = 0
        for mutant in forced:
            verdicts, _, _ = judge(_apply(raw, mutant))
            if False in verdicts.values():
                caught += 1
        self.assertTrue(caught, "no check notices a guard stuck on")


if __name__ == "__main__":
    unittest.main()
