"""The tool, at the size a real model is.

Everything else in this suite runs on six blocks. A diagram fixture in the
browser tests already went to seventy, and it found real layout bugs -- but it
is a synthetic graph with no requirements, no checks, no scenarios and no
custom kinds, so it exercised the picture and nothing else. The document had
never been that big.

`examples/attitude.json` is a three-axis rate controller with mixing: 71
blocks, 102 connections, two block kinds it defines itself, four rate loops,
five requirements and eight checks over three scenarios. Writing it found
three bugs in an afternoon -- a validation rule that rejected the first filter
anybody writes, a CI gate that could not resolve a document's own kinds, and a
review that printed sixty-three lines of propagation for a one-line change.
None of them could be seen at six blocks.

So it is checked in, and this module keeps it working.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from model_based.checks import verify
from model_based.project import (
    _verified_machine,
    document_from_dict,
    generate_sources,
    validate_document,
    write_project,
)

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "examples" / "attitude.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")
UNRESOLVED = "no matching package"


def document():
    return document_from_dict(json.loads(MODEL.read_text(encoding="utf-8")))


class TestThePremise(unittest.TestCase):
    def test_it_is_actually_big(self):
        """A regression guard that quietly shrank would guard nothing."""
        doc = document()
        self.assertGreater(len(doc.blocks.blocks), 60)
        self.assertGreater(len(doc.blocks.connections), 90)
        self.assertGreaterEqual(len(doc.kinds), 2, "it defines its own kinds")
        self.assertGreaterEqual(len(doc.checks), 8)
        self.assertGreaterEqual(len(doc.scenarios), 3)


class TestItHoldsUp(unittest.TestCase):
    def test_it_validates_clean(self):
        findings = validate_document(document())
        self.assertEqual([], findings, [f"{f.code}: {f.message}" for f in findings])

    def test_every_requirement_is_met_under_every_scenario(self):
        """The CI gate, on a model the size a gate would run on."""
        doc = document()
        result = verify(doc.blocks, doc.scenarios, doc.checks,
                        known={s.id for s in doc.scenarios},
                        machine=_verified_machine(doc),
                        period=doc.control_period(), document=doc)
        errors = [f for f in result.findings if f.severity == "ERROR"]
        self.assertEqual([], errors, [f"{f.subject}: {f.message}" for f in errors])
        self.assertEqual([], result.failures)
        self.assertGreaterEqual(result.total, 18,
                                "every check, under every scenario it applies to")

    def test_the_schedule_is_one_line_per_block_phase(self):
        """Seventy blocks with four feedback paths still order deterministically."""
        from model_based.graph import resolve, schedule, step_order

        doc = document()
        kinds = resolve(doc.blocks, doc.catalogue())
        order = schedule(doc.blocks, kinds)
        self.assertEqual(len(order), len(doc.blocks.blocks))
        stateful = sum(1 for b in doc.blocks.blocks if kinds[b.id].stateful)
        # A stateful block is emitted twice: read at the top, written at the
        # bottom. That is what lets the four filter loops close.
        self.assertEqual(len(step_order(doc.blocks, kinds)),
                         len(order) + stateful)
        self.assertGreater(stateful, 5, "the premise: it has state in it")


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestItStillReachesSilicon(unittest.TestCase):
    def test_it_compiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(document(), tmp)
            proc = subprocess.run(
                [CARGO, "build", "--release",
                 "--manifest-path", str(root / "Cargo.toml")],
                capture_output=True, text=True, timeout=600)
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(0, proc.returncode, proc.stderr)

    def test_the_generated_step_is_one_function_over_the_whole_graph(self):
        """No dyn, no registry, no allocation, at seventy blocks either."""
        blocks_rs = generate_sources(document())["src/blocks.rs"]
        self.assertNotIn("dyn ", blocks_rs)
        self.assertNotIn("Box<", blocks_rs)
        self.assertNotIn("Vec<", blocks_rs)
        self.assertIn("pub struct Lowpass", blocks_rs)
        self.assertIn("pub struct Deadband", blocks_rs)


class TestTheReviewStaysReadable(unittest.TestCase):
    def test_one_changed_gain_does_not_print_the_whole_diagram(self):
        """The failure this size exists to catch.

        Every signal downstream of a gain moves. On six blocks that is three
        lines; here it is sixty-three, all saying the same thing, and a report
        nobody finishes reading is a report nobody reads. Only what leaves the
        model is named, and the rest is a count.
        """
        from model_based.review import render, review

        before = json.loads(MODEL.read_text(encoding="utf-8"))
        after = json.loads(MODEL.read_text(encoding="utf-8"))
        for block in after["blocks"]["blocks"]:
            if block["id"] == "roll_p":
                block["params"]["k"] = 0.18

        result = review(document_from_dict(before), document_from_dict(after))
        self.assertGreater(len(result.signals), 40, "the premise: it propagates")
        named = {s.signal for s in result.reportable}
        self.assertTrue(named <= set(document().blocks.outputs),
                        f"only outputs should be named, got {named}")

        text = render(result)
        # The invariant is the RATIO, not a line count: 150-odd signals move
        # and only the handful that leave the model are named. The absolute
        # number grew when this model gained ten scenarios, which is the
        # report doing its job across more runs rather than getting worse.
        self.assertLess(len(text.splitlines()), 40, text)
        self.assertLess(len(text.splitlines()), len(result.signals) // 3, text)
        self.assertIn("internal signal(s) downstream", text)
        self.assertIn("roll_p].params.k", text)

    def test_a_retune_of_that_size_is_not_a_regression(self):
        """It is the most ordinary edit there is, and the settled-demand
        envelopes are a tolerance band for exactly this reason. A check that
        goes red when somebody retunes by a tenth is a check they turn off."""
        from model_based.review import review

        before = json.loads(MODEL.read_text(encoding="utf-8"))
        after = json.loads(MODEL.read_text(encoding="utf-8"))
        for block in after["blocks"]["blocks"]:
            if block["id"] == "roll_p":
                block["params"]["k"] = 0.18
        result = review(document_from_dict(before), document_from_dict(after))
        self.assertTrue(result.ok, [v.check for v in result.regressions])

    def test_it_names_the_output_that_nothing_judges(self):
        """An output that moves and that no check watches is the hole a
        reviewer has to decide about, and it is invisible in a green build.

        This model no longer has such a hole -- every output is judged in
        every scenario now -- so the hole is CONSTRUCTED, which is the
        stronger test anyway: it does not depend on an example staying
        incomplete.
        """
        from model_based.review import review

        before = json.loads(MODEL.read_text(encoding="utf-8"))
        # Narrow every check that watches the roll demand down to one
        # scenario, so under the rest it escapes unjudged. A signal counts as
        # watched if any check's CONDITION reads it, not only if it is the
        # check's own signal -- the mixer checks name `roll_demand` inside
        # their expressions -- so both have to be narrowed.
        for check in before["checks"]:
            if (check["signal"] == "roll_demand"
                    or "roll_demand" in check["expect"]):
                check["scenarios"] = ["roll-step"]
        after = json.loads(json.dumps(before))
        for block in after["blocks"]["blocks"]:
            if block["id"] == "roll_p":
                block["params"]["k"] = 0.18

        result = review(document_from_dict(before), document_from_dict(after))
        self.assertTrue(result.ok, "nothing broke; this is a coverage warning")
        holes = {(s.scenario, s.signal) for s in result.unwatched}
        self.assertTrue(holes, "the constructed hole was not reported")
        self.assertEqual({"roll_demand"}, {signal for _, signal in holes})
        self.assertNotIn("roll-step", {scenario for scenario, _ in holes},
                         "the one scenario it is still checked in")


if __name__ == "__main__":
    unittest.main()
