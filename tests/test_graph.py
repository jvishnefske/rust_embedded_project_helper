"""Pins the scheduler, and above all what it REFUSES.

The algebraic-loop case is the one that matters. A cycle of direct-feedthrough
blocks has no evaluation order at all, and a scheduler that picks one anyway
produces a plausible, wrong answer -- the worst failure mode a modelling tool
has, because nothing downstream can detect it.
"""

import unittest

from model_based.blocks import BlockError, catalogue
from model_based.graph import (
    BlockGraph,
    BlockInstance,
    Connection,
    Endpoint,
    GraphError,
    resolve,
    schedule,
)


def conn(sb, sp, tb, tp):
    return Connection(Endpoint(sb, sp), Endpoint(tb, tp))


def chain() -> BlockGraph:
    """in_x -> gain -> sum(_, in_x) -> out_y"""
    return BlockGraph(
        inputs=["x"],
        outputs=["y"],
        blocks=[
            BlockInstance("gain", "Gain", {"k": 2.0}),
            BlockInstance("sum", "Sum"),
        ],
        connections=[
            conn(None, "x", "gain", "u"),
            conn("gain", "y", "sum", "a"),
            conn(None, "x", "sum", "b"),
            conn("sum", "y", None, "y"),
        ],
    )


class TestSchedule(unittest.TestCase):
    def test_topological_order(self):
        graph = chain()
        kinds = resolve(graph, catalogue())
        self.assertEqual(schedule(graph, kinds), ["gain", "sum"])

    def test_order_is_independent_of_declaration_order(self):
        graph = chain()
        graph.blocks.reverse()  # sum declared before gain
        kinds = resolve(graph, catalogue())
        self.assertEqual(schedule(graph, kinds), ["gain", "sum"])

    def test_algebraic_loop_is_refused_with_the_cycle_named(self):
        graph = BlockGraph(
            inputs=["x"],
            outputs=["y"],
            blocks=[
                BlockInstance("a", "Gain", {"k": 1.0}),
                BlockInstance("b", "Gain", {"k": 1.0}),
            ],
            connections=[
                conn("a", "y", "b", "u"),
                conn("b", "y", "a", "u"),
                conn("b", "y", None, "y"),
            ],
        )
        kinds = resolve(graph, catalogue())
        with self.assertRaisesRegex(GraphError, "algebraic loop"):
            schedule(graph, kinds)

    def test_a_stateful_block_breaks_the_loop(self):
        """The same cycle, with a UnitDelay in it, schedules fine.

        This is the whole reason direct feedthrough is modelled: the delay's
        output is last step's value, so the edge into it is not an ordering
        constraint.
        """
        graph = BlockGraph(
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
        kinds = resolve(graph, catalogue())
        self.assertEqual(set(schedule(graph, kinds)), {"sum", "d"})


class TestResolve(unittest.TestCase):
    def test_unknown_kind_lists_what_is_known(self):
        graph = BlockGraph(blocks=[BlockInstance("b", "Nonexistent")], outputs=[])
        with self.assertRaisesRegex(BlockError, "unknown kind 'Nonexistent'.*Gain"):
            resolve(graph, catalogue())

    def test_missing_parameter_is_named(self):
        graph = BlockGraph(blocks=[BlockInstance("g", "Gain")])
        with self.assertRaisesRegex(GraphError, "missing parameter"):
            resolve(graph, catalogue())

    def test_double_driven_input_is_refused(self):
        graph = BlockGraph(
            inputs=["x"],
            outputs=["y"],
            blocks=[BlockInstance("g", "Gain", {"k": 1.0}), BlockInstance("c", "Constant", {"value": 1.0})],
            connections=[
                conn(None, "x", "g", "u"),
                conn("c", "y", "g", "u"),
                conn("g", "y", None, "y"),
            ],
        )
        with self.assertRaisesRegex(GraphError, "driven twice"):
            resolve(graph, catalogue())

    def test_unconnected_input_is_refused(self):
        graph = BlockGraph(
            outputs=["y"],
            blocks=[BlockInstance("g", "Gain", {"k": 1.0})],
            connections=[conn("g", "y", None, "y")],
        )
        with self.assertRaisesRegex(GraphError, "not connected"):
            resolve(graph, catalogue())


if __name__ == "__main__":
    unittest.main()


class TestRates(unittest.TestCase):
    """A block diagram here is single-rate, and that has to be said out loud.

    The generated `step()` runs every block once per call. Wiring a fast signal
    and a slow one into the same block is therefore meaningless -- one operand
    is stale -- and it is also perfectly well-formed as a graph: it resolves,
    it schedules, it compiles, and it produces numbers. Numbers get believed,
    so this is the one class of error worth refusing rather than reporting.
    """

    def build(self, fast=100, slow=10):
        from model_based.graph import BlockInstance

        def conn(sb, sp, tb, tp):
            return Connection(Endpoint(sb, sp), Endpoint(tb, tp))

        return BlockGraph(
            name="mixed", inputs=["fast", "slow"], outputs=["y"],
            blocks=[
                BlockInstance("sensor", "Gain", {"k": 1.0}, rate_hz=fast),
                BlockInstance("setpoint", "Gain", {"k": 1.0}, rate_hz=slow),
                BlockInstance("err", "Sub"),
            ],
            connections=[
                conn(None, "fast", "sensor", "u"), conn(None, "slow", "setpoint", "u"),
                conn("sensor", "y", "err", "a"), conn("setpoint", "y", "err", "b"),
                conn("err", "y", None, "y"),
            ],
        )

    def rates_of(self, graph):
        from model_based.blocks import catalogue
        from model_based.graph import rates, resolve

        return rates(graph, resolve(graph, catalogue()))

    def test_a_rate_propagates_to_whatever_it_drives(self):
        resolved, findings = self.rates_of(self.build(fast=50, slow=50))
        self.assertEqual(resolved["err"], 50)
        self.assertEqual([f.code for f in findings], [])

    def test_inputs_at_different_rates_are_an_error(self):
        _resolved, findings = self.rates_of(self.build())
        codes = [f.code for f in findings]
        self.assertIn("rate-mismatch", codes)

    def test_the_error_names_both_rates_and_both_paths(self):
        """A report that says 'rates disagree' sends someone back to the model
        to work out which two."""
        _resolved, findings = self.rates_of(self.build())
        message = next(f.message for f in findings if f.code == "rate-mismatch")
        self.assertIn("10 Hz", message)
        self.assertIn("100 Hz", message)
        self.assertIn("sensor -> a", message)
        self.assertIn("setpoint -> b", message)

    def test_a_block_cannot_declare_a_rate_it_is_not_driven_at(self):
        from model_based.graph import BlockInstance

        graph = self.build(fast=100, slow=100)
        graph.blocks[2] = BlockInstance("err", "Sub", {}, rate_hz=25)
        _resolved, findings = self.rates_of(graph)
        self.assertIn("rate-conflict", [f.code for f in findings])

    def test_a_model_that_says_nothing_about_rate_is_not_an_error(self):
        """Most models do not, and silence is not a contradiction."""
        graph = self.build(fast=None, slow=None)
        resolved, findings = self.rates_of(graph)
        self.assertEqual(findings, [])
        self.assertIsNone(resolved["err"])

    def test_generation_refuses_a_contradicted_rate(self):
        """Refused rather than reported: the alternative is plausible output."""
        from model_based.blocks import catalogue
        from model_based.codegen import generate_lib_rs

        with self.assertRaises(GraphError) as caught:
            generate_lib_rs(self.build(), catalogue())
        self.assertIn("stale", str(caught.exception))

    def test_a_single_rate_model_still_generates(self):
        from model_based.blocks import catalogue
        from model_based.codegen import generate_lib_rs

        self.assertIn("pub fn step", generate_lib_rs(self.build(fast=20, slow=20), catalogue()))
