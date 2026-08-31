"""A block kind a document defines, taken all the way to silicon.

The stock catalogue is nine linear blocks, and a control engineer's first real
signal chain starts with something none of them can say: a thermistor curve, a
deadband, a rate limiter. The catalogue was already DATA whose arithmetic is an
expression rather than Rust, so the only thing missing was a place in the
document to put one -- but "the architecture allows it" is not a feature, and
the claim that has to be true is stronger than that.

The claim is that a kind somebody types is a first-class one: it schedules, it
simulates, it generates `no_std` Rust, and the Rust computes what the simulator
said it would. That last part is the only one that cannot be argued about, and
it is why this module compiles and runs the generated crate rather than reading
it. A block that simulated but generated wrong arithmetic would be worse than
no custom blocks at all -- it would be a plot that lies about a board.
"""

import json
import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.blocks import BUILTIN, kind_from_dict, kind_to_dict
from model_based.project import (
    document_from_dict,
    document_to_dict,
    generate_sources,
    validate_document,
    write_project,
)
from model_based.simulate import Scenario, run_scenario

CARGO = os.environ.get("CARGO") or shutil.which("cargo")
UNRESOLVED = "no matching package"

#: A deadband, a thermistor linearisation and a rate limiter: the three shapes
#: the stock catalogue cannot express -- a discontinuity, a transcendental
#: function, and a stateful limit. None of them needs a line of Rust.
KINDS = [
    {
        "name": "Deadband",
        "doc": "ignores u while it is small, so noise near zero does not drive",
        "inputs": ["u"], "outputs": ["y"], "params": ["width"],
        "step": "fabs(u) < width ? 0.0 : u",
    },
    {
        "name": "Steinhart",
        "doc": "NTC thermistor resistance to degrees C",
        "inputs": ["r"], "outputs": ["c"], "params": ["a", "b"],
        "step": "1.0 / (a + b * log(r)) - 273.15",
    },
    {
        "name": "RateLimit",
        "doc": "y follows u, moving at most `rate` per step",
        "inputs": ["u"], "outputs": ["y"], "params": ["rate", "initial"],
        "output": "prev",
        "updates": [{
            "field": "prev",
            "expr": "u > prev + rate ? prev + rate "
                    ": (u < prev - rate ? prev - rate : u)",
        }],
    },
]

DOCUMENT = {
    "name": "sensor_chain",
    "blockKinds": KINDS,
    "blocks": {
        "name": "sensor_chain",
        "inputs": ["r", "u"],
        "outputs": ["celsius", "drive"],
        "blocks": [
            {"id": "therm", "kind": "Steinhart",
             "params": {"a": 0.001129, "b": 0.0002341}},
            {"id": "band", "kind": "Deadband", "params": {"width": 0.5}},
            {"id": "slew", "kind": "RateLimit",
             "params": {"rate": 0.25, "initial": 0.4}},
        ],
        "connections": [
            {"source": {"port": "r"}, "target": {"block": "therm", "port": "r"}},
            {"source": {"block": "therm", "port": "c"},
             "target": {"port": "celsius"}},
            {"source": {"port": "u"}, "target": {"block": "band", "port": "u"}},
            {"source": {"block": "band", "port": "y"},
             "target": {"block": "slew", "port": "u"}},
            {"source": {"block": "slew", "port": "y"}, "target": {"port": "drive"}},
        ],
        "stimulus": {"r": "1000.0 + 8000.0 * t", "u": "sin(6.0 * t)"},
    },
}


def document():
    return document_from_dict(json.loads(json.dumps(DOCUMENT)))


def cargo(*args, cwd=None):
    return subprocess.run([CARGO, *args], capture_output=True, text=True,
                          timeout=600, cwd=cwd)


