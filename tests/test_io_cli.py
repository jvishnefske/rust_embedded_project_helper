"""Pins the document round-trip and the CLI's exit-code contract."""

import contextlib
import io as _io
import json
import tempfile
import unittest
from pathlib import Path

from model_based.cli import main
from model_based.io import OutsideRootError, dumps, load, loads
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


class TestLoadIsConfined(unittest.TestCase):
    """`load` reads only below its root: the path comes from a command line."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        top = Path(self._tmp.name).resolve()
        self.root = top / "models"
        self.root.mkdir()
        (self.root / "nested").mkdir()
        (self.root / "nested" / "good.json").write_text(DOC, encoding="utf-8")
        self.outside = top / "outside.json"
        self.outside.write_text(DOC, encoding="utf-8")

    def test_a_relative_path_inside_the_root_loads(self):
        model, reqs = load("nested/good.json", root=self.root)
        self.assertEqual([e.id for e in model.elements], ["c1", "t1"])
        self.assertEqual([r.id for r in reqs.requirements], ["R1"])

    def test_an_absolute_path_inside_the_root_loads(self):
        model, _ = load(self.root / "nested" / "good.json", root=self.root)
        self.assertEqual(len(model), 2)

    def test_dot_dot_out_of_the_root_is_refused(self):
        with self.assertRaises(OutsideRootError):
            load("../outside.json", root=self.root)
        with self.assertRaises(OutsideRootError):
            load("nested/../../outside.json", root=self.root)

    def test_an_absolute_path_outside_the_root_is_refused(self):
        with self.assertRaises(OutsideRootError):
            load(self.outside, root=self.root)

    def test_a_sibling_sharing_the_prefix_is_outside(self):
        sibling = self.root.parent / (self.root.name + "-evil")
        sibling.mkdir()
        (sibling / "x.json").write_text(DOC, encoding="utf-8")
        with self.assertRaises(OutsideRootError):
            load(sibling / "x.json", root=self.root)

    def test_a_symlink_pointing_out_of_the_root_is_refused(self):
        link = self.root / "link.json"
        try:
            link.symlink_to(self.outside)
        except OSError as exc:  # pragma: no cover - platforms without symlinks
            self.skipTest(f"cannot create a symlink here: {exc}")
        with self.assertRaises(OutsideRootError):
            load("link.json", root=self.root)

    def test_the_refusal_is_a_value_error(self):
        # What the CLI catches, so it exits 2 with a message, not a traceback.
        self.assertTrue(issubclass(OutsideRootError, ValueError))

    def test_the_default_root_is_the_current_directory(self):
        with contextlib.chdir(self.root):
            model, _ = load("nested/good.json")
            self.assertEqual(len(model), 2)
            with self.assertRaises(OutsideRootError):
                load(self.outside)


class TestCli(unittest.TestCase):
    def test_a_document_outside_the_current_directory_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            inside = tmp / "work"
            inside.mkdir()
            outside = tmp / "elsewhere.json"
            outside.write_text(DOC, encoding="utf-8")
            err = _io.StringIO()
            with contextlib.chdir(inside), contextlib.redirect_stderr(err), \
                    contextlib.redirect_stdout(_io.StringIO()):
                self.assertEqual(main(["../elsewhere.json"]), 2)
                self.assertEqual(main([str(outside)]), 2)
            self.assertIn("outside", err.getvalue())

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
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
