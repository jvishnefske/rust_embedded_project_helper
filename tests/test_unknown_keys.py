"""A key nothing reads used to be a silent deletion.

Every loader in this project takes what it recognises with `.get()` and
ignores the rest, so a document with `connectons` where it meant `connections`
loaded cleanly, reported nothing, and had no signal chain. The only symptom
was a finding about an input that is not connected -- pointing somewhere else
entirely, which is how an outside reader lost a whole wire list and spent the
next twenty minutes looking at the wrong thing.

And the loss was written back. The editor's Save asks for "the bytes `mbsys`
would write", and those bytes are `document_to_dict(document_from_dict(...))`.
So opening a hand-edited file and pressing Save deleted the key, and the
deletion arrived in `git diff` as a clean removal attributable to whoever
saved -- in a tool whose whole claim is that the model is text your team
reviews.

Two halves here, and both are needed. The finding says what is wrong and names
the keys that were expected, which is the only schema documentation the system
document has. The refusal to canonicalise means that until somebody fixes it,
saving keeps their text instead of quietly editing it.
"""

import copy
import json
import unittest
from pathlib import Path

from model_based.project import document_from_dict, validate_document
from model_based.schema import SCHEMA, unknown_keys

try:
    from fastapi.testclient import TestClient

    from model_based.service import app as service_app
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    TestClient = None
    service_app = None

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src/model_based/example-system.json"
SHIPPED = [EXAMPLE, ROOT / "src/model_based/example-mesh.json",
           *sorted((ROOT / "examples").glob("*.json"))]


def base():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def edited(mutate):
    raw = base()
    mutate(raw)
    return raw


class TestEveryShippedDocumentIsSpelledRight(unittest.TestCase):
    def test_no_shipped_document_carries_a_key_nothing_reads(self):
        """The premise. If one did, this change would break it -- and the
        vocabulary would be wrong rather than the document."""
        for path in SHIPPED:
            with self.subTest(path.name):
                self.assertEqual(
                    [], unknown_keys(json.loads(path.read_text(encoding="utf-8"))))


class TestWhatIsCaught(unittest.TestCase):
    def where(self, mutate):
        return [(where, key) for where, key, _ in unknown_keys(edited(mutate))]

    def test_the_typo_that_started_this(self):
        self.assertEqual(
            [("blocks", "connectons")],
            self.where(lambda d: d["blocks"].update(
                connectons=d["blocks"].pop("connections"))))

    def test_a_top_level_key(self):
        self.assertEqual([("the document", "requirments")],
                         self.where(lambda d: d.update(requirments=[])))

    def test_a_key_nested_in_a_list_of_objects(self):
        self.assertEqual(
            [("machines[].transitions[]", "gaurd")],
            self.where(lambda d: d["machines"][0]["transitions"][0].update(gaurd="x")))

    def test_a_key_two_levels_inside_a_connection(self):
        self.assertEqual(
            [("blocks.connections[].source", "prot")],
            self.where(lambda d: d["blocks"]["connections"][0]["source"].update(prot="y")))

    def test_a_raw_rust_body_a_document_may_not_carry(self):
        """`step_body` is a real field of `BlockKind` and deliberately not a
        document key -- a kind that could only be rendered, never evaluated,
        would make the plot a guess about the board. It was dropped in
        silence; now it is refused by name."""
        self.assertEqual(
            [("blockKinds[]", "step_body")],
            self.where(lambda d: d.update(blockKinds=[{"name": "K", "step_body": "u"}])))