class TestTheDocumentForm(unittest.TestCase):
    def test_it_can_express_every_stock_kind(self):
        """Otherwise it is a crippled subset dressed up as an extension point.

        If the document form could not say what `Integrator` or
        `ZeroOrderHold` says, then a contributed block would be a second-class
        one and the honest description of this feature would be "some blocks".
        """
        for name, kind in BUILTIN.items():
            with self.subTest(name):
                stored = kind_to_dict(kind)
                self.assertEqual(stored, kind_to_dict(kind_from_dict(stored)))
                self.assertTrue(kind_from_dict(stored).symbolic)

    def test_a_kind_survives_a_round_trip_through_the_document(self):
        self.assertEqual(DOCUMENT["blockKinds"],
                         document_to_dict(document())["blockKinds"])

    def test_a_half_written_kind_is_a_finding_and_is_not_deleted(self):
        """The editor saves what somebody is typing.

        Raising on a malformed kind would make the document unloadable at the
        moment it is least convenient; dropping it would silently delete their
        work. It is a finding, and it is still there when they come back.
        """
        raw = dict(DOCUMENT)
        raw["blockKinds"] = [*KINDS, {"name": "Half", "inputs": ["u"],
                                      "outputs": ["y"], "step": "u +"}]
        doc = document_from_dict(json.loads(json.dumps(raw)))
        self.assertEqual([k.name for k in doc.kinds],
                         ["Deadband", "Steinhart", "RateLimit"])
        self.assertEqual(doc.malformed_kinds[0]["name"], "Half")
        self.assertIn({"name": "Half", "inputs": ["u"], "outputs": ["y"],
                       "step": "u +"}, document_to_dict(doc)["blockKinds"])
        codes = {f.code for f in validate_document(doc)}
        self.assertIn("bad-block-kind", codes)

    def test_a_kind_that_shadows_a_stock_one_is_an_error(self):
        """A diagram that looks like every other diagram, computing something
        else, is the worst thing this feature could do quietly."""
        raw = dict(DOCUMENT)
        raw["blockKinds"] = [*KINDS, {"name": "Gain", "inputs": ["u"],
                                      "outputs": ["y"], "step": "u"}]
        findings = validate_document(document_from_dict(json.loads(json.dumps(raw))))
        shadow = [f for f in findings if f.code == "shadows-stock-block"]
        self.assertEqual(len(shadow), 1, findings)
        self.assertIn("Gain", shadow[0].subject)

    def test_the_stock_catalogue_is_still_clean(self):
        self.assertEqual([], validate_document(document_from_dict({"name": "x"})))


class TestNamesInAKind(unittest.TestCase):
    def test_a_one_pole_filter_may_output_the_state_it_updates(self):
        """`y += a * (u - y)` is how everybody writes a one-pole filter.

        A body is an expression over inputs, parameters and state; the output
        is what it evaluates to, and output PORT names never enter that
        namespace. Counting them as a collision rejected the first filter
        anybody would write, which is how I found it -- by writing one.
        """
        lowpass = {"name": "Lowpass", "inputs": ["u"], "outputs": ["y"],
                   "params": ["a", "initial"], "output": "y",
                   "updates": [{"field": "y", "expr": "y + a * (u - y)"}]}
        doc = document_from_dict({"name": "f", "blockKinds": [lowpass]})
        self.assertEqual([], validate_document(doc))

    def test_an_input_that_collides_with_a_parameter_is_still_an_error(self):
        """The namespace that IS shared has to keep failing."""
        clash = {"name": "Bad", "inputs": ["k"], "outputs": ["y"],
                 "params": ["k"], "step": "k"}
        codes = {f.code for f in
                 validate_document(document_from_dict({"name": "f",
                                                       "blockKinds": [clash]}))}
        self.assertIn("block-kind-name-clash", codes)

    def test_the_ci_gate_resolves_the_documents_own_kinds(self):
        """`mbsys check` ran the graph against the stock nine.

        Every scenario came back "unknown kind", which reports as an
        unrunnable model rather than as a missing feature -- so a document
        that validated and generated could not be verified. Found by running
        the gate on the first model big enough to need a custom kind.
        """
        from model_based.checks import Check, Requirement, verify

        doc = document()
        doc.requirements = [Requirement("REQ-FINITE", "The drive is bounded.")]
        doc.checks = [Check(id="bounded", signal="drive", expect="fabs(x) <= 10.0",
                            verifies="REQ-FINITE")]
        doc.scenarios = [Scenario(id="s", stimulus=dict(doc.blocks.stimulus),
                                  steps=20, dt=0.05)]
        result = verify(doc.blocks, doc.scenarios, doc.checks,
                        known={"s"}, document=doc)
        self.assertEqual([], [f for f in result.findings if f.severity == "ERROR"],
                         [str(f) for f in result.findings])
        self.assertEqual(1, result.total)
        self.assertEqual([], result.failures)


