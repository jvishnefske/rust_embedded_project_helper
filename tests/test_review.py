"""Reviewing a CHANGE to a model, rather than a model.

This is the half of model-based development that a `.slx` cannot do at all: a
binary model means `git diff` says "binary files differ", so the model becomes
the one artefact in the repository nobody reviews. Storing it as JSON gets a
legible diff, and a legible diff is still only half the answer -- `lo: -1.0 ->
-100.0` is one line either way, and that it breaks a safety requirement is the
entire content of the review.

Every test here is about that gap: the difference between what the text says
changed and what the model says it did.
"""

import copy
import json
import subprocess
import sys
import unittest
from pathlib import Path

from model_based.project import document_from_dict
from model_based.review import render, review

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src" / "model_based" / "example-system.json"


def raw():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def edited(mutate):
    after = copy.deepcopy(raw())
    mutate(after)
    return after


def compare(after_raw, before_raw=None):
    return review(document_from_dict(before_raw or raw()),
                  document_from_dict(after_raw))


def block(document, block_id):
    return next(b for b in document["blocks"]["blocks"] if b["id"] == block_id)


class TestWhatAChangeDid(unittest.TestCase):
    def test_widening_a_saturation_limit_names_the_requirement_it_breaks(self):
        """Two changed numbers; one broken safety requirement.

        This is the regression this whole module exists for. The textual diff
        is two lines about `hi` and `lo` and says nothing about actuators; the
        review has to name REQ-COMMAND-LIMIT, the scenarios, and the sample.
        """
        def widen(document):
            block(document, "sat")["params"].update({"hi": 100.0, "lo": -100.0})

        result = compare(edited(widen))
        self.assertFalse(result.ok)
        broken = result.regressions
        self.assertTrue(broken)
        self.assertEqual({v.verifies for v in broken}, {"REQ-COMMAND-LIMIT"})
        # Every scenario, not just the one somebody happened to look at.
        self.assertEqual({v.scenario for v in broken},
                         {"step-up", "step-down", "hard-over",
                          "open-the-hatch", "jammed"},
                         "a safety envelope applies to every run there is")
        for verdict in broken:
            self.assertIs(verdict.before, True)
            self.assertIs(verdict.after, False)
            self.assertIn("is false", verdict.message,
                          "the sample that broke it is the useful part")
        text = render(result)
        self.assertIn("REGRESSIONS", text)
        self.assertIn("REQ-COMMAND-LIMIT", text)
        self.assertIn("params.hi", text)

    def test_a_prose_change_moves_nothing(self):
        """Rewording a requirement is a real change and no behaviour at all.

        A review that cried wolf over a comma would be turned off within a
        week, which is the failure mode of most such tools.
        """
        def reword(document):
            document["requirements"][0]["text"] = "Stays in range."

        result = compare(edited(reword))
        self.assertTrue(result.ok)
        self.assertEqual([], result.verdicts)
        self.assertEqual([], result.signals)
        self.assertEqual(1, len(result.changes), result.changes)
        self.assertIn("text", result.changes[0].path)

    def test_reordering_the_file_is_not_a_change(self):
        """Identity, not position.

        A tool that reported a reordering as a rewrite would make every review
        of a machine-edited document useless, and the editor rewrites the
        whole document on every save.
        """
        def shuffle(document):
            document["blocks"]["blocks"].reverse()
            document["blocks"]["connections"].reverse()
            document["checks"].reverse()

        result = compare(edited(shuffle))
        self.assertEqual([], result.changes, [str(c) for c in result.changes])
        self.assertTrue(result.ok)

    def test_deleting_a_check_is_a_regression_though_nothing_turns_red(self):
        """The one a green build cannot catch.

        Removing the check that verifies a requirement makes every remaining
        judgement pass. The build is greener than it was and the model is less
        verified, which is exactly the change a reviewer must be told about.
        """
        def delete(document):
            document["checks"] = [c for c in document["checks"]
                                  if c["id"] != "responds-to-a-step"]

        result = compare(edited(delete))
        self.assertFalse(result.ok, "losing coverage is not an improvement")
        lost = result.regressions
        self.assertTrue(lost)
        for verdict in lost:
            self.assertEqual("responds-to-a-step", verdict.check)
            self.assertIs(verdict.before, True)
            self.assertIsNone(verdict.after)
        self.assertIn("absent", render(result))

    def test_a_tuning_change_passes_and_reports_only_what_leaves_the_model(self):
        """Not every behaviour change is a regression, and most are not news.

        Retuning a gain is the most ordinary edit there is. It must not fail
        the gate -- that judgement is the reviewer's. And a change propagates:
        every signal downstream of the gain moves, which on a real diagram is
        fifty lines saying "arithmetic works". What the model OUTPUTS is its
        contract with the rest of the firmware and the only part that escapes,
        so that is what gets named.
        """
        def retune(document):
            block(document, "kp")["params"]["k"] = 2.4

        result = compare(edited(retune))
        self.assertTrue(result.ok)
        self.assertEqual([], result.verdicts)

        moved = {s.signal for s in result.signals}
        self.assertIn("command", moved)
        self.assertIn("sat", moved, "the internal wires did move")
        # ...and only the output is named, because only it leaves.
        self.assertEqual(["command"], sorted({s.signal for s in result.reportable}))
        self.assertEqual([], result.unwatched,
                         "every output that moved is judged, so there is no hole")
        text = render(result)
        self.assertIn("BEHAVIOUR THAT LEAVES THE MODEL", text)
        self.assertIn("internal signal(s) downstream", text)
        self.assertNotIn("sat:", text)

    def test_an_output_nothing_judges_is_the_thing_worth_saying(self):
        """The hole a reviewer has to decide about.

        Exposing an internal signal as an output is an ordinary thing to do --
        somebody wants it in telemetry. Nothing checks it, so when a gain
        moves it, the change escapes the model unjudged. No requirement broke,
        so the gate passes; the review has to say it anyway, because that is
        the coverage question and a green build cannot ask it.
        """
        def expose(document):
            document["blocks"]["outputs"].append("presat")
            document["blocks"]["connections"].append(
                {"source": {"block": "sum", "port": "y"},
                 "target": {"port": "presat"}})

        # The hole is in the model already; the change is only the gain. An
        # output added BY this change has no previous value and so cannot have
        # moved, which is why it has to be there in both.
        before = edited(expose)
        after = copy.deepcopy(before)
        block(after, "kp")["params"]["k"] = 2.4
        result = compare(after, before)
        self.assertTrue(result.ok, "nothing broke; this is a coverage warning")
        holes = {s.signal for s in result.unwatched}
        self.assertEqual({"presat"}, holes)
        self.assertIn("(no check watches this)", render(result))

    def test_narrowing_a_check_to_one_scenario_is_lost_coverage(self):
        """It looks like a tidy-up and it is a reduction in what is verified.

        Scoping the only check on a signal to one scenario leaves the other
        scenarios unjudged, and every remaining judgement still passes. That
        is the same shape as deleting the check, and it fails the gate for the
        same reason.
        """
        def narrow(document):
            for check in document["checks"]:
                if check["id"] == "within-actuator-range":
                    check["scenarios"] = ["step-up"]

        result = compare(edited(narrow))
        self.assertFalse(result.ok)
        self.assertEqual({"step-down", "hard-over", "open-the-hatch", "jammed"},
                         {v.scenario for v in result.regressions},
                         "every scenario the check no longer runs in")
        for verdict in result.regressions:
            self.assertIs(verdict.before, True)
            self.assertIsNone(verdict.after)

    def test_a_rename_reads_as_a_removal_and_an_addition(self):
        """Because that is what it is to everything downstream."""
        def rename(document):
            document["requirements"][0]["id"] = "REQ-RANGE"

        result = compare(edited(rename))
        verbs = {(c.verb, c.path) for c in result.changes}
        self.assertIn(("removed", "requirement[REQ-COMMAND-LIMIT]"), verbs)
        self.assertIn(("added", "requirement[REQ-RANGE]"), verbs)

    def test_only_errors_this_change_introduced_are_reported(self):
        """A review that blamed a change for a pre-existing error would be
        unreadable until somebody fixed an unrelated thing."""
        shadow = {"name": "Gain", "inputs": ["u"], "outputs": ["y"], "step": "u"}

        introduced = compare(edited(lambda d: d.update(blockKinds=[shadow])))
        self.assertEqual(["shadows-stock-block"],
                         [f.code for f in introduced.introduced])
        self.assertFalse(introduced.ok)

        before = edited(lambda d: d.update(blockKinds=[shadow]))
        after = copy.deepcopy(before)
        block(after, "kp")["params"]["k"] = 2.4
        carried = compare(after, before)
        self.assertEqual([], carried.introduced,
                         "the error was already there before this change")


