"""One document, one crate -- including the equations half.

The checks worth having here are the ones about the SEAM: that findings from
three validators arrive in one deterministically ordered list with their
section attached, that a dependency appears only when the model needs it, and
that generation refuses a document with errors rather than emitting Rust that
will fail later with a diagnostic pointing at generated code.
"""

import json
import unittest
from pathlib import Path

from model_based.equations import Equation, validate_equations
from model_based.project import (
    SystemDocument,
    document_from_dict,
    document_to_dict,
    generate_cargo_toml,
    generate_sources,
    needs_libm,
    validate_document,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-system.json"


def example() -> SystemDocument:
    return document_from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


def codes(findings) -> list[str]:
    return [f.code for f in findings]


class TestEquations(unittest.TestCase):
    def test_an_equation_cannot_shadow_a_builtin(self):
        findings = validate_equations([Equation("sqrt", "x * 2")])
        self.assertIn("shadows-builtin", codes(findings))

    def test_declared_inputs_are_the_signature(self):
        equation = Equation("f", "a + b", inputs=("b", "a"))
        self.assertEqual(equation.parameters(), ["b", "a"])

    def test_a_variable_outside_the_declared_inputs_is_an_error(self):
        findings = validate_equations([Equation("f", "a + b", inputs=("a",))])
        self.assertIn("undeclared-input", codes(findings))

    def test_a_literal_zero_divisor(self):
        """The one arithmetic mistake visible without knowing any input."""
        self.assertIn("division-by-zero", codes(validate_equations([Equation("f", "x / 0")])))

    def test_a_boolean_equation_generates_a_boolean_function(self):
        self.assertEqual(Equation("f", "x < 1").returns(), "bool")


class TestDocument(unittest.TestCase):
    def test_the_example_has_no_errors(self):
        """The document the editor opens with must be a working example."""
        errors = [f for f in validate_document(example()) if f.severity == "ERROR"]
        self.assertEqual(errors, [])

    def test_findings_carry_the_section_that_can_fix_them(self):
        document = example()
        document.equations.append(Equation("bad", "x / 0"))
        subjects = [f.subject for f in validate_document(document) if f.code == "division-by-zero"]
        self.assertEqual(subjects, ["equations:bad"])

    def test_findings_are_deterministically_ordered(self):
        document = example()
        self.assertEqual([str(f) for f in validate_document(document)],
                         [str(f) for f in validate_document(document)])

    def test_json_survives_a_round_trip(self):
        document = example()
        self.assertEqual(document_to_dict(document_from_dict(document_to_dict(document))),
                         document_to_dict(document))

    def test_two_machines_of_one_name_would_generate_one_module(self):
        document = example()
        document.machines.append(document.machines[0])
        self.assertIn("duplicate-machine", codes(validate_document(document)))


class TestGeneration(unittest.TestCase):
    def test_the_crate_declares_a_module_per_section(self):
        sources = generate_sources(example())
        lib = sources["src/lib.rs"]
        self.assertIn("#![no_std]", lib)
        for module in ("equations", "channels", "hatch"):
            self.assertIn(f"pub mod {module};", lib)
            self.assertIn(f"src/{module}.rs", sources)

    def test_only_the_crate_root_carries_no_std(self):
        """`#![no_std]` is an inner attribute: legal at a root, nowhere else."""
        sources = generate_sources(example())
        for name, text in sources.items():
            if name != "src/lib.rs":
                self.assertNotIn("#![no_std]", text)

    def test_libm_appears_only_when_the_model_calls_for_it(self):
        with_math = example()
        self.assertTrue(needs_libm(with_math))
        self.assertIn("libm", generate_cargo_toml(with_math))

        plain = SystemDocument(name="plain", equations=[Equation("f", "a * 2 + b")])
        self.assertFalse(needs_libm(plain))
        self.assertNotIn("libm", generate_cargo_toml(plain))

    def test_a_guard_that_calls_sqrt_pulls_in_libm(self):
        """The dependency follows the guards too, not only the equations."""
        from model_based.statemachine import Transition

        document = example()
        document.equations = []
        self.assertFalse(needs_libm(document))
        document.machines[0].transitions.append(
            Transition("closed", "tick", "closed", guard="sqrt(pos) > 1")
        )
        self.assertTrue(needs_libm(document))

    def test_generation_refuses_a_document_with_errors(self):
        document = example()
        document.equations.append(Equation("broken", "x / 0"))
        with self.assertRaises(ValueError) as caught:
            generate_sources(document)
        self.assertIn("division-by-zero", str(caught.exception))

    def test_warnings_do_not_block_generation(self):
        """A model under design normally has warnings; blocking on them would
        make the generator something people stop running."""
        document = example()
        self.assertTrue(any(f.severity == "WARNING" for f in validate_document(document)))
        self.assertIn("src/lib.rs", generate_sources(document))

    def test_output_is_deterministic(self):
        self.assertEqual(generate_sources(example()), generate_sources(example()))

    def test_the_generated_crate_has_no_dynamic_dispatch(self):
        for name, text in generate_sources(example()).items():
            if name.endswith(".rs"):
                self.assertNotIn("dyn ", text, name)
                self.assertNotIn("alloc::", text, name)


if __name__ == "__main__":
    unittest.main()
