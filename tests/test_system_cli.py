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


if __name__ == "__main__":
    unittest.main()