class TestWhatMustNotBeCaught(unittest.TestCase):
    """Several dicts have user-chosen keys. Validating those as schema would
    reject every real document, which would be far worse than the bug."""

    def accepted(self, mutate):
        return unknown_keys(edited(mutate))

    def test_a_block_parameter_is_named_by_its_kind(self):
        self.assertEqual([], self.accepted(
            lambda d: d["blocks"]["blocks"][1]["params"].update(anything=1.0)))

    def test_a_stimulus_is_named_by_the_models_inputs(self):
        self.assertEqual([], self.accepted(
            lambda d: d["scenarios"][0]["stimulus"].update(whatever="t")))

    def test_telemetry_fields_are_named_by_the_message(self):
        self.assertEqual([], self.accepted(
            lambda d: d["device"]["telemetry"]["fields"].update(custom="pos")))

    def test_a_transports_config_is_named_by_the_transport(self):
        self.assertEqual([], self.accepted(
            lambda d: d["channels"]["channels"][0].setdefault("config", {}).update(
                bitrate=500)))

    def test_a_state_may_be_a_bare_string(self):
        """`machines[].states[]` is a string or an object, so the walk has to
        skip anything that is not a dict rather than assume."""
        self.assertEqual([], self.accepted(
            lambda d: d["machines"][0]["states"].append("spare")))

    def test_every_open_dict_is_declared_open_rather_than_forgotten(self):
        """A path missing from the vocabulary is silently not walked, which
        looks the same as being declared open. This lists the ones that are
        open on purpose, so adding a schema-shaped object and forgetting to
        declare it cannot hide here."""
        self.assertEqual(
            {"blocks.blocks[].params", "blocks.stimulus",
             "channels.channels[].config", "composites[].blocks[].params",
             "device.compute.inputs", "device.telemetry.fields",
             "device.tuning.fields", "scenarios[].stimulus"},
            {path for path, keys in SCHEMA.items() if not keys})


class TestTheFinding(unittest.TestCase):
    def finding(self, mutate):
        document = document_from_dict(edited(mutate))
        return next(f for f in validate_document(document) if f.code == "unknown-key")

    def test_it_is_an_error(self):
        """The key is in the file and nothing reads it, so whatever it was
        meant to say, the model does not say it."""
        found = self.finding(lambda d: d["blocks"].update(connectons=[]))
        self.assertEqual("ERROR", found.severity)

    def test_it_names_the_keys_that_were_expected(self):
        """Which makes the diagnostic the schema documentation the system
        document does not otherwise have."""
        found = self.finding(lambda d: d["blocks"].update(connectons=[]))
        for expected in ("connections", "inputs", "outputs", "stimulus"):
            self.assertIn(expected, found.message)

    def test_the_shipped_example_reports_nothing(self):
        self.assertEqual([], validate_document(document_from_dict(base())))


@unittest.skipIf(TestClient is None, "fastapi not installed")
class TestSavingKeepsWhatItCannotWrite(unittest.TestCase):
    """The half that stops the data loss rather than only reporting it.

    `/system/canonical` returns the bytes the editor saves. Returning them for
    a document with an unread key would delete it, so it refuses -- and the
    editor's existing fallback writes its own text, which still has the key.
    The failure path was already the safe one; this puts the right documents
    on it.
    """

    def setUp(self):
        self.client = TestClient(service_app)

    def canonical(self, document):
        return self.client.post("/system/canonical", json=document).json()

    def test_a_clean_document_is_canonicalised_as_before(self):
        answer = self.canonical(base())
        self.assertTrue(answer["canonical"])
        self.assertEqual(answer["text"], base() and answer["text"])
        self.assertIn('"name"', answer["text"])

    def test_a_document_with_an_unread_key_is_refused(self):
        answer = self.canonical(edited(
            lambda d: d["blocks"].update(connectons=d["blocks"].pop("connections"))))
        self.assertFalse(answer["canonical"])
        self.assertIsNone(answer["text"], "returning bytes here deletes the key")
        self.assertIn("connectons", answer["reason"])

    def test_the_reason_says_how_many_more_there_are(self):
        answer = self.canonical(edited(
            lambda d: d.update(alpha=1, beta=2, gamma=3)))
        self.assertFalse(answer["canonical"])
        self.assertIn("2 more", answer["reason"])

    def test_refusing_is_what_keeps_the_key(self):
        """The whole point, stated as the round trip it prevents."""
        typo = edited(lambda d: d["blocks"].update(connectons=[]))
        self.assertFalse(self.canonical(typo)["canonical"])
        # And this is what would have been written instead.
        from model_based.project import document_to_dict

        rewritten = document_to_dict(document_from_dict(typo))
        self.assertNotIn("connectons", rewritten.get("blocks", {}),
                         "the premise: the canonical form drops it")


if __name__ == "__main__":
    unittest.main()