class TestASignalReadInsideACondition(unittest.TestCase):
    """"Nothing watches this" has to mean nothing reads it.

    The review decides which signals moved unnoticed from the set a check
    watches. That used to be `check.signal` alone, which was complete while a
    condition could only be about one signal -- and stopped being complete the
    moment a condition could name others. A signal read only inside a
    condition would have been reported as unwatched, which is a false warning
    in the one section of the report that exists to be believed.
    """

    def test_it_counts_as_watched(self):
        from model_based.checks import Check, watches

        relational = Check(id="c", signal="command",
                           expect="x * (in_setpoint - in_measured) >= 0.0")
        self.assertEqual({"command", "in:setpoint", "in:measured",
                          "in_setpoint", "in_measured"}, watches(relational))

    def test_a_single_signal_check_watches_only_it(self):
        from model_based.checks import Check, watches

        self.assertEqual({"command"},
                         watches(Check(id="c", signal="command",
                                       expect="fabs(x) <= 1.0")))

    def expose_and_relate(self, document):
        """A model output that ONLY a condition reads.

        `unwatched` is exported-and-unwatched, so the false warning can only
        appear on an output -- an internal signal is never reported either
        way. This is the shape that distinguishes the two behaviours.
        """
        document["blocks"]["outputs"].append("presat")
        document["blocks"]["connections"].append(
            {"source": {"block": "sum", "port": "y"},
             "target": {"port": "presat"}})
        document["checks"].append({
            "id": "presat-bounded", "verifies": "REQ-COMMAND-LIMIT",
            "signal": "command", "expect": "fabs(presat) < 100.0"})

    def test_an_output_only_a_condition_reads_is_not_a_hole(self):
        before = edited(self.expose_and_relate)
        after = copy.deepcopy(before)
        block(after, "kp")["params"]["k"] = 2.4
        result = compare(after, before)

        moved = {s.signal for s in result.signals}
        self.assertIn("presat", moved, "the premise: the change moves it")
        self.assertEqual(
            [], [s for s in result.unwatched if s.signal == "presat"],
            "an output a condition reads was reported as unnoticed")


