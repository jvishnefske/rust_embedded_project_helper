"""The check that the block-diagram check can fail.

`mbsys verify` already compared firmware telemetry against the interpreter and
reported "10/10 frames match, PASS". It reported that with every `Gain::new`
in the generated `blocks.rs` rewritten to `999.0` and a subtraction reversed,
because it drives the firmware with a stimulus it synthesises itself and for
the worked example that stimulus left the graph's output telemetry field at
zero in all ten compared frames. The README's headline claim -- "the code
generated from it is checked against the model rather than trusted" -- was
false for the control law, and nothing failed.

So the cases below are ordered around the sabotage rather than around the
happy path. A differential check that has never been SEEN to fail is
indistinguishable from the one it replaces, and the way that one passed was by
comparing a flat line against a flat line. Two of these tests rewrite the
generated Rust and require the comparison to name the diverging signal and the
step; one requires that a comparison over signals that never moved is not
reported as a pass at all.
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from model_based.differential import (
    DifferentialError,
    DifferentialResult,
    ScenarioComparison,
    bits,
    compare,
    default_root,
    report,
)
from model_based.project import document_from_dict, write_project

CARGO = os.environ.get("CARGO") or shutil.which("cargo")
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src" / "model_based" / "example-system.json"
ATTITUDE = ROOT / "examples" / "attitude.json"


def load(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def sabotage(root: Path, pattern: str, replacement: str) -> None:
    """Rewrites the GENERATED Rust, the way a broken generator would.

    Editing the crate rather than the model is the whole point: a bug in
    `codegen.py` produces exactly this -- a `blocks.rs` that compiles, runs,
    and computes something the document does not describe. Asserting the edit
    landed matters as much as the edit, because a pattern that stopped
    matching would leave these tests passing against untouched code.
    """
    path = root / "src" / "blocks.rs"
    text = path.read_text(encoding="utf-8")
    patched, count = re.subn(pattern, replacement, text)
    if not count:
        raise AssertionError(
            f"nothing in the generated blocks.rs matched {pattern!r}, so this "
            f"test would sabotage nothing and pass for the wrong reason")
    path.write_text(patched, encoding="utf-8")


class TestAComparisonOverAFlatLineIsNotAPass(unittest.TestCase):
    """No cargo needed: this is the shipped defect, stated as an assertion.

    Ten frames of zero equalling ten frames of zero is what "10/10 frames
    match, PASS" was. A result whose every compared signal held one value for
    the whole run has answered nothing, so it must not read as `ok`.
    """

    def result(self, series):
        comparison = ScenarioComparison(
            id="flat", steps=len(series), signals=("current_ma",),
            expected={"current_ma": [bits(v) for v in series]},
            actual={"current_ma": [bits(v) for v in series]},
            divergences=(),
        )
        return DifferentialResult(comparisons=(comparison,), root=Path("."))

    def test_ten_frames_of_zero_matching_ten_frames_of_zero_is_not_ok(self):
        result = self.result([0.0] * 10)
        self.assertEqual(result.divergences, ())
        self.assertFalse(result.moved)
        self.assertFalse(result.ok, "a comparison of a flat line passed")
        self.assertIn("not one compared signal changed value", report(result))

    def test_a_signal_that_moves_makes_the_same_comparison_meaningful(self):
        result = self.result([0.0, 0.0, 0.25, 0.5])
        self.assertTrue(result.moved)
        self.assertTrue(result.ok)

    def test_a_signal_that_never_moved_is_named_even_when_others_did(self):
        """Otherwise the note disappears exactly when it is worth reading.

        `attitude`'s roll step leaves pitch and yaw at zero, legitimately. It
        is still true that those two columns of the comparison prove nothing,
        and a reader deciding whether the check covers their axis needs to be
        told which columns those are.
        """
        comparison = ScenarioComparison(
            id="roll-step", steps=3, signals=("roll_demand", "yaw_demand"),
            expected={"roll_demand": [bits(0.0), bits(0.5), bits(1.0)],
                      "yaw_demand": [bits(0.0)] * 3},
            actual={"roll_demand": [bits(0.0), bits(0.5), bits(1.0)],
                    "yaw_demand": [bits(0.0)] * 3},
            divergences=(),
        )
        self.assertEqual(comparison.constant, ("yaw_demand",))
        self.assertIn("yaw_demand", report(
            DifferentialResult(comparisons=(comparison,), root=Path("."))))


class TestWhatTheCheckRefusesToAnswer(unittest.TestCase):
    """An unanswered question must not look like a pass. No cargo needed."""

    def test_a_document_with_no_scenarios_is_an_error_not_a_pass(self):
        """The defect, in its purest form: nothing drove the generated code.

        A document with no scenarios drives the crate with nothing at all, and
        "zero divergences over zero steps" is arithmetically true and worth
        nothing. It has to raise.
        """
        document = load(EXAMPLE)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DifferentialError) as caught:
                compare(document, tmp, scenarios=[])
        self.assertIn("nothing to drive the generated code with",
                      str(caught.exception))

    def test_a_document_with_no_block_diagram_is_an_error_not_a_pass(self):
        document = load(EXAMPLE)
        document.blocks = None
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DifferentialError):
                compare(document, tmp)


class TestTheStimulusReachingTheCrateIsTheOneTheModelSaw(unittest.TestCase):
    """No cargo needed. Guards the comparison against its own harness.

    The two sides have to be driven by identical `f32` values. If the harness
    re-evaluated the stimulus expressions itself, a rounding difference
    between the two evaluations would show up as a divergence that is real,
    reported, and about this file rather than about the model -- and the first
    person to see it would conclude the check is noisy and turn it off.

    So the drive values are read back out of the interpreter's own trace, and
    this says so in a way that fails if somebody reintroduces the second
    evaluation.
    """

    def test_every_literal_in_the_harness_is_a_bit_pattern_from_the_trace(self):
        from model_based.differential import _harness
        from model_based.simulate import run_scenario

        document = load(EXAMPLE)
        scenario = document.scenarios[0]
        trace = run_scenario(document.blocks, scenario, kinds=document.catalogue())
        drive = [[trace.series[f"in:{n}"][i] for n in document.blocks.inputs]
                 for i in range(len(trace.t))]
        rust = _harness(document, [(scenario, drive)])

        emitted = [int(m) for m in re.findall(r"f32::from_bits\((\d+)u32\)", rust)]
        self.assertEqual(len(emitted), scenario.steps * len(document.blocks.inputs))
        self.assertEqual([f"{v:08x}" for v in emitted],
                         [bits(v) for row in drive for v in row])
        # And they are not all the same number, which a broken read of the
        # trace ("hold every input at zero") would also satisfy.
        self.assertGreater(len(set(emitted)), 1)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestTheGeneratedControlLawIsDrivenByTheDocumentsOwnScenarios(unittest.TestCase):
    """Compiles the crate and runs it. The positive half."""

    def test_the_worked_example_matches_bit_for_bit_and_actually_moved(self):
        document = load(EXAMPLE)
        with tempfile.TemporaryDirectory() as tmp:
            result = compare(document, tmp)
        self.assertEqual(result.divergences, ())
        self.assertEqual(len(result.comparisons), len(document.scenarios))
        self.assertEqual(result.steps, sum(s.steps for s in document.scenarios))
        # The assertion the old check could not make. `command` has to have
        # gone somewhere, or agreement means both sides emitted a constant.
        self.assertTrue(result.moved)
        self.assertTrue(result.ok)

    def test_the_flagship_control_example_needs_no_device_binding(self):
        """`attitude.json` has scenarios and a block graph and no `device`.

        It is the realistic control model -- seventy-one blocks, thirteen
        scenarios -- and the earlier chain could not touch it at all, because
        that chain runs through firmware and firmware needs a binding. A check
        of the generated control law that only works for documents that also
        bind a chip covers the examples and not the users.
        """
        document = load(ATTITUDE)
        self.assertIsNone(document.device)
        with tempfile.TemporaryDirectory() as tmp:
            result = compare(document, tmp)
        self.assertTrue(result.ok, report(result))
        self.assertEqual(result.steps, 6600)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestSabotagingTheGeneratedRustIsCaught(unittest.TestCase):
    """The point of the whole feature.

    Each of these rewrites the generated `blocks.rs` and requires the
    comparison to fail and to say WHERE. Both edits are ones the old
    `verify`/`compare_observed` chain was measured passing with.
    """

    def diverge(self, pattern: str, replacement: str, document=None):
        document = document or load(EXAMPLE)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        write_project(document, tmp)
        sabotage(Path(tmp), pattern, replacement)
        # `generate=False`: the crate on disk is the thing under test now, and
        # regenerating it would quietly undo the sabotage and pass.
        return compare(document, tmp, generate=False)

    def test_a_rewritten_gain_constant_is_caught_and_located(self):
        result = self.diverge(r"Gain::new\(2\.5\)", "Gain::new(999.0)")
        self.assertFalse(result.ok, "a 400x gain matched the model")
        first = result.divergences[0]
        self.assertEqual(first.signal, "command")
        self.assertIn(first.scenario, {s.id for s in load(EXAMPLE).scenarios})
        # A step number somebody can go and look at, not just "they differ".
        self.assertIsInstance(first.step, int)
        self.assertNotEqual(first.expected, first.actual)
        self.assertRegex(str(first), r"^\S+ step \d+: command expected "
                                     r"[0-9a-f]{8}, got [0-9a-f]{8}$")

    def test_a_reversed_subtraction_is_caught(self):
        """The other half of the sabotage the old chain passed with.

        A sign error in an error term is the textbook generator bug: it
        compiles, it runs, it produces plausible numbers, and it is a
        controller wired backwards. Gains and signs are separate cases because
        a check keyed on magnitude alone would catch one and not the other.
        """
        result = self.diverge(r"\{ a - b \}", "{ b - a }")
        self.assertFalse(result.ok)
        self.assertTrue(result.divergences)
        self.assertEqual({d.signal for d in result.divergences}, {"command"})

    def test_the_divergence_is_reported_for_every_scenario_that_shows_it(self):
        """Not just the first, so a reader can see how wide the damage is."""
        result = self.diverge(r"Gain::new\(2\.5\)", "Gain::new(999.0)")
        failed = [c.id for c in result.comparisons if not c.ok]
        self.assertGreater(len(failed), 1, report(result))
        text = report(result)
        for scenario in failed:
            self.assertIn(scenario, text)
        self.assertIn("expected", text)

    def test_the_flagship_control_example_catches_it_too(self):
        """71 blocks and no device binding: the same sabotage, the same catch.

        The small example has one gain and one output; a check that only ever
        ran against it could be keyed to that shape by accident.
        """
        result = self.diverge(r"Gain::new\(0\.12\)", "Gain::new(999.0)",
                              document=load(ATTITUDE))
        self.assertFalse(result.ok)
        # The wrong gain is on the yaw rate term, and it reaches the mixer:
        # naming which signals moved is the difference between "the crate is
        # wrong" and "here is what it broke".
        self.assertEqual({d.signal for d in result.divergences},
                         {"yaw_demand", "m1", "m2", "m3", "m4"})
        self.assertRegex(report(result),
                         r"step \d+: \w+ expected [0-9a-f]{8}, got [0-9a-f]{8}")


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestTheCommandLineExitsNonZero(unittest.TestCase):
    """A check whose failure does not reach the exit code is not a gate.

    `mbsys check` is the CI gate; the flag is only worth anything if a
    divergence turns a green pipeline red. Driven through `main` rather than
    around it, because the argument name, the wiring and the return value are
    three separate places this could be broken.
    """

    def run_check(self, *extra: str) -> tuple[int, str]:
        import contextlib
        import io

        from model_based.system_cli import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["check", str(EXAMPLE), *extra])
        return code, out.getvalue()

    def test_the_flag_passes_on_the_generated_code_as_generated(self):
        code, text = self.run_check("--against-generated")
        self.assertEqual(code, 0, text[-3000:])
        self.assertIn("match the compiled crate bit-for-bit", text)

    def test_and_exits_one_when_the_generated_rust_is_wrong(self):
        """The gate, closing. Sabotage is injected where the crate is written.

        Patching `write_project` is how the generated code gets to be wrong
        without the model being wrong -- which is precisely the failure a
        generator bug produces, and the one nothing here could previously
        detect.
        """
        from model_based import differential

        real = differential.write_project

        def bodged(document, out_dir, *args, **kwargs):
            root = real(document, out_dir, *args, **kwargs)
            sabotage(Path(root), r"Gain::new\(2\.5\)", "Gain::new(999.0)")
            return root

        differential.write_project = bodged
        try:
            code, text = self.run_check("--against-generated")
        finally:
            differential.write_project = real
        self.assertEqual(code, 1, text[-3000:])
        self.assertRegex(text, r"step \d+: command expected [0-9a-f]{8}, "
                               r"got [0-9a-f]{8}")

    def test_the_flag_is_off_by_default_so_check_still_runs_without_cargo(self):
        """`check` is the model's gate and must not start needing a toolchain."""
        code, text = self.run_check()
        self.assertEqual(code, 0, text[-2000:])
        self.assertNotIn("Against the generated crate", text)


class TestWhereTheCrateIsBuilt(unittest.TestCase):
    def test_the_build_directory_is_keyed_by_the_documents_content(self):
        """A changed document gets a fresh directory rather than a dirty one.

        Reusing one directory across documents is how a stale `blocks.rs`
        becomes the thing that passed -- and this check exists to stop exactly
        that class of confusion, so it cannot be the source of one.
        """
        document = load(EXAMPLE)
        first = default_root(document)
        document.name = document.name + "-changed"
        self.assertNotEqual(first, default_root(document))

    def test_it_sits_beside_the_firmware_build_roots_not_inside_the_target(self):
        from model_based.verify import build_roots_dir, shared_target

        root = default_root(load(EXAMPLE))
        self.assertEqual(root.parent, build_roots_dir())
        self.assertNotIn(str(shared_target()), str(root))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
