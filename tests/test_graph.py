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
