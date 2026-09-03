"""Writing your own model, which is where the first real value is.

An outside evaluator with thirty minutes got the worked example running in
seconds and then spent seven attempts and two minutes of tracebacks building a
three-block model of their own -- succeeding only by mining `mbsys example`
for the shape of a connection. Their verdict was that without that they would
have been stuck indefinitely.

Two things were wrong. There was nowhere to start: the only worked example is
a finished system with equations, a machine, channels and a device in it, so
the smallest thing that works looked like it had to have all of them. And a
document that would not load raised where it stood -- `KeyError: 'id'`, no
path, no line, nothing about what was expected -- while the SAME knowledge sat
in `schema.py`, unreachable, because the raise happened before the key check
ran.

So: `mbsys new` prints a model that works, and a document that cannot be built
is reported in the model's own vocabulary rather than as a traceback.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from model_based.project import (
    document_from_dict,
    document_to_dict,
    validate_document,
)
from model_based.system_cli import STARTER

ROOT = Path(__file__).resolve().parents[1]


def mbsys(*args, cwd=None):
    return subprocess.run(
        [sys.executable, "-m", "model_based.system_cli", *args],
        capture_output=True, text=True, timeout=300, cwd=cwd or ROOT,
        env={"PYTHONPATH": "src", "PATH": "/usr/bin:/bin"})


class TestTheStarterModelWorks(unittest.TestCase):
    """Run the real commands. A golden file would only prove it had not
    changed, which is not the property that matters."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "model.json"
        emitted = mbsys("new")
        self.assertEqual(0, emitted.returncode, emitted.stderr)
        self.path.write_text(emitted.stdout, encoding="utf-8")

    def test_it_validates_with_nothing_to_report(self):
        done = mbsys("validate", str(self.path))
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("0 error(s), 0 warning(s)", done.stdout)

    def test_it_passes_its_own_check(self):
        """A starter that its own gate rejects would be worse than none:
        `check` refuses a document with no checks, and refuses a check no
        scenario runs."""
        done = mbsys("check", str(self.path))
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("1/1 judgement(s) passed", done.stdout)

    def test_it_generates_rust(self):
        done = mbsys("generate", str(self.path))
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("#![no_std]", done.stdout)
        self.assertIn("pub fn step", done.stdout)

    def test_it_is_its_own_canonical_form(self):
        """Otherwise the first Save from the editor produces a diff
        attributable to whoever pressed the button -- which is the wound this
        project went to some trouble to close."""
        text = self.path.read_text(encoding="utf-8")
        rebuilt = json.dumps(
            document_to_dict(document_from_dict(json.loads(text))), indent=2) + "\n"
        self.assertEqual(text, rebuilt)

    def test_the_change_the_tour_promises_actually_fails(self):
        """The tour says: change `k` to 0.01 and the requirement breaks. If it
        did not, the first thing anybody is told to do would not work."""
        document = json.loads(self.path.read_text(encoding="utf-8"))
        for block in document["blocks"]["blocks"]:
            if block["id"] == "k":
                block["params"]["k"] = 0.01
        slow = Path(self.tmp.name) / "slow.json"
        slow.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")

        checked = mbsys("check", str(slow))
        self.assertEqual(1, checked.returncode, "the gate did not fail")
        self.assertIn("0/1 judgement(s) passed", checked.stdout)

        reviewed = mbsys("review", str(self.path), str(slow))
        self.assertEqual(1, reviewed.returncode)
        self.assertIn("REGRESSIONS", reviewed.stdout)
        self.assertIn("REQ-SETTLE", reviewed.stdout)
        self.assertIn("params.k: 0.2 -> 0.01", reviewed.stdout)

    def test_the_tour_goes_to_stderr_so_the_json_can_be_piped(self):
        emitted = mbsys("new")
        json.loads(emitted.stdout)  # raises if the tour leaked into stdout
        self.assertIn("mbsys validate", emitted.stderr)
        self.assertIn('"block": null', emitted.stderr,
                      "the one thing a traceback had to teach")

    def test_writing_it_refuses_to_clobber(self):
        done = mbsys("new", "-o", str(self.path))
        self.assertEqual(2, done.returncode)
        self.assertIn("already exists", done.stderr)
        self.assertIn("nothing was written", done.stderr)

    def test_it_uses_only_stock_blocks(self):
        """So a mistyped kind is met by the finding that lists the nine that
        exist, rather than by two findings whose second one misleads."""
        from model_based.blocks import BUILTIN

        self.assertNotIn("blockKinds", STARTER)
        for block in STARTER["blocks"]["blocks"]:
            self.assertIn(block["kind"], BUILTIN)


class TestADocumentThatWillNotLoad(unittest.TestCase):
    """It is reported, not raised. The editor saves what somebody is halfway
    through writing, and a loader that refuses loses their work."""

    def broken(self, mutate):
        document = json.loads(
            (ROOT / "src/model_based/example-system.json").read_text(encoding="utf-8"))
        mutate(document)
        return document_from_dict(document)

    def codes(self, mutate):
        return [f.code for f in validate_document(self.broken(mutate))]

    def test_a_block_with_no_id_is_a_finding(self):
        codes = self.codes(lambda d: d["blocks"]["blocks"][0].pop("id"))
        self.assertIn("missing-key", codes)

    def test_the_finding_names_the_path_and_what_was_expected(self):
        found = next(f for f in validate_document(
            self.broken(lambda d: d["blocks"]["blocks"][0].pop("id")))
            if f.code == "missing-key")
        self.assertIn("blocks.blocks[]", found.subject)
        self.assertIn("'id'", found.message)
        for sibling in ("kind", "params", "rate_hz"):
            self.assertIn(sibling, found.message)

    def test_a_misspelled_key_is_diagnosed_even_though_loading_fails(self):
        """The detail that made the old behaviour so bad. Writing `from`/`to`
        for a transition raised `KeyError: 'state'`, and the diagnosis naming
        both wrong keys was already computed -- after the raise, so nobody saw
        it."""
        def rename(document):
            row = document["machines"][0]["transitions"][0]
            row["from"] = row.pop("state")
            row["to"] = row.pop("target", None)

        findings = validate_document(self.broken(rename))
        codes = {f.code for f in findings}
        self.assertIn("missing-key", codes, "it should say `state` is needed")
        self.assertIn("unknown-key", codes, "and that `from` is not a key")
        unknown = sorted(f.subject for f in findings if f.code == "unknown-key")
        self.assertEqual(["machines[].transitions[]:from",
                          "machines[].transitions[]:to"], unknown)

    def test_the_document_still_loads(self):
        """Enough of one to hang the findings off, and enough for the editor
        to save what it was given."""
        document = self.broken(lambda d: d["blocks"]["blocks"][0].pop("id"))
        self.assertIsNotNone(document)
        self.assertEqual("hatch", document.name)
        self.assertIsNotNone(document.unreadable)

    def test_something_that_is_not_a_document_at_all(self):
        self.assertIn("unreadable-document",
                      [f.code for f in validate_document(document_from_dict([1, 2]))])

    def test_the_cli_says_it_rather_than_tracing_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            document = json.loads(
                (ROOT / "src/model_based/example-system.json").read_text())
            document["blocks"]["blocks"][0].pop("id")
            path.write_text(json.dumps(document), encoding="utf-8")
            done = mbsys("validate", str(path))
        self.assertEqual(1, done.returncode)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("missing-key", done.stdout)
        self.assertIn("blocks.blocks[] takes", done.stdout)


if __name__ == "__main__":
    unittest.main()
