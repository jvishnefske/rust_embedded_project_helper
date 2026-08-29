"""Pins the model's storage-time refusals.

These are refusals rather than findings on purpose: a duplicate id makes load
order significant, and a dangling relation endpoint makes every traversal
through it wrong. Both would be invisible in a findings list nobody reads.
"""

import unittest

from model_based.model import Element, Model, ModelError


class TestModel(unittest.TestCase):
    def test_duplicate_id_is_refused_not_overwritten(self):
        model = Model()
        model.add(Element("c1", "component", "Sensor"))
        with self.assertRaisesRegex(ModelError, "duplicate element id"):
            model.add(Element("c1", "component", "Other"))
        self.assertEqual(model.get("c1").name, "Sensor")

    def test_relation_endpoints_must_exist(self):
        model = Model()
        model.add(Element("c1", "component"))
        with self.assertRaisesRegex(ModelError, "unknown element 'c2'"):
            model.relate("c1", "flows_to", "c2")
        self.assertEqual(model.relations, ())

    def test_element_requires_id_and_kind(self):
        with self.assertRaises(ModelError):
            Element("", "component")
        with self.assertRaises(ModelError):
            Element("c1", "")

    def test_queries_are_insertion_ordered_and_filterable(self):
        model = Model()
        model.add(Element("a", "component"))
        model.add(Element("b", "interface"))
        model.add(Element("c", "component"))
        model.relate("a", "contains", "b")
        model.relate("a", "flows_to", "c")

        self.assertEqual([e.id for e in model.elements], ["a", "b", "c"])
        self.assertEqual([e.id for e in model.of_kind("component")], ["a", "c"])
        self.assertEqual([r.target for r in model.outgoing("a")], ["b", "c"])
        self.assertEqual([r.target for r in model.outgoing("a", "contains")], ["b"])
        self.assertEqual([r.source for r in model.incoming("c")], ["a"])


if __name__ == "__main__":
    unittest.main()
