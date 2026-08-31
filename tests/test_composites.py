"""A subgraph used as a block.

`examples/attitude.json` is 71 blocks expressing about twenty distinct ones:
three hand-written copies of one PID and four copies of one mixing chain.
Every real Simulink model has subsystems in it, so a tool without them turns
somebody's three-hundred-block model into three hundred blocks rather than
into sixty -- and the honest test of that claim is not that composites exist,
it is that using them costs nothing.

`examples/attitude-composed.json` is the same controller written as eight
instances of two composites. The load-bearing test in this module is that the
two documents generate **byte-identical Rust**. If they did not, a composite
would be a second way to say something, and somebody would have to know which
one the firmware came from.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.composite import Composite, CompositeError, composite_from_dict, expand
from model_based.graph import BlockGraph, BlockInstance, Connection, Endpoint, schedule, resolve
from model_based.project import (
    document_from_dict,
    document_to_dict,
    generate_sources,
    validate_document,
    write_project,
)

ROOT = Path(__file__).resolve().parents[1]
FLAT = ROOT / "examples" / "attitude.json"
COMPOSED = ROOT / "examples" / "attitude-composed.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")
UNRESOLVED = "no matching package"


def load(path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def raw(path):
    return json.loads(path.read_text(encoding="utf-8"))


def wire(src, sport, dst, dport):
    return Connection(Endpoint(src, sport), Endpoint(dst, dport))


def pid():
    return composite_from_dict({
        "name": "Pid", "inputs": ["e"], "outputs": ["y"],
        "params": ["kp", "ki", "dt"],
        "blocks": [
            {"id": "p", "kind": "Gain", "params": {"k": "kp"}},
            {"id": "acc", "kind": "Integrator",
             "params": {"dt": "dt", "initial": 0.0}},
            {"id": "i", "kind": "Gain", "params": {"k": "ki"}},
            {"id": "sum", "kind": "Sum"},
        ],
        "connections": [
            {"source": {"port": "e"}, "target": {"block": "p", "port": "u"}},
            {"source": {"port": "e"}, "target": {"block": "acc", "port": "u"}},
            {"source": {"block": "acc", "port": "y"},
             "target": {"block": "i", "port": "u"}},
            {"source": {"block": "p", "port": "y"},
             "target": {"block": "sum", "port": "a"}},
            {"source": {"block": "i", "port": "y"},
             "target": {"block": "sum", "port": "b"}},
            {"source": {"block": "sum", "port": "y"}, "target": {"port": "y"}},
        ],
    })


def two_axes():
    return BlockGraph(
        name="two_axis", inputs=["roll_e", "pitch_e"],
        outputs=["roll_u", "pitch_u"],
        blocks=[BlockInstance("roll", "Pid", {"kp": 2.0, "ki": 0.5, "dt": 0.01}),
                BlockInstance("pitch", "Pid", {"kp": 3.0, "ki": 0.25, "dt": 0.01})],
        connections=[wire(None, "roll_e", "roll", "e"),
                     wire(None, "pitch_e", "pitch", "e"),
                     wire("roll", "y", None, "roll_u"),
                     wire("pitch", "y", None, "pitch_u")])


class TestExpansion(unittest.TestCase):
    def test_an_instance_becomes_its_contents(self):
        flat = expand(two_axes(), {"Pid": pid()})
        self.assertEqual(
            ["roll_p", "roll_acc", "roll_i", "roll_sum",
             "pitch_p", "pitch_acc", "pitch_i", "pitch_sum"],
            [b.id for b in flat.blocks])

    def test_two_instances_are_independent(self):
        """Not two names for one thing. Each copy carries its own state and
        its own parameters, which is the entire point of instantiating one
        twice rather than wiring it twice."""
        by_id = {b.id: b for b in expand(two_axes(), {"Pid": pid()}).blocks}
        self.assertEqual(2.0, by_id["roll_p"].params["k"])
        self.assertEqual(3.0, by_id["pitch_p"].params["k"])
        self.assertIsNot(by_id["roll_acc"], by_id["pitch_acc"])

    def test_a_parameter_may_be_an_expression_over_the_instances_own(self):
        """A derivative gain is `-kd / dt`, and computing it by hand for every
        instance is how a composite stops being worth having."""
        composite = composite_from_dict({
            "name": "D", "inputs": ["u"], "outputs": ["y"], "params": ["kd", "dt"],
            "blocks": [{"id": "g", "kind": "Gain", "params": {"k": "-kd / dt"}}],
            "connections": [
                {"source": {"port": "u"}, "target": {"block": "g", "port": "u"}},
                {"source": {"block": "g", "port": "y"}, "target": {"port": "y"}}],
        })
        graph = BlockGraph(
            name="d", inputs=["u"], outputs=["y"],
            blocks=[BlockInstance("d", "D", {"kd": 0.004, "dt": 0.002})],
            connections=[wire(None, "u", "d", "u"), wire("d", "y", None, "y")])
        flat = expand(graph, {"D": composite})
        self.assertAlmostEqual(-2.0, flat.blocks[0].params["k"])

    def test_an_input_may_feed_several_blocks_inside(self):
        """`e` drives both the proportional and the integral path, so one wire
        into the instance has to become two."""
        flat = expand(two_axes(), {"Pid": pid()})
        fed = sorted(c.target.block for c in flat.connections
                     if c.source.block is None and c.source.port == "roll_e")
        self.assertEqual(["roll_acc", "roll_p"], fed)

    def test_a_composite_may_contain_a_composite(self):
        inner = pid()
        outer = composite_from_dict({
            "name": "Cascade", "inputs": ["e"], "outputs": ["y"], "params": ["k"],
            "blocks": [
                {"id": "in", "kind": "Pid",
                 "params": {"kp": "k", "ki": 0.1, "dt": 0.01}},
                {"id": "trim", "kind": "Gain", "params": {"k": 0.5}}],
            "connections": [
                {"source": {"port": "e"}, "target": {"block": "in", "port": "e"}},
                {"source": {"block": "in", "port": "y"},
                 "target": {"block": "trim", "port": "u"}},
                {"source": {"block": "trim", "port": "y"}, "target": {"port": "y"}}],
        })
        graph = BlockGraph(
            name="c", inputs=["e"], outputs=["y"],
            blocks=[BlockInstance("c", "Cascade", {"k": 4.0})],
            connections=[wire(None, "e", "c", "e"), wire("c", "y", None, "y")])
        flat = expand(graph, {"Pid": inner, "Cascade": outer})
        self.assertEqual(["c_in_p", "c_in_acc", "c_in_i", "c_in_sum", "c_trim"],
                         [b.id for b in flat.blocks])
        self.assertEqual(4.0, {b.id: b for b in flat.blocks}["c_in_p"].params["k"])
        # And it still schedules, which is the only thing that proves the
        # boundary rewiring joined up.
        order = schedule(flat, resolve(flat, __import__(
            "model_based.blocks", fromlist=["catalogue"]).catalogue()))
        self.assertEqual(len(order), len(flat.blocks))

    def test_a_composite_containing_itself_is_refused(self):
        loop = composite_from_dict({
            "name": "Loop", "inputs": ["u"], "outputs": ["y"], "params": [],
            "blocks": [{"id": "again", "kind": "Loop", "params": {}}],
            "connections": [
                {"source": {"port": "u"}, "target": {"block": "again", "port": "u"}},
                {"source": {"block": "again", "port": "y"}, "target": {"port": "y"}}],
        })
        graph = BlockGraph(
            name="l", inputs=["u"], outputs=["y"],
            blocks=[BlockInstance("l", "Loop", {})],
            connections=[wire(None, "u", "l", "u"), wire("l", "y", None, "y")])
        with self.assertRaises(CompositeError) as caught:
            expand(graph, {"Loop": loop})
        self.assertIn("no finite expansion", str(caught.exception))

    def test_a_missing_parameter_is_named(self):
        graph = BlockGraph(
            name="p", inputs=["roll_e", "pitch_e"], outputs=["roll_u", "pitch_u"],
            blocks=[BlockInstance("roll", "Pid", {"kp": 1.0})],
            connections=[])
        with self.assertRaises(CompositeError) as caught:
            expand(graph, {"Pid": pid()})
        self.assertIn("dt", str(caught.exception))
        self.assertIn("ki", str(caught.exception))


class TestTheSameControllerBothWays(unittest.TestCase):
    """Eight instances against seventy-one hand-written blocks."""

    def test_the_premise(self):
        self.assertEqual(71, len(raw(FLAT)["blocks"]["blocks"]))
        self.assertEqual(8, len(raw(COMPOSED)["blocks"]["blocks"]))
        self.assertEqual(2, len(raw(COMPOSED)["composites"]))

    def test_it_expands_to_exactly_the_flat_graph(self):
        flat, composed = load(FLAT), load(COMPOSED)
        self.assertEqual(len(flat.blocks.blocks), len(composed.blocks.blocks))
        self.assertEqual({b.id for b in flat.blocks.blocks},
                         {b.id for b in composed.blocks.blocks})

    def test_it_generates_byte_identical_rust(self):
        """The load-bearing one.

        A composite that produced slightly different firmware would be a
        second way to say the same thing, and somebody would have to know
        which one their board was running.
        """
        flat, composed = generate_sources(load(FLAT)), generate_sources(load(COMPOSED))
        self.assertEqual(sorted(flat), sorted(composed))
        for name in sorted(flat):
            with self.subTest(name):
                self.assertEqual(flat[name], composed[name])

    def test_it_validates_clean_and_round_trips(self):
        composed = load(COMPOSED)
        self.assertEqual([], validate_document(composed))
        self.assertEqual(raw(COMPOSED), document_to_dict(composed))

    def test_the_document_keeps_what_was_written(self):
        """`blocks` is the expanded graph, because two dozen consumers read it
        and a sweep is how the last extension point ended up half-wired. What
        was authored survives in `source_blocks`, for saving."""
        composed = load(COMPOSED)
        self.assertEqual(71, len(composed.blocks.blocks))
        self.assertEqual(8, len(composed.source_blocks.blocks))
        self.assertEqual(["RateAxis", "MotorMix"],
                         [c.name for c in composed.composites])


class TestWhenItCannotExpand(unittest.TestCase):
    def broken(self, mutate):
        document = raw(COMPOSED)
        mutate(document)
        return document_from_dict(document)

    def test_a_bad_parameter_expression_is_one_finding_not_a_cascade(self):
        """When expansion fails, `blocks` is the graph as written, so every
        check below it would report the composite as an unknown block kind and
        bury the one message that explains why."""
        document = self.broken(
            lambda d: d["composites"][0]["blocks"][3]["params"].update(k="nope * 2"))
        codes = [f.code for f in validate_document(document)]
        self.assertEqual(["bad-composite", "blocks-unchecked"], sorted(codes))
        self.assertIsNotNone(document.composite_error)

    def test_it_does_not_raise_at_load(self):
        """The editor saves what somebody is halfway through writing."""
        document = self.broken(
            lambda d: d["composites"][0]["blocks"][3]["params"].update(k="nope * 2"))
        self.assertIsNotNone(document.blocks, "still loadable")
        self.assertEqual(raw(COMPOSED)["composites"][0]["name"],
                         document_to_dict(document)["composites"][0]["name"],
                         "and still saveable, without losing the composite")

    def test_an_output_nothing_drives_is_an_error(self):
        document = self.broken(lambda d: d["composites"][1]["outputs"].append("spare"))
        codes = {f.code for f in validate_document(document)}
        self.assertIn("composite-output-undriven", codes)

    def test_a_composite_named_like_a_block_kind_is_an_error(self):
        document = self.broken(lambda d: d["composites"][0].update(name="Gain"))
        codes = {f.code for f in validate_document(document)}
        self.assertIn("composite-shadows-kind", codes)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestItStillCompiles(unittest.TestCase):
    def test_the_composed_crate_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(load(COMPOSED), tmp)
            proc = subprocess.run(
                [CARGO, "build", "--release",
                 "--manifest-path", str(root / "Cargo.toml")],
                capture_output=True, text=True, timeout=600)
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(0, proc.returncode, proc.stderr)


if __name__ == "__main__":
    unittest.main()
