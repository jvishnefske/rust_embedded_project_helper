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


if __name__ == "__main__":
    unittest.main()
