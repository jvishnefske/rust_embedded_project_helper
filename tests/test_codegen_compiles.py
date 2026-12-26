"""The real oracle: generated projects must actually COMPILE.

A generator whose only test is string comparison proves nothing -- a wrong
arity, a bad float literal or a malformed block body all pass a golden test and
fail at `cargo build`. These cases run the real compiler, and skip cleanly when
one is not on PATH so the suite still runs anywhere.
"""

import os
import shutil
import struct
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
        first = generate_lib_rs(graph, catalogue())
        second = generate_lib_rs(graph, catalogue())
        self.assertEqual(first, second)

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


def mixed_graph() -> BlockGraph:
    """Feedback, state, saturation and two divided rates in one graph."""
    return BlockGraph(
        name="mixed", inputs=["sp", "meas"], outputs=["cmd"],
        blocks=[
            BlockInstance("err", "Sub"),
            BlockInstance("kp", "Gain", {"k": 0.3}),
            BlockInstance("integ", "Integrator", {"dt": 0.1, "initial": 0.0}),
            BlockInstance("ki", "Gain", {"k": 0.05}),
            BlockInstance("slow", "Gain", {"k": 1.0}, rate_hz=10),
            BlockInstance("hold", "ZeroOrderHold", {"initial": 0.0}, rate_hz=50),
            BlockInstance("sum", "Sum"),
            BlockInstance("sat", "Saturate", {"lo": -2.0, "hi": 2.0}),
        ],
        connections=[
            conn(None, "sp", "err", "a"), conn(None, "meas", "err", "b"),
            conn("err", "y", "kp", "u"), conn("err", "y", "integ", "u"),
            conn("integ", "y", "ki", "u"), conn("ki", "y", "slow", "u"),
            conn("slow", "y", "hold", "u"), conn("kp", "y", "sum", "a"),
            conn("hold", "y", "sum", "b"), conn("sum", "y", "sat", "u"),
            conn("sat", "y", None, "cmd"),
        ],
    )