class TestThingsWithNoName(unittest.TestCase):
    """A transition has no id, and is still the same transition after an edit."""

    THERMOSTAT = ROOT / "examples" / "thermostat.json"

    def thermostat(self):
        return json.loads(self.THERMOSTAT.read_text(encoding="utf-8"))

    def test_editing_a_guard_reads_as_an_edit_not_a_replacement(self):
        before = self.thermostat()
        after = copy.deepcopy(before)
        for transition in after["machines"][0]["transitions"]:
            if transition.get("guard") == "filtered > deadband":
                transition["guard"] = "filtered > deadband * 3.0"

        result = review(document_from_dict(before), document_from_dict(after))
        self.assertEqual(1, len(result.changes), [str(c) for c in result.changes])
        change = result.changes[0]
        self.assertEqual("changed", change.verb)
        self.assertIn("heating/sample/idle", change.path)
        self.assertTrue(change.path.endswith(".guard"), change.path)

        # And it is a real regression, which is the point of naming it well.
        self.assertEqual(["REQ-HYSTERESIS"],
                         [v.verifies for v in result.regressions])

    def test_an_ambiguous_key_falls_back_rather_than_guessing(self):
        """Two transitions may share state, event and target and differ only
        by guard -- that is how a guard-ordered machine is written. The key is
        then not a key, and pretending otherwise would pair the wrong two."""
        before = self.thermostat()
        transitions = before["machines"][0]["transitions"]
        first = next(t for t in transitions if t.get("guard"))
        twin = dict(first, guard="filtered > 99.0")
        before["machines"][0]["transitions"] = [*transitions, twin]
        after = copy.deepcopy(before)
        after["machines"][0]["transitions"][-1]["guard"] = "filtered > 98.0"

        result = review(document_from_dict(before), document_from_dict(after))
        verbs = sorted(c.verb for c in result.changes)
        self.assertEqual(["added", "removed"], verbs,
                         [str(c) for c in result.changes])


class TestTheCommand(unittest.TestCase):
    def run_review(self, before, after):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name, document in (("before", before), ("after", after)):
                path = Path(tmp) / f"{name}.json"
                path.write_text(json.dumps(document), encoding="utf-8")
                paths.append(str(path))
            return subprocess.run(
                [sys.executable, "-m", "model_based.system_cli", "review", *paths],
                capture_output=True, text=True, timeout=300,
                cwd=ROOT, env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"})

    def test_a_broken_requirement_fails_the_gate(self):
        def widen(document):
            block(document, "sat")["params"]["hi"] = 100.0

        proc = self.run_review(raw(), edited(widen))
        self.assertEqual(1, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn("REQ-COMMAND-LIMIT", proc.stdout)

    def test_an_ordinary_change_passes_the_gate(self):
        def retune(document):
            block(document, "kp")["params"]["k"] = 2.4

        proc = self.run_review(raw(), edited(retune))
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn("WHAT CHANGED", proc.stdout)
        self.assertIn("BEHAVIOUR THAT LEAVES THE MODEL", proc.stdout)

    def test_no_change_says_so(self):
        proc = self.run_review(raw(), raw())
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("Nothing changed.", proc.stdout)


if __name__ == "__main__":
    unittest.main()
