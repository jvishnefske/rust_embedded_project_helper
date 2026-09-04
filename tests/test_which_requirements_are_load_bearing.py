"""If the model were wrong, would anything go red?

`checks.py` refuses the ways a single check can be vacuously green -- an
empty window, an anchor that never fires, a check nothing ran, an
`eventually` with no deadline. Those are properties of a check read on its
own. They cannot answer the question a team has once they have decided to
trust the green tick in their pipeline, which is about the suite.

So ask it. Change the model deliberately, one small way at a time, and re-run
every check. Three outcomes:

  * killed -- a check noticed;
  * not exercised -- the trace is byte-identical, so no scenario tells the
    mutant from the model and no check could have. The fix is a scenario;
  * survived -- the model behaves differently and everything stayed green.
    The fix is a check.

The middle case is what makes this worth doing HERE. In general software,
"equivalent mutants" are undecidable and each is a human adjudication -- the
single reason mutation testing rarely survives contact with a real project.
A trace is this model's complete observable behaviour and the simulator is
deterministic, so the question is `==` on two dicts of floats. The problem
that sinks it elsewhere is free here, and it turns into a second finding
instead of noise.

It found a real one immediately: negating the alarm's guard in
`examples/sensor-node.json`, so the alarm rises when the reading is BELOW the
limit, left every check green. REQ-ALARM said when the alarm must rise and
never that it must stay down.
"""

import json
import unittest
from pathlib import Path

from model_based.mutate import judge, mutations, run
from model_based.project import document_from_dict, validate_document

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"