class TestBlocksArePredictable(unittest.TestCase):
    """A control law can now be predicted, not only compiled.

    While a block's arithmetic was a Rust string, nothing could say in advance
    what a graph would compute -- so a control law generated into firmware
    could not be checked against the model the way a state machine could. The
    catalogue now states its arithmetic as expressions, and the SAME expression
    is rendered into Rust and evaluated here.
    """

    def test_every_builtin_states_its_arithmetic_symbolically(self):
        for name, kind in catalogue().items():
            with self.subTest(name):
                self.assertTrue(kind.symbolic,
                                f"{name} is raw Rust and cannot be predicted")

    def test_a_graph_of_raw_rust_blocks_refuses_to_be_evaluated(self):
        """The escape hatch still exists, and says what it costs."""
        from model_based.blocks import BlockKind, Port
        from model_based.graph import BlockRun, GraphError, resolve

        opaque = BlockKind(name="Opaque", inputs=(Port("u"),), outputs=(Port("y"),),
                           step_body="u * 2.0")
        graph = BlockGraph(name="o", inputs=["x"], outputs=["y"],
                           blocks=[BlockInstance("b", "Opaque")],
                           connections=[conn(None, "x", "b", "u"),
                                        conn("b", "y", None, "y")])
        kinds = resolve(graph, {"Opaque": opaque})
        with self.assertRaises(GraphError) as caught:
            BlockRun(graph, kinds)
        self.assertIn("raw Rust", str(caught.exception))

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_the_interpreter_and_the_generated_rust_agree_bit_for_bit(self):
        """Compared on f32 bit patterns, not on printed decimals.

        A prediction that is nearly right is worse than none: it would let a
        real divergence hide inside a rounding difference.
        """
        from model_based.graph import BlockRun, resolve

        graph = mixed_graph()
        harness = '''
use mixed::Model;
#[test]
fn print_trace() {
    let mut m = Model::new();
    for i in 0..30 {
        let sp = if i < 15 { 1.0 } else { -0.5 };
        println!("BITS {:08x}", m.step(sp, 0.0).to_bits());
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(graph, catalogue(), tmp)
            (root / "tests").mkdir()
            (root / "tests" / "trace.rs").write_text(harness, encoding="utf-8")
            proc = subprocess.run([CARGO, "test", "--offline", "--", "--nocapture"],
                                  cwd=root, capture_output=True, text=True, timeout=600)
            self.assertEqual(proc.returncode, 0, proc.stdout[-2000:] + proc.stderr[-2000:])
        rust = [line.split()[1] for line in proc.stdout.splitlines()
                if line.startswith("BITS ")]
        self.assertEqual(len(rust), 30, proc.stdout[-500:])

        run = BlockRun(graph, resolve(graph, catalogue()))

        def f32_bits(value: float) -> str:
            return f"{struct.unpack('<I', struct.pack('<f', value))[0]:08x}"

        predicted = [
            f32_bits(run.step(sp=(1.0 if i < 15 else -0.5), meas=0.0)["cmd"])
            for i in range(30)
        ]
        self.assertEqual(predicted, rust)


class TestTheTraceIsTheFirmwaresArithmetic(unittest.TestCase):
    """The claim the scope rests on.

    A simulation that agrees with the generated code only approximately is one
    you stop trusting exactly when it matters -- which is why "the model and
    the code disagree" is a sentence embedded engineers say about the tools
    they already have. Here the trace is produced by the same interpreter used
    as the hardware oracle, so the two are compared on `f32` bit patterns.
    Printed decimals would hide a divergence inside a rounding difference, and
    a nearly-right prediction is worse than none.

    The stimulus is chosen so the controller never saturates. The first
    version of this used a unit step, and the output sat on the saturation
    limit for most of the run -- where `f32` and `f64` accumulation agree
    exactly, so the comparison proved nothing and would have passed with the
    precision handling removed. `test_the_stimulus_is_one_where_precision_
    shows` below is what keeps that from creeping back.
    """

    #: Small enough that the PI output stays well inside +/-1, long enough for
    #: single-precision accumulation in the integrator to pull away from
    #: double. Verified by the case below, not assumed.
    STIMULUS = "t < 0.05 ? 0.0 : 0.02"
    STEPS, DT = 300, 0.01

    def drive(self):
        from model_based.expr import evaluate_source

        return [
            (float(evaluate_source(self.STIMULUS, {"t": i * self.DT},
                                   precision="single")), 0.0)
            for i in range(self.STEPS)
        ]

    def test_the_stimulus_is_one_where_precision_shows(self):
        """Guarding the guard: an inert stimulus makes the next case a no-op.

        If the trace ever stops depending on being evaluated at the target's
        precision -- because it saturates, or settles, or is too short -- then
        comparing bit patterns against the compiled crate stops being evidence
        of anything, while still passing.
        """
        from model_based import expr
        from model_based.graph import BlockRun, resolve

        def trace(precision):
            real = expr.evaluate
            expr.evaluate = (
                lambda node, env=None, *, precision=None, _p=precision, _r=real:
                _r(node, env, precision=_p))
            try:
                graph = pi_controller()
                run = BlockRun(graph, resolve(graph, catalogue()))
                seen = []
                for value, measured in self.drive():
                    run.step(setpoint=value, measured=measured)
                    seen.append(run.last["sat"])
                return seen
            finally:
                expr.evaluate = real

        def bits(value):
            return struct.unpack("<I", struct.pack("<f", value))[0]

        single, double = trace("single"), trace("double")
        differ = sum(1 for a, b in zip(single, double) if bits(a) != bits(b))
        self.assertGreater(differ, self.STEPS // 4,
                           "f32 and f64 agree on this stimulus, so comparing "
                           "bit patterns against the crate proves nothing")
        self.assertLess(max(single), 0.9, "saturated: the limit hides the arithmetic")

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_every_step_of_the_trace_matches_the_compiled_crate(self):
        from model_based.simulate import run

        drive = self.drive()
        literals = ", ".join(
            f"(f32::from_bits({struct.unpack('<I', struct.pack('<f', a))[0]}u32), "
            f"f32::from_bits({struct.unpack('<I', struct.pack('<f', b))[0]}u32))"
            for a, b in drive)
        harness = f'''
