"""The model is text you review in a diff, or the pitch is not true.

Everything else here is about the model being right. This is about the model
being *readable*, which is the claim that makes a git-native tool worth
choosing over one with a binary format -- and it is the claim that quietly
fails, because nothing about a noisy diff makes a test go red.

Two properties, and the second is the one that bit:

  * a shipped document is already in the form this project writes, so
    `mbsys` never rewrites a file it was asked to read; and
  * the editor writes the same bytes, so opening a model and saving it
    changes nothing at all.
"""

import json
import unittest
from pathlib import Path

from model_based.project import document_from_dict, document_to_dict

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = [ROOT / "src/model_based/example-system.json",
             ROOT / "examples/thermostat.json",
             ROOT / "examples/attitude.json",
             ROOT / "examples/attitude-composed.json",
             ROOT / "examples/sensor-node.json",
             ROOT / "src/model_based/example-mesh.json"]


def canonical(text: str) -> str:
    return json.dumps(document_to_dict(document_from_dict(json.loads(text))),
                      indent=2) + "\n"


class TestEveryShippedDocumentIsCanonical(unittest.TestCase):
    def test_reading_and_writing_one_changes_nothing(self):
        for path in DOCUMENTS:
            with self.subTest(path.name):
                text = path.read_text()
                self.assertEqual(canonical(text), text,
                                 f"{path.name} is not in the form this project "
                                 f"writes, so any tool that touches it rewrites it")

    def test_the_form_is_a_fixed_point(self):
        """Canonicalising twice must be canonicalising once."""
        for path in DOCUMENTS:
            with self.subTest(path.name):
                once = canonical(path.read_text())
                self.assertEqual(canonical(once), once)


class TestADefaultIsNotWrittenDown(unittest.TestCase):
    """A transition with no guard carrying `"guard": null` is a line of review
    for four characters of nothing."""

    def document(self):
        return document_from_dict(json.loads(DOCUMENTS[0].read_text()))

    def test_unset_fields_are_absent_rather_than_null(self):
        written = document_to_dict(self.document())
        plain = next(t for t in written["machines"][0]["transitions"]
                     if t["state"] == "closed")
        self.assertEqual(set(plain), {"state", "event", "target"}, plain)

    def test_leaving_them_out_is_not_lossy(self):
        """Which is what makes it safe: `from_dict` supplies the same value."""
        first = document_to_dict(self.document())
        second = document_to_dict(document_from_dict(first))
        self.assertEqual(first, second)

    def test_no_key_is_written_with_an_empty_value(self):
        """An empty value is a default spelled out, and worse than one.

        `"unit": ""` on an equation, `"inputs": []` on one whose parameters
        are its free variables, `"when": ""` on a rule that always fires --
        each is a line of diff saying nothing, and each teaches a reader of
        the shipped examples that the key is required. Those examples are the
        closest thing the document schema has to documentation, which is why
        this is stricter than taste: they are read to learn what a model must
        contain, so anything in them is being claimed to be necessary.
        """
        def empties(value, path, found):
            if isinstance(value, dict):
                for key, inner in value.items():
                    if inner == "" or inner == [] or inner == {}:
                        found.append(f"{path}.{key} = {inner!r}")
                    empties(inner, f"{path}.{key}", found)
            elif isinstance(value, list):
                for inner in value:
                    empties(inner, f"{path}[]", found)

        from model_based.system_cli import STARTER
        subjects = [(p.name, json.loads(p.read_text())) for p in DOCUMENTS]
        subjects.append(("mbsys new", dict(STARTER)))
        for name, raw in subjects:
            with self.subTest(name):
                found: list[str] = []
                empties(document_to_dict(document_from_dict(raw)), name, found)
                self.assertEqual([], found,
                                 "omit the key instead of writing it empty")

    def test_a_block_parameter_is_a_float_even_when_it_is_whole(self):
        """A browser has one number type and sends `0` for `0.0`. Without a
        coercion the document changed shape every time it passed through the
        editor -- six lines of diff for opening a file."""
        raw = json.loads(DOCUMENTS[0].read_text())
        for block in raw["blocks"]["blocks"]:
            block["params"] = {k: int(v) if float(v).is_integer() else v
                               for k, v in block.get("params", {}).items()}
        self.assertEqual(canonical(json.dumps(raw)), DOCUMENTS[0].read_text())


class TestAnEditIsASmallDiff(unittest.TestCase):
    """Stable key order, so a one-value change is a one-value change."""

    def test_changing_one_gain_changes_two_lines(self):
        import difflib

        text = DOCUMENTS[0].read_text()
        raw = json.loads(text)
        for block in raw["blocks"]["blocks"]:
            if block["id"] == "kp":
                block["params"]["k"] = 2.6
        after = canonical(json.dumps(raw))
        changed = [line for line in difflib.unified_diff(
            text.splitlines(1), after.splitlines(1), n=0)
            if line[:1] in "+-" and not line.startswith(("+++", "---"))]
        self.assertEqual(len(changed), 2, "".join(changed))
        self.assertIn("2.6", "".join(changed))
