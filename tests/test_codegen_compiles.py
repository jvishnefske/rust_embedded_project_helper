"""The real oracle: generated projects must actually COMPILE.

A generator whose only test is string comparison proves nothing -- a wrong
arity, a bad float literal or a malformed block body all pass a golden test and
fail at `cargo build`. These cases run the real compiler, and skip cleanly when
one is not on PATH so the suite still runs anywhere.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

from model_based.blocks import catalogue
from model_based.codegen import generate_lib_rs, write_project
from model_based.graph import BlockGraph, BlockInstance, Connection, Endpoint

CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def conn(sb, sp, tb, tp):
    return Connection(Endpoint(sb, sp), Endpoint(tb, tp))


def pi_controller() -> BlockGraph:
    return BlockGraph(
        name="pi_controller",
        inputs=["setpoint", "measured"],
        outputs=["command"],
        blocks=[
            BlockInstance("err", "Sub"),
            BlockInstance("kp", "Gain", {"k": 2.5}),
            BlockInstance("integ", "Integrator", {"dt": 0.01, "initial": 0.0}),
            BlockInstance("ki", "Gain", {"k": 0.4}),
            BlockInstance("sum", "Sum"),
            BlockInstance("sat", "Saturate", {"lo": -1.0, "hi": 1.0}),
        ],
        connections=[
            conn(None, "setpoint", "err", "a"),
            conn(None, "measured", "err", "b"),
            conn("err", "y", "kp", "u"),
            conn("err", "y", "integ", "u"),
            conn("integ", "y", "ki", "u"),
            conn("kp", "y", "sum", "a"),
            conn("ki", "y", "sum", "b"),
            conn("sum", "y", "sat", "u"),
            conn("sat", "y", None, "command"),
        ],
    )


class TestCodegen(unittest.TestCase):
    def test_output_is_deterministic(self):
        graph = pi_controller()
        self.assertEqual(
            generate_lib_rs(graph, catalogue()), generate_lib_rs(graph, catalogue())
        )

    def test_stateful_output_is_hoisted_and_update_sunk(self):
        """The delay's value is read first and written last.

        Any other order silently changes the semantics from "last step's value"
        to "this step's", which is a wrong answer no compiler can catch.
        """
        src = generate_lib_rs(pi_controller(), catalogue())
        read = src.index("self.b_integ.output()")
        write = src.index("self.b_integ.update(")
        step = src.index("pub fn step(&mut self, in_setpoint")
        self.assertLess(step, read)
        self.assertLess(read, src.index("self.b_err.step("))
        self.assertLess(src.index("self.b_sat.step("), write)

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_generated_project_compiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(pi_controller(), catalogue(), tmp)
            proc = subprocess.run(
                [CARGO, "build", "--release", "--offline",
                 "--manifest-path", str(root / "Cargo.toml")],
                capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_feedback_loop_with_delay_compiles(self):
        graph = BlockGraph(
            name="accumulator",
            inputs=["x"],
            outputs=["y"],
            blocks=[
                BlockInstance("sum", "Sum"),
                BlockInstance("d", "UnitDelay", {"initial": 0.0}),
            ],
            connections=[
                conn(None, "x", "sum", "a"),
                conn("d", "y", "sum", "b"),
                conn("sum", "y", "d", "u"),
                conn("sum", "y", None, "y"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(graph, catalogue(), tmp)
            proc = subprocess.run(
                [CARGO, "build", "--release", "--offline",
                 "--manifest-path", str(root / "Cargo.toml")],
                capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)



def multi_rate() -> BlockGraph:
    """A 10 Hz setpoint and a 100 Hz sensor, crossed by an explicit hold."""
    from model_based.graph import BlockInstance

    return BlockGraph(
        name="multi_rate", inputs=["fast", "slow"], outputs=["y"],
        blocks=[
            BlockInstance("sensor", "Gain", {"k": 1.0}, rate_hz=100),
            BlockInstance("setpoint", "Gain", {"k": 2.0}, rate_hz=10),
            BlockInstance("cross", "ZeroOrderHold", {"initial": 0.0}, rate_hz=100),
            BlockInstance("err", "Sub"),
        ],
        connections=[
            conn(None, "fast", "sensor", "u"), conn(None, "slow", "setpoint", "u"),
            conn("setpoint", "y", "cross", "u"),
            conn("sensor", "y", "err", "a"), conn("cross", "y", "err", "b"),
            conn("err", "y", None, "y"),
        ],
    )


class TestMultiRate(unittest.TestCase):
    """One clock, blocks divided down from it, and held values between runs."""

    def test_a_slow_block_is_divided_from_the_base_clock(self):
        source = generate_lib_rs(multi_rate(), catalogue())
        self.assertIn("if self.tick % 10 == 0 {", source)
        self.assertIn("h_setpoint: f32", source)
        self.assertIn("self.tick = self.tick.wrapping_add(1);", source)

    def test_a_single_rate_model_gains_no_clock(self):
        """Models that say nothing about rate must generate exactly as before."""
        source = generate_lib_rs(pi_controller(), catalogue())
        self.assertNotIn("tick", source)

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_the_multi_rate_schedule_holds_the_slow_signal(self):
        """The behaviour, not the text.

        The slow branch must update on ticks 0, 10, 20 and hold in between. A
        generator that divided the wrong thing -- or nothing -- still compiles
        and still returns numbers, so this runs it.
        """
        harness = '''
use multi_rate::Model;

#[test]
fn the_slow_branch_holds_between_its_ticks() {
    let mut model = Model::new();
    // sensor = fast * 1, setpoint = slow * 2, out = sensor - held(setpoint).
    // The hold is one tick behind, so tick 0 sees the initial 0.0.
    let mut seen = Vec::new();
    for tick in 0..25 {
        let slow = if tick < 10 { 1.0 } else { 5.0 };
        seen.push(model.step(0.0, slow));
    }
    // Ticks 1..=10 see setpoint sampled at tick 0 (slow=1.0 -> 2.0).
    assert_eq!(seen[1], -2.0, "held value from the first sample");
    assert_eq!(seen[9], -2.0, "still held just before the next run");
    // setpoint runs again at tick 10, where slow has become 5.0 -> 10.0,
    // and the hold makes it visible from tick 11.
    assert_eq!(seen[11], -10.0, "the second sample, once held");
    assert_eq!(seen[19], -10.0, "held until the third run");
}

#[test]
fn the_fast_branch_runs_every_tick() {
    let mut model = Model::new();
    let first = model.step(1.0, 0.0);
    let second = model.step(7.0, 0.0);
    assert_eq!(first, 1.0);
    assert_eq!(second, 7.0, "the fast path is not divided");
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(multi_rate(), catalogue(), tmp)
            (root / "tests").mkdir()
            (root / "tests" / "rates.rs").write_text(harness, encoding="utf-8")
            proc = subprocess.run([CARGO, "test", "--offline"], cwd=root,
                                  capture_output=True, text=True, timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

if __name__ == "__main__":
    unittest.main()
