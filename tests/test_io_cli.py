"""Pins the document round-trip and the CLI's exit-code contract."""

import contextlib
import io as _io
import json
import tempfile
import unittest
from pathlib import Path

from model_based.cli import main
from model_based.io import dumps, loads
from model_based.requirements import TraceKind

DOC = json.dumps(
    {
        "elements": [
            {"id": "c1", "kind": "component", "name": "Sensor"},
            {"id": "t1", "kind": "test"},
        ],
        "relations": [{"source": "c1", "kind": "flows_to", "target": "t1"}],
        "requirements": [{"id": "R1", "text": "The system shall sense."}],
        "traces": [
            {"source": "c1", "kind": "satisfies", "requirement": "R1"},
            {"source": "t1", "kind": "verifies", "requirement": "R1"},
        ],
    }
)


class TestIo(unittest.TestCase):
    def test_round_trip_is_structurally_stable(self):
        model, reqs = loads(DOC)
        again_model, again_reqs = loads(dumps(model, reqs))

        self.assertEqual(
            [e.id for e in again_model.elements], [e.id for e in model.elements]
        )
        self.assertEqual(
            [r.target for r in again_model.relations],
            [r.target for r in model.relations],
        )
        self.assertEqual(
            [r.id for r in again_reqs.requirements], [r.id for r in reqs.requirements]
        )
        self.assertEqual(
            [t.requirement for t in again_reqs.traces],
            [t.requirement for t in reqs.traces],
        )
        self.assertIs(again_reqs.traces[0].kind, TraceKind.SATISFIES)


class TestCli(unittest.TestCase):
    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            good = tmp / "good.json"
            good.write_text(DOC, encoding="utf-8")

            warned = tmp / "warn.json"
            warned.write_text(
                json.dumps({"requirements": [{"id": "R9", "text": "unbuilt"}]}),
                encoding="utf-8",
            )

            out = _io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(main([str(good)]), 0)
                # A warning alone must not fail by default -- an incomplete
                # model is the normal state -- but --strict exists for a gate
                # that wants it to.
                self.assertEqual(main([str(warned)]), 0)
                self.assertEqual(main([str(warned), "--strict"]), 1)
                # An unreadable document is distinguishable from a failing one.
                self.assertEqual(main([str(tmp / "missing.json")]), 2)


if __name__ == "__main__":
    unittest.main()
