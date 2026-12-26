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


def incomplete() -> SystemDocument:
    """The example, plus a state nothing reaches.

    A model under design normally has warnings, and this is the smallest true
    one. Borrowing the shipped example's own warnings for that -- as this used
    to -- coupled tests of the generator to whether the example happened to be
    tidy, and quietly meant nobody could clean it up.
    """
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    raw["machines"][0]["states"].append({"name": "orphan"})
    return document_from_dict(raw)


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
        first = [str(f) for f in validate_document(document)]
        second = [str(f) for f in validate_document(document)]
        self.assertEqual(first, second)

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
        """`#![no_std]` is an inner attribute: legal at a root, nowhere else.

        Rust modules only -- the generated README says the crate is `no_std`
        in prose, which is not a declaration of anything.
        """
        sources = generate_sources(example())
        for name, text in sources.items():
            if name.endswith(".rs") and name != "src/lib.rs":
                self.assertNotIn("#![no_std]", text)

    def test_libm_appears_only_when_the_model_calls_for_it(self):
        with_math = example()
        self.assertTrue(needs_libm(with_math))
        self.assertIn("libm", generate_cargo_toml(with_math))

        plain = SystemDocument(name="plain", equations=[Equation("f", "a * 2 + b")])
        self.assertFalse(needs_libm(plain))
        self.assertNotIn("libm", generate_cargo_toml(plain))

    def test_a_guard_that_calls_sqrt_pulls_in_libm(self):
        """The dependency follows the guards too, not only the equations.

        Built here rather than by stripping the worked example: that example
        grew a `fabs` in an action, so its baseline stopped being "no maths"
        and the test started asserting the opposite of what it says.
        """
        from model_based.statemachine import (
            Event,
            State,
            StateMachine,
            Transition,
            Variable,
        )

        machine = StateMachine(
            name="plain", initial="idle",
            states=[State("idle")], events=[Event("tick")],
            variables=[Variable("pos", 1.0)],
            transitions=[Transition("idle", "tick", "idle", internal=True,
                                    actions=("pos = pos + 1.0",))],
        )
        document = SystemDocument(name="plain", machines=[machine])
        self.assertFalse(needs_libm(document))

        machine.transitions.append(
            Transition("idle", "tick", "idle", guard="sqrt(pos) > 1")
        )
        self.assertTrue(needs_libm(document))

    def test_an_action_that_calls_a_maths_function_pulls_in_libm(self):
        """The worked example does exactly this, in the guard that watches the
        control law, so it is worth pinning rather than noticing later."""
        self.assertTrue(needs_libm(example()))
        self.assertIn("fabs", json.dumps(document_to_dict(example())),
                      "the example no longer exercises this path")

    def test_generation_refuses_a_document_with_errors(self):
        document = example()
        document.equations.append(Equation("broken", "x / 0"))
        with self.assertRaises(ValueError) as caught:
            generate_sources(document)
        self.assertIn("division-by-zero", str(caught.exception))

    def test_warnings_do_not_block_generation(self):
        """A model under design normally has warnings; blocking on them would
        make the generator something people stop running."""
        document = incomplete()
        self.assertTrue(any(f.severity == "WARNING"
                            for f in validate_document(document)))
        self.assertIn("src/lib.rs", generate_sources(document))

    def test_the_shipped_example_has_nothing_to_warn_about(self):
        """The other half of the same claim: warnings do not block, and the
        model this project shows people first does not have any."""
        self.assertEqual([], validate_document(example()))

    def test_an_algebraic_loop_is_a_finding_and_not_a_crash(self):
        """The panel that exists to report loops used to die on them.

        A function-level `from model_based.graph import GraphError` made the
        name local to `validate_document`, so the `except (BlockError,
        GraphError)` forty lines above it raised UnboundLocalError instead of
        catching -- and a graph with a loop, which is what a model looks like
        for the second between unplugging one wire and plugging in the next,
        was a 500 from the validator.
        """
        raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        wires = raw["blocks"]["connections"]
        raw["blocks"]["connections"] = [
            c for c in wires
            if not (c["target"].get("block") == "err" and c["target"]["port"] == "b")
        ] + [{"source": {"block": "sat", "port": "y"},
              "target": {"block": "err", "port": "b"}}]

        findings = validate_document(document_from_dict(raw))
        loops = [f for f in findings if "algebraic loop" in f.message]
        self.assertEqual(1, len(loops), findings)
        self.assertEqual("ERROR", loops[0].severity)

    def test_output_is_deterministic(self):
        first, second = generate_sources(example()), generate_sources(example())
        self.assertEqual(first, second)

    def test_the_generated_crate_has_no_dynamic_dispatch(self):
        for name, text in generate_sources(example()).items():
            if name.endswith(".rs"):
                self.assertNotIn("dyn ", text, name)
                self.assertNotIn("alloc::", text, name)


if __name__ == "__main__":
    unittest.main()


class TestDocumentWithBlocks(unittest.TestCase):
    """A document carrying a block diagram as well as the rest.

    This class exists because it did not, and a reference to an undefined name
    in the block branch of `validate_document` therefore shipped: every test
    document had no `blocks` section, so the branch was never taken.
    """

    def document(self):
        path = Path(__file__).resolve().parents[1] / "example-model.json"
        document = example()
        document.blocks = document_from_dict(
            {"blocks": json.loads(path.read_text(encoding="utf-8"))}
        ).blocks
        return document

    def test_a_document_with_blocks_validates(self):
        findings = validate_document(self.document())
        self.assertEqual([f for f in findings if f.severity == "ERROR"], [])

    def test_the_block_diagram_becomes_its_own_module(self):
        sources = generate_sources(self.document())
        self.assertIn("src/blocks.rs", sources)
        self.assertIn("pub mod blocks;", sources["src/lib.rs"])

    def test_a_rate_contradiction_in_the_blocks_is_reported(self):
        document = self.document()
        from model_based.graph import BlockInstance

        document.blocks.blocks[1] = BlockInstance("kp", "Gain", {"k": 2.5}, rate_hz=100)
        document.blocks.blocks[3] = BlockInstance("ki", "Gain", {"k": 0.4}, rate_hz=10)
        codes = [f.code for f in validate_document(document)]
        self.assertIn("rate-mismatch", codes)
