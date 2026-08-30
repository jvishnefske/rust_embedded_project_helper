"""`mbsys`, which exists so the editor is not the only way to check a model.

An editor that cannot run in CI leaves the check optional, and a CI check that
reads a different format from the editor is one people learn to distrust. Each
command here reads the same document the editor saves.
"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from model_based.system_cli import EXAMPLE, main


def run(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class TestValidate(unittest.TestCase):
    def test_the_example_passes_and_still_reports_its_warnings(self):
        code, out, _ = run("validate", str(EXAMPLE))
        self.assertEqual(code, 0)
        self.assertIn("0 error(s)", out)
        self.assertIn("WARNING", out)

    def test_strict_makes_warnings_fail_the_gate(self):
        code, _, _ = run("validate", str(EXAMPLE), "--strict")
        self.assertEqual(code, 1)

    def test_an_error_fails_without_strict(self):
        document = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        document["equations"].append({"name": "broken", "expression": "x / 0"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "doc.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            code, out, _ = run("validate", str(path))
        self.assertEqual(code, 1)
        self.assertIn("division-by-zero", out)


class TestExpr(unittest.TestCase):
    def test_one_expression_in_three_languages(self):
        code, out, _ = run("expr", "hypot(a, b) < 6", "-b", "a=3", "-b", "b=4")
        self.assertEqual(code, 0)
        self.assertIn("libm::hypotf(a, b) < 6.0", out)
        self.assertIn("math.hypot(a, b) < 6.0", out)
        self.assertIn("value      True", out)

    def test_a_refusal_points_at_the_character(self):
        code, _, err = run("expr", "x ^ 2")
        self.assertEqual(code, 1)
        self.assertIn("pow(x, y)", err)
        self.assertIn("^", err.splitlines()[-1])


class TestGenerate(unittest.TestCase):
    def test_generate_writes_a_crate(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run("generate", str(EXAMPLE), "-o", tmp)
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "src" / "lib.rs").exists())
            self.assertIn("Cargo.toml", out)

    def test_generate_to_stdout_names_each_file(self):
        code, out, _ = run("generate", str(EXAMPLE))
        self.assertEqual(code, 0)
        self.assertIn("===== src/lib.rs =====", out)

    def test_example_prints_a_document_that_validates(self):
        code, out, _ = run("example")
        self.assertEqual(code, 0)
        self.assertIn("equations", json.loads(out))


class TestSimulate(unittest.TestCase):
    """A trace CI can read, so a control law regression is a diff."""

    def test_it_prints_csv_of_the_signals_asked_for(self):
        code, out, _ = run("simulate", str(EXAMPLE), "--steps", "8",
                           "--dt", "0.01", "--signal", "sat", "--signal", "integ")
        self.assertEqual(code, 0)
        rows = [line.split(",") for line in out.strip().splitlines()]
        self.assertEqual(rows[0], ["t", "sat", "integ"])
        self.assertEqual(len(rows), 9)
        self.assertGreater(float(rows[-1][1]), 0.0, "a flat trace proves nothing")

    def test_it_uses_the_stimulus_the_document_carries(self):
        """No flags, and the plot the author saw is the plot CI sees."""
        code, out, err = run("simulate", str(EXAMPLE), "--steps", "8",
                             "--signal", "sat")
        self.assertEqual(code, 0)
        self.assertNotIn("warning:", err, "the example drives all its inputs")
        values = [float(line.split(",")[1]) for line in out.strip().splitlines()[1:]]
        self.assertEqual(values[0], 0.0)
        self.assertGreater(max(values), 0.0)

    def test_the_numbers_are_full_precision(self):
        """Rounded output would make a bit-level regression invisible in a diff."""
        _, out, _ = run("simulate", str(EXAMPLE), "--steps", "8", "--signal", "sat")
        self.assertTrue(
            any(len(line.split(",")[1].split(".")[-1]) > 8
                for line in out.strip().splitlines()[1:]),
            out)

    def test_an_unknown_signal_lists_the_ones_there_are(self):
        code, _, err = run("simulate", str(EXAMPLE), "--signal", "nope")
        self.assertEqual(code, 1)
        self.assertIn("nope", err)
        self.assertIn("integ", err)

    def test_a_malformed_stimulus_flag_is_refused(self):
        code, _, err = run("simulate", str(EXAMPLE), "--stimulus", "setpoint")
        self.assertEqual(code, 1)
        self.assertIn("NAME=EXPRESSION", err)

    def test_a_document_with_no_block_diagram_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bare.json"
            path.write_text(json.dumps(
                {"name": "bare", "equations": [], "machines": []}))
            code, _, err = run("simulate", str(path))
        self.assertEqual(code, 1)
        self.assertIn("no block diagram", err)


if __name__ == "__main__":
    unittest.main()


class TestDemo(unittest.TestCase):
    """The first ninety seconds of somebody's evaluation.

    Tested because it is the one command most likely to be run before anything
    else and least likely to be run by us -- and a broken front door costs more
    than a broken feature.
    """

    def test_it_runs_with_no_arguments(self):
        code, out, err = run("demo")
        self.assertEqual(code, 0, err)
        self.assertIn("MODEL", out)
        self.assertIn("VALIDATE", out)
        self.assertIn("GENERATE", out)
        self.assertIn("VERIFY", out)

    def test_it_shows_one_expression_in_three_languages(self):
        _code, out, _err = run("demo")
        self.assertIn("core::f32::consts::PI", out)
        self.assertIn("M_PI", out)
        self.assertIn("math.pi", out)

    def test_it_names_the_diff_as_the_point(self):
        _code, out, _err = run("demo")
        self.assertIn("git diff", out)

    def test_it_degrades_without_a_compiler(self):
        """An evaluator without Rust installed must still see something, and be
        told exactly what they are missing rather than shown a traceback."""
        import model_based.verify as verify_module

        original = verify_module.CARGO
        verify_module.CARGO = None
        try:
            code, out, _err = run("demo")
        finally:
            verify_module.CARGO = original
        self.assertEqual(code, 0)
        self.assertIn("cargo is not on PATH", out)
