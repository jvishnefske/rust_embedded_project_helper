"""Pins what validation reports, and -- as much -- what it does NOT.

The load-bearing case is `test_parent_is_covered_by_its_children`: a parent
requirement with satisfied children must NOT be reported unsatisfied. Getting
that wrong makes every hierarchical model noisy, and noisy reports get muted.
"""

import unittest

from model_based.model import Element, Model
from model_based.requirements import Requirement, RequirementSet, TraceKind
from model_based.validate import validate


def codes(findings):
    return {(f.severity, f.code, f.subject) for f in findings}


class TestValidate(unittest.TestCase):
    def test_clean_model_has_no_findings(self):
        model = Model()
        model.add(Element("c1", "component"))
        model.add(Element("t1", "test"))
        reqs = RequirementSet()
        reqs.add(Requirement("R1", "The system shall do the thing."))
        reqs.trace("c1", TraceKind.SATISFIES, "R1")
        reqs.trace("t1", TraceKind.VERIFIES, "R1")

        self.assertEqual(validate(model, reqs), [])

    def test_unsatisfied_and_unverified_are_warnings_not_errors(self):
        reqs = RequirementSet()
        reqs.add(Requirement("R1", "Nobody built this."))
        findings = validate(Model(), reqs)

        self.assertEqual(
            codes(findings),
            {("WARNING", "unsatisfied", "R1"), ("WARNING", "unverified", "R1")},
        )
        # A model under design is normally incomplete; incompleteness must not
        # read as breakage.
        self.assertTrue(all(f.severity == "WARNING" for f in findings))

    def test_parent_is_covered_by_its_children(self):
        model = Model()
        model.add(Element("c1", "component"))
        model.add(Element("t1", "test"))
        reqs = RequirementSet()
        reqs.add(Requirement("R1", "High level."))
        reqs.add(Requirement("R1.1", "Specific.", parent="R1"))
        reqs.trace("c1", TraceKind.SATISFIES, "R1.1")
        reqs.trace("t1", TraceKind.VERIFIES, "R1.1")

        self.assertNotIn("R1", {f.subject for f in validate(model, reqs)})

    def test_trace_from_unknown_element_is_an_error(self):
        reqs = RequirementSet()
        reqs.add(Requirement("R1", "Something."))
        reqs.trace("ghost", TraceKind.SATISFIES, "R1")

        self.assertIn(
            ("ERROR", "dangling-trace", "ghost"), codes(validate(Model(), reqs))
        )

    def test_untraced_element_is_reported(self):
        model = Model()
        model.add(Element("orphan", "component"))
        self.assertIn(
            ("WARNING", "untraced-element", "orphan"),
            codes(validate(model, RequirementSet())),
        )

    def test_unknown_parent_is_an_error(self):
        reqs = RequirementSet()
        reqs.add(Requirement("R1", "Child of nothing.", parent="R0"))
        self.assertIn(
            ("ERROR", "unknown-parent", "R1"), codes(validate(Model(), reqs))
        )

    def test_findings_are_deterministically_ordered(self):
        model = Model()
        for name in ("z", "a", "m"):
            model.add(Element(name, "component"))
        reqs = RequirementSet()
        reqs.add(Requirement("R2", "two"))
        reqs.add(Requirement("R1", "one"))

        first = [str(f) for f in validate(model, reqs)]
        second = [str(f) for f in validate(model, reqs)]
        self.assertEqual(first, second)
        # ERRORs sort ahead of WARNINGs so a report reads top-down.
        severities = [f.severity for f in validate(model, reqs)]
        self.assertEqual(
            severities, sorted(severities, key=lambda s: 0 if s == "ERROR" else 1)
        )


if __name__ == "__main__":
    unittest.main()