def raw(path: Path = NODE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class TestTheMutantsAreValidModels(unittest.TestCase):
    """A mutant that does not load is not evidence about the checks."""

    def test_there_are_some(self):
        self.assertGreater(len(mutations(raw())), 10)

    def test_every_mutant_still_validates(self):
        from model_based.mutate import _apply

        document = raw()
        for mutant in mutations(document):
            with self.subTest(mutant.describe()):
                mutated = document_from_dict(_apply(document, mutant))
                self.assertIsNone(mutated.unreadable)
                errors = [f.code for f in validate_document(mutated)
                          if f.severity == "ERROR"]
                self.assertEqual([], errors, mutant.describe())

    def test_it_covers_the_three_places(self):
        kinds = {m.where.split(".")[0].split("[")[0] for m in mutations(raw())}
        self.assertIn("lp", kinds, "block parameters")
        self.assertIn("monitor", kinds, "machine variables and guards")

    def test_a_guard_mutant_parses(self):
        from model_based.expr import parse

        for mutant in mutations(raw()):
            if mutant.where.endswith(".guard"):
                with self.subTest(mutant.value):
                    parse(mutant.value)

    def test_a_wrongly_typed_parameter_is_not_mutated(self):
        """It is a document error, and `mutate` refuses to run on one; this
        guards the engine against being handed one anyway."""
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = True
        self.assertEqual([], [m for m in mutations(document)
                              if m.where == "lp.a"])


class TestTheThreeOutcomes(unittest.TestCase):
    def setUp(self):
        self.report = run(raw())

    def test_the_premise_that_the_model_starts_green(self):
        self.assertTrue(self.report.baseline_green)

    def test_all_three_happen_on_the_shipped_node(self):
        self.assertTrue(self.report.killed)
        self.assertTrue(self.report.survived)
        self.assertTrue(self.report.unexercised,
                        "the equivalence triage found nothing, which would "
                        "mean it is not working")

    def test_every_outcome_is_classified(self):
        self.assertEqual(
            len(self.report.outcomes),
            len(self.report.killed) + len(self.report.survived)
            + len(self.report.unexercised))

    def test_the_score_excludes_what_nothing_exercises(self):
        """Counting those as failures of the checks blames the wrong thing:
        the gap is in the scenarios."""
        moved = len(self.report.killed) + len(self.report.survived)
        self.assertAlmostEqual(len(self.report.killed) / moved,
                               self.report.score)
        self.assertLess(moved, len(self.report.outcomes))


class TestTheTriageIsExactRatherThanAGuess(unittest.TestCase):
    """The whole argument for doing this here."""

    def test_a_change_with_no_effect_is_not_exercised(self):
        """A guard relaxed from `>` to `>=` matters only if a sample lands
        exactly on the boundary. Nothing in these scenarios does, so the two
        models are indistinguishable -- and saying "your checks are weak"
        about that would be false."""
        report = run(raw())
        relaxed = [o for o in report.unexercised
                   if "relaxed" in o.mutant.how]
        self.assertTrue(relaxed, [o.mutant.how for o in report.unexercised])

    def test_it_compares_whole_traces(self):
        from model_based.mutate import _signature

        one, first, _ = judge(raw())
        two, second, _ = judge(raw())
        self.assertEqual(first, second, "the simulator must be deterministic "
                                        "or none of this means anything")
        self.assertTrue(first)

    def test_a_real_change_is_not_called_unexercised(self):
        from model_based.mutate import _apply, _signature

        document = raw()
        gain = next(m for m in mutations(document)
                    if m.where == "lp.a" and m.how == "zeroed")
        _, baseline, _ = judge(document)
        _, mutated, _ = judge(_apply(document, gain))
        self.assertNotEqual(baseline, mutated)


class TestItFoundTheInvertedRequirement(unittest.TestCase):
    """The finding that justifies the command."""

    def test_a_negated_guard_is_a_mutant(self):
        negations = [m for m in mutations(raw()) if m.how == "negated"
                     and m.where.endswith(".guard")]
        self.assertTrue(negations)

    def test_the_alarm_guard_reversed_is_now_caught(self):
        """It was not: with REQ-ALARM alone, an alarm that rises BELOW the
        limit satisfied every check, because the requirement said when the
        alarm must rise and never that it must stay down. REQ-QUIET was
        written because this said so."""
        from model_based.mutate import _apply

        document = raw()
        reversal = next(
            m for m in mutations(document)
            if m.where.startswith("monitor[0].guard") and m.how == "negated")
        verdicts, _, _ = judge(_apply(document, reversal))
        self.assertIn(False, verdicts.values(),
                      "the alarm now rises below the limit and nothing "
                      "noticed")

    def test_the_requirement_that_catches_it_is_shipped(self):
        self.assertIn("REQ-QUIET", [r["id"] for r in raw()["requirements"]])


class TestTheShippedExamplesAreHonest(unittest.TestCase):
    def test_the_node_still_passes_its_own_checks(self):
        _, _, errors = judge(raw())
        self.assertEqual([], errors)

    def test_the_smoothness_check_can_actually_fail(self):
        """It was `x <= 40.0` on a signal that peaks at 20 -- a bound the RAW
        signal satisfies, verifying a requirement whose text is "smoothed,
        not raw". A pass-through must fail it."""
        from model_based.mutate import _apply

        document = raw()
        unity = next(m for m in mutations(document)
                     if m.where == "lp.a" and m.how == "set to one")
        verdicts, _, _ = judge(_apply(document, unity))
        smoothed = [ok for (_, check), ok in verdicts.items()
                    if check == "smoothed"]
        self.assertTrue(smoothed, "the check did not run")
        self.assertIn(False, smoothed,
                      "a pass-through is not smoothing and the check that "
                      "says so must say so")


if __name__ == "__main__":
    unittest.main()


class TestADivergedModelIsNotEvidence(unittest.TestCase):
    """Mutants diverge routinely, and the tool could not survive one.

    `single()` rounded to `f32` by packing, which RAISES past the range --
    so a model that blew up produced an `OverflowError` traceback out of
    `mbsys check`. Rust's `as f32` saturates to an infinity. The oracle was
    not modelling `f32`; it was modelling `f32` plus an exception, which is a
    disagreement with the generated code in the one direction this project
    cannot afford.
    """

    def test_rounding_saturates_rather_than_raising(self):
        from model_based.expr import single

        self.assertEqual(float("inf"), single(1e40))
        self.assertEqual(float("-inf"), single(-1e40))
        self.assertAlmostEqual(0.25, single(0.25))

    def test_a_diverging_model_checks_without_a_traceback(self):
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = -1.0
        verdicts, _, _ = judge(document)
        self.assertTrue(verdicts, "it ran at all")

    def test_a_check_over_an_infinity_fails(self):
        """`x <= 40.0` is true of `-inf`. Without this the report was PASS
        with `[-inf, 0]` printed beside it as its evidence."""
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = -1.0
        verdicts, _, _ = judge(document)
        self.assertIn(False, verdicts.values())

    def test_a_condition_that_is_true_of_an_infinity_still_fails(self):
        """`x <= 1e30` is true of `-inf`, so a diverged run reported PASS
        with `[-inf, 0]` printed beside it as its evidence."""
        from model_based.checks import Check, run_checks
        from model_based.simulate import Trace

        trace = Trace(t=[0.0, 0.1, 0.2],
                      series={"y": [1.0, 2.0, float("-inf")]}, dt=0.1)
        check = Check(id="bounded", signal="y", expect="x <= 1.0e30")
        result = run_checks(trace, [check])[0]
        self.assertFalse(result.ok)
        self.assertIn("diverged", result.message)

    def test_a_nan_is_caught_too(self):
        from model_based.checks import Check, run_checks
        from model_based.simulate import Trace

        trace = Trace(t=[0.0, 0.1], series={"y": [1.0, float("nan")]}, dt=0.1)
        result = run_checks(
            trace, [Check(id="b", signal="y", expect="x <= 1.0e30")])[0]
        self.assertFalse(result.ok)
        self.assertIn("diverged", result.message)

    def test_a_finite_run_is_untouched(self):
        from model_based.checks import Check, run_checks
        from model_based.simulate import Trace

        trace = Trace(t=[0.0, 0.1], series={"y": [1.0, 2.0]}, dt=0.1)
        result = run_checks(
            trace, [Check(id="b", signal="y", expect="x <= 1.0e30")])[0]
        self.assertTrue(result.ok)


class TestAParameterIsANumber(unittest.TestCase):
    """`float(True)` is `1.0`, so a boolean gain silently became unity gain --
    and unity gain on a one-pole filter is a pass-through, i.e. the filter is
    gone and the document does not say so."""

    def codes(self, document: dict) -> list[str]:
        return [f.code for f in validate_document(document_from_dict(document))]

    def test_a_boolean_gain(self):
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = True
        self.assertIn("wrong-shape", self.codes(document))

    def test_a_quoted_number(self):
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = "0.2"
        self.assertIn("wrong-shape", self.codes(document))

    def test_a_real_number_is_fine(self):
        document = raw()
        document["blocks"]["blocks"][0]["params"]["a"] = 1
        self.assertNotIn("wrong-shape", self.codes(document))

    def test_an_expression_field_rejects_an_object(self):
        document = raw()
        document["device"]["telemetry"]["fields"]["state"] = {"expr": "state"}
        self.assertIn("wrong-shape", self.codes(document))

    def test_a_composite_parameter_may_be_an_expression(self):
        """An inner parameter may be an expression over the composite's own,
        which is what lets two instances differ by something other than
        hand-worked numbers."""
        document = json.loads(
            (ROOT / "examples" / "attitude-composed.json").read_text())
        self.assertEqual([], [f.code for f in validate_document(
            document_from_dict(document)) if f.severity == "ERROR"])


class TestValidatingNeverRaises(unittest.TestCase):
    """Loading was made unable to raise when a document that could not be
    built started explaining itself instead of showing a KeyError. The same
    rule was never applied to VALIDATING, so a value the loader coerced past
    came out as a traceback from `expr.py` or a ZeroDivisionError from the
    scheduler."""

    def cases(self):
        one = raw(); one["blocks"]["blocks"][0]["rate_hz"] = 0
        two = raw(); two["device"]["compute"]["inputs"] = {"raw": {"s": "raw"}}
        three = raw(); three["device"]["telemetry"]["fields"]["state"] = {"e": 1}
        return {"a rate of zero": one, "an object as a source": two,
                "an object as an expression": three}

    def test_none_of_them_raise(self):
        for name, document in self.cases().items():
            with self.subTest(name):
                findings = validate_document(document_from_dict(document))
                self.assertTrue(findings, "and something is reported")

    def test_a_block_rate_of_zero_is_a_finding(self):
        document = raw()
        document["blocks"]["blocks"][0]["rate_hz"] = 0
        codes = [f.code for f in validate_document(document_from_dict(document))]
        self.assertIn("bad-rate", codes)
        self.assertNotIn("validator-stopped", codes,
                         "this one is diagnosed properly, not caught")

    def test_the_backstop_is_silent_when_something_explains_it(self):
        document = raw()
        document["device"]["telemetry"]["fields"]["state"] = {"e": 1}
        codes = [f.code for f in validate_document(document_from_dict(document))]
        self.assertIn("wrong-shape", codes)
        self.assertNotIn("validator-stopped", codes)
