"""A passing check that could not have failed is worse than no check.

`checks.py` is careful about vacuity in three places already: an empty window
fails, an anchor that never fires fails, and a check nothing ran is an error.
It had a hole in the middle of that discipline. An `eventually` check with no
`end` passes if its condition ever holds before the run stops -- so it cannot
fail for being late, while the report prints the requirement's own words
("within 100 ms") next to a green verdict.

That is the failure mode which discredits model-based engineering inside a
team: not a wrong answer, a green one that proved less than it appeared to.
Three of this project's own examples had it, including the flagship, whose
requirement says "within 100 ms" and whose check had no deadline at all.
"""

import json
import unittest
from pathlib import Path

from model_based.checks import run_checks
from model_based.project import document_from_dict, validate_document
from model_based.simulate import run_scenario
from model_based.system_cli import STARTER

ROOT = Path(__file__).resolve().parents[1]


def starter(**edits) -> dict:
    """The `mbsys new` model, with the one check edited."""
    document = json.loads(json.dumps(dict(STARTER)))
    document["checks"][0].update(edits)
    return document


def judgements(document: dict) -> list:
    doc = document_from_dict(document)
    out = []
    for scenario in doc.scenarios:
        trace = run_scenario(doc.blocks, scenario)
        out += run_checks(trace, doc.checks)
    return out


def slow(document: dict, gain: float) -> dict:
    """Four times too slow for a requirement that says 0.2 s."""
    for block in document["blocks"]["blocks"]:
        if block["id"] == "k":
            block["params"]["k"] = gain
    return document


class TestAnUnboundedEventuallyIsReported(unittest.TestCase):
    def test_the_hole_is_real_without_the_end(self):
        """The exact case an evaluator found: a model that misses its stated
        deadline, and a green check with the deadline printed beside it."""
        document = slow(starter(), 0.05)
        document["checks"][0].pop("end")
        results = judgements(document)
        self.assertEqual(1, len(results))
        self.assertTrue(results[0].ok, "the premise: this passes")
        self.assertGreater(results[0].first_at, 0.2,
                           "and it passes despite holding after the deadline "
                           "the requirement names")

    def test_the_same_model_fails_once_a_deadline_is_given(self):
        results = judgements(slow(starter(end=0.25), 0.05))
        self.assertFalse(results[0].ok)

    def test_validate_warns_about_it(self):
        findings = validate_document(document_from_dict(
            starter(**{"end": None})))
        warned = [f for f in findings if f.code == "unbounded-eventually"]
        self.assertEqual(1, len(warned), [f.code for f in findings])
        self.assertEqual("WARNING", warned[0].severity)
        self.assertIn("cannot fail for being late", warned[0].message)
        self.assertIn("REQ-SETTLE", warned[0].message)

    def test_a_bounded_one_is_not_warned_about(self):
        findings = validate_document(document_from_dict(starter()))
        self.assertEqual([], [f.code for f in findings
                              if f.code == "unbounded-eventually"])

    def test_an_always_check_is_not_warned_about(self):
        """`always` with no end is the STRONGER reading, not the weaker one:
        it must hold for the whole rest of the run."""
        findings = validate_document(document_from_dict(
            starter(mode="always", expect="x <= 1.1", end=None)))
        self.assertEqual([], [f.code for f in findings
                              if f.code == "unbounded-eventually"])


class TestTheVerdictSaysWhen(unittest.TestCase):
    """A count cannot show promptness. "holds at 37 of 100 samples" reads as
    substantial evidence and is compatible with holding far too late."""

    def test_an_eventually_verdict_leads_with_the_time(self):
        result = judgements(starter())[0]
        self.assertTrue(result.ok)
        self.assertIsNotNone(result.first_at)
        self.assertIn(f"first holds at t={result.first_at:g}", result.message)

    def test_it_is_the_number_the_requirement_is_about(self):
        """REQ-SETTLE says 0.2 s. The starter must beat it, and the verdict
        must be where a reader sees that it did."""
        result = judgements(starter())[0]
        self.assertLess(result.first_at, 0.2, result.message)

    def test_an_unbounded_pass_says_what_it_did_not_prove(self):
        """The same discipline `verify` and `equivalence` already apply: a
        result that reports what it did NOT establish is worth more than a
        bare green one."""
        result = judgements(starter(end=None))[0]
        self.assertTrue(result.ok)
        self.assertIn("could not have failed for being late", result.message)

    def test_a_bounded_pass_does_not(self):
        self.assertNotIn("could not have failed",
                         judgements(starter())[0].message)

    def test_first_at_survives_the_wire(self):
        """The editor reads verdicts as JSON; a field it cannot see is a
        field the report does not have."""
        self.assertIn("first_at", judgements(starter())[0].to_dict())


class TestEveryShippedCheckCanFail(unittest.TestCase):
    """The rule that keeps this honest: the examples are read as models of
    how to write a check, so a weak one in them teaches the weakness."""

    DOCUMENTS = [ROOT / "src/model_based/example-system.json",
                 ROOT / "examples/thermostat.json",
                 ROOT / "examples/attitude.json",
                 ROOT / "examples/attitude-composed.json",
                 ROOT / "examples/sensor-node.json",
                 ROOT / "src/model_based/example-mesh.json"]

    def test_no_shipped_eventually_is_unbounded(self):
        for path in self.DOCUMENTS:
            with self.subTest(path.name):
                for check in json.loads(path.read_text()).get("checks", []):
                    if check.get("mode") == "eventually":
                        self.assertIsNotNone(
                            check.get("end"),
                            f"{check['id']} passes if it ever happens, so it "
                            f"cannot fail for being late")

    def test_the_starter_is_held_to_it_too(self):
        for check in STARTER["checks"]:
            if check.get("mode") == "eventually":
                self.assertIsNotNone(check.get("end"), check["id"])


class TestAnErrorNamesTheAlternatives(unittest.TestCase):
    """`bad-field` taught an evaluator the whole namespace in one line;
    `unknown-signal` told them only that they were wrong. Same tool, same
    kind of mistake, and the candidates were in scope at both sites."""

    def document(self, **edits):
        document = json.loads(json.dumps(dict(STARTER)))
        document["checks"][0].update(edits)
        return document_from_dict(document)

    def test_a_misnamed_signal_lists_the_signals(self):
        findings = validate_document(self.document(signal="state:nonesuch"))
        bad = [f for f in findings if f.code == "unknown-signal"]
        self.assertEqual(1, len(bad), [f.code for f in findings])
        self.assertIn("filtered", bad[0].message)
        self.assertIn("there is", bad[0].message)

    def test_a_misnamed_anchor_signal_lists_them_too(self):
        findings = validate_document(self.document(
            after={"signal": "nonesuch", "holds": "x > 0.0"}))
        bad = [f for f in findings if f.code == "unknown-signal"]
        self.assertEqual(1, len(bad), [f.code for f in findings])
        self.assertIn("filtered", bad[0].message)


if __name__ == "__main__":
    unittest.main()