use pi_controller::Model;
#[test]
fn print_trace() {{
    let drive: [(f32, f32); {self.STEPS}] = [{literals}];
    let mut model = Model::new();
    for (sp, meas) in drive {{
        println!("BITS {{:08x}}", model.step(sp, meas).to_bits());
    }}
}}
'''
        graph = pi_controller()
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(graph, catalogue(), tmp)
            (root / "tests").mkdir()
            (root / "tests" / "trace.rs").write_text(harness, encoding="utf-8")
            proc = subprocess.run([CARGO, "test", "--offline", "--", "--nocapture"],
                                  cwd=root, capture_output=True, text=True, timeout=600)
            self.assertEqual(proc.returncode, 0,
                             proc.stdout[-2000:] + proc.stderr[-2000:])
        rust = [line.split()[1] for line in proc.stdout.splitlines()
                if line.startswith("BITS ")]
        self.assertEqual(len(rust), self.STEPS, proc.stdout[-500:])

        trace = run(graph, {"setpoint": self.STIMULUS, "measured": "0.0"},
                    steps=self.STEPS, dt=self.DT)

        def bits(value: float) -> str:
            return f"{struct.unpack('<I', struct.pack('<f', value))[0]:08x}"

        self.assertEqual([bits(v) for v in trace.series["sat"]], rust)

        # And it has to be a response, not a flat line matching dead code on
        # both sides.
        self.assertEqual(trace.series["sat"][0], 0.0)
        self.assertGreater(max(trace.series["integ"]), 0.0,
                           "the integrator never moved; this proves nothing")


class TestTheEscapeHatchIsBackedByTheCompiler(unittest.TestCase):
    """A raw-Rust block body, and what happens when it is wrong.

    A kind's arithmetic is normally an expression, which this project can
    parse and therefore predict. `step_body` is the escape hatch for
    arithmetic the expression language cannot say -- and it is a Rust string
    that nothing in Python type-checks.

    The claim the README makes about that is that the compile step is the
    oracle: a malformed body fails with a real rustc diagnostic attached to
    the model that caused it, rather than at run time or not at all. Until
    now the README named this test and the test did not exist.
    """

    def broken(self):
        from model_based.blocks import BlockKind, Port

        kind = BlockKind(
            name="Bodged",
            inputs=(Port("u"),),
            outputs=(Port("y"),),
            # Valid Rust syntax naming something that is not in scope, which
            # is the ordinary way a hand-written body goes wrong.
            step_body="u * not_a_parameter",
        )
        graph = BlockGraph(
            name="bodged", inputs=["u"], outputs=["y"],
            blocks=[BlockInstance("b", "Bodged", {}, None)],
            connections=[
                Connection(Endpoint(None, "u"), Endpoint("b", "u")),
                Connection(Endpoint("b", "y"), Endpoint(None, "y")),
            ])
        return graph, catalogue({"Bodged": kind})

    def test_a_bad_body_is_generated_without_complaint(self):
        """The premise: Python cannot see the problem, by design."""
        graph, kinds = self.broken()
        self.assertIn("not_a_parameter", generate_lib_rs(graph, kinds))

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_and_the_compiler_names_it(self):
        graph, kinds = self.broken()
        with tempfile.TemporaryDirectory() as tmp:
            root = write_project(graph, kinds, tmp)
            proc = subprocess.run(
                [CARGO, "build", "--release", "--offline",
                 "--manifest-path", str(root / "Cargo.toml")],
                capture_output=True, text=True, timeout=300,
            )
        self.assertNotEqual(0, proc.returncode, "a bodged body compiled")
        self.assertIn("E0425", proc.stderr, proc.stderr[-2000:])
        # And it names the thing the model got wrong, not a generated
        # intermediate, which is what makes the diagnostic worth surfacing.
        self.assertIn("not_a_parameter", proc.stderr)