class TestItSimulates(unittest.TestCase):
    def test_a_document_kind_runs_in_the_interpreter(self):
        doc = document()
        run = run_scenario(
            doc.blocks,
            Scenario(id="s", stimulus=dict(doc.blocks.stimulus), steps=40, dt=0.05),
            kinds=doc.catalogue(),
        )
        drive = run.series["drive"]
        # The rate limiter is stateful, so it starts at `initial` and can move
        # only `rate` per step. Both are properties of the kind as written --
        # and `initial` is non-zero here so that a generator which seeded the
        # state with zero would be caught rather than agreeing by luck.
        self.assertAlmostEqual(drive[0], 0.4, places=6)
        for before, after in zip(drive, drive[1:]):
            self.assertLessEqual(abs(after - before), 0.25 + 1e-6)
        # The deadband is what makes the drive sit at exactly zero while the
        # input is small, rather than merely near it.
        self.assertIn(0.0, drive[1:])
        celsius = run.series["celsius"]
        self.assertTrue(all(math.isfinite(c) for c in celsius), celsius)
        # A thermistor's resistance rises as it cools.
        self.assertLess(celsius[-1], celsius[0])


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestItReachesSilicon(unittest.TestCase):
    def test_the_generated_crate_declares_the_kind(self):
        blocks_rs = generate_sources(document())["src/blocks.rs"]
        for name in ("Deadband", "Steinhart", "RateLimit"):
            self.assertIn(f"pub struct {name}", blocks_rs)
        # The expression renderer, not a special case: `log` is `libm::logf`
        # and the crate is `no_std`, so nothing here reaches for `std`.
        self.assertIn("libm::logf", blocks_rs)
        self.assertNotIn("std::", blocks_rs)

    def test_rust_and_python_agree_step_for_step(self):
        """The claim that makes a custom block worth having.

        A kind that simulated one way and generated another would turn every
        plot into a guess about the board. The same forty steps are run by
        this package's interpreter and by the compiled crate, and compared.
        """
        doc = document()
        run = run_scenario(
            doc.blocks,
            Scenario(id="s", stimulus=dict(doc.blocks.stimulus), steps=40, dt=0.05),
            kinds=doc.catalogue(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(doc, tmp)
            (root / "src" / "main.rs").write_text(HARNESS, encoding="utf-8")
            (root / "Cargo.toml").write_text(
                (root / "Cargo.toml").read_text(encoding="utf-8").replace(
                    "[dependencies]", '[[bin]]\nname = "harness"\n'
                    'path = "src/main.rs"\n\n[dependencies]'),
                encoding="utf-8")
            proc = cargo("run", "--quiet", "--bin", "harness",
                         "--manifest-path", str(root / "Cargo.toml"))
            if UNRESOLVED in proc.stderr:
                self.skipTest("libm is not available to this machine")
            self.assertEqual(proc.returncode, 0, proc.stderr)

        rows = [line.split() for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(rows), 40, proc.stdout)
        for step, (celsius, drive) in enumerate(rows):
            with self.subTest(step=step):
                self.assertAlmostEqual(float(celsius), run.series["celsius"][step],
                                       delta=1e-3)
                self.assertAlmostEqual(float(drive), run.series["drive"][step],
                                       delta=1e-6)


#: Drives the generated model with the same stimulus the scenario states, and
#: prints what it computes. The crate is `no_std`; this harness is not.
HARNESS = """
use sensor_chain::blocks::Model;

fn main() {
    let mut model = Model::new();
    for step in 0..40 {
        let t = step as f32 * 0.05;
        let r = 1000.0 + 8000.0 * t;
        let u = libm::sinf(6.0 * t);
        let (celsius, drive) = model.step(r, u);
        println!("{:?} {:?}", celsius, drive);
    }
}
"""


if __name__ == "__main__":
    unittest.main()
