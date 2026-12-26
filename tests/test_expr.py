"""The equation language: what it accepts, what it refuses, and why.

The refusals matter more than the acceptances here. `^` and `%` both parse in
C and in Python and mean DIFFERENT THINGS in the two, so an expression
language that accepts them cannot claim to be language-agnostic -- it just
picks a side silently. Each of those has a test asserting the parser names the
portable spelling instead.
"""

import math
import unittest

from model_based import expr
from model_based.render import all_renderings, to_c, to_python, to_rust


class TestParsing(unittest.TestCase):
    def test_precedence_and_associativity(self):
        self.assertEqual(to_c("1 + 2 * 3"), "1.0 + 2.0 * 3.0")
        self.assertEqual(to_c("(1 + 2) * 3"), "(1.0 + 2.0) * 3.0")
        # Left-associative: the right operand needs parentheses at EQUAL
        # precedence, or `a - (b - c)` silently becomes `a - b - c`.
        self.assertEqual(to_c("a - (b - c)"), "a - (b - c)")
        self.assertEqual(to_c("a - b - c"), "a - b - c")

    def test_unary_minus_binds_tighter_than_multiplication(self):
        self.assertEqual(to_c("-a * b"), "-a * b")
        self.assertEqual(expr.evaluate_source("-a * b", {"a": 2, "b": 3}), -6)

    def test_caret_is_refused_with_the_portable_spelling(self):
        """`^` is xor in both languages and exponentiation in neither."""
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("x ^ 2")
        self.assertIn("pow(x, y)", str(caught.exception))

    def test_percent_is_refused_because_the_two_languages_disagree(self):
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("x % 3")
        self.assertIn("fmod", str(caught.exception))

    def test_python_only_syntax_is_refused(self):
        for source in ("2 ** x", "x // 2"):
            with self.assertRaises(expr.ExprError):
                expr.parse(source)

    def test_unknown_function_suggests_a_near_miss(self):
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("sqrtt(2)")
        self.assertIn("sqrt", str(caught.exception))

    def test_arity_is_checked_at_parse_time(self):
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("sin(1, 2)")
        self.assertIn("1 argument", str(caught.exception))

    def test_error_carries_a_character_position(self):
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("1 + $")
        self.assertEqual(caught.exception.position, 4)

    def test_variables_are_in_first_appearance_order(self):
        """The signature follows this, so a reordering would be breaking."""
        self.assertEqual(expr.variables(expr.parse("b + a * b + c")), ["b", "a", "c"])


class TestTypes(unittest.TestCase):
    def test_comparison_is_boolean_and_arithmetic_is_not(self):
        self.assertEqual(expr.typecheck(expr.parse("a < b"), ["a", "b"]), "bool")
        self.assertEqual(expr.typecheck(expr.parse("a + b"), ["a", "b"]), "float")

    def test_a_number_is_not_a_condition(self):
        with self.assertRaises(expr.ExprError):
            expr.typecheck(expr.parse("a && 1"), ["a"])

    def test_conditional_branches_must_agree(self):
        with self.assertRaises(expr.ExprError):
            expr.typecheck(expr.parse("a < 1 ? 2 : b > 3"), ["a", "b"])

    def test_unknown_variable_is_reported_against_the_known_set(self):
        with self.assertRaises(expr.ExprError) as caught:
            expr.typecheck(expr.parse("pos + velocity"), ["pos"])
        self.assertIn("velocity", str(caught.exception))


class TestSemantics(unittest.TestCase):
    """The interpreter is the reference; the renderings are checked against it."""

    CASES = [
        ("a - (b - c)", {"a": 1, "b": 2, "c": 3}),
        ("a / b / c", {"a": 100, "b": 5, "c": 2}),
        ("-pow(a, 2) * pi", {"a": 3}),
        ("fmod(a, b)", {"a": -7, "b": 3}),
        ("hypot(a, b) < c", {"a": 3, "b": 4, "c": 6}),
        ("!(a < b) && c > 0", {"a": 5, "b": 2, "c": 1}),
        ("a < 0 ? -sqrt(-a) : sqrt(a)", {"a": -9}),
        ("atan2(sin(a), cos(a))", {"a": 2.0}),
        ("ceil(a) - floor(a)", {"a": 1.25}),
        ("copysign(a, b) + trunc(c)", {"a": 2.0, "b": -1.0, "c": -3.7}),
        ("tgamma(a) + lgamma(b)", {"a": 5.0, "b": 3.0}),
        ("isnan(a) || isfinite(b)", {"a": 1.0, "b": 2.0}),
    ]

    def test_python_rendering_agrees_with_the_interpreter(self):
        """The strongest check available without a compiler.

        The rendering is evaluated by Python itself, so an emitter that drops
        a pair of parentheses or spells a function wrong disagrees with the
        interpreter here rather than in generated firmware.
        """
        for source, env in self.CASES:
            with self.subTest(source):
                rendered = to_python(source)
                expected = expr.evaluate_source(source, env)
                actual = eval(rendered, {"math": math}, dict(env))  # noqa: S307
                self.assertEqual(actual, expected)

    def test_fmod_takes_the_sign_of_the_dividend(self):
        """This is exactly why `%` is refused: Python's `%` answers 2.0."""
        self.assertEqual(expr.evaluate_source("fmod(-7, 3)"), -1.0)

    def test_rendering_is_deterministic(self):
        for source, _ in self.CASES:
            first, second = all_renderings(source), all_renderings(source)
            self.assertEqual(first, second, source)


class TestCatalogue(unittest.TestCase):
    def test_every_function_exists_in_both_languages(self):
        """The catalogue's whole claim, asserted rather than trusted.

        Python's side is checkable here. C's is not, so the C spelling is
        checked for shape only -- it is verified by the C standard, which is
        the reason the canonical name is the C one.
        """
        for fn in expr.FUNCTIONS.values():
            with self.subTest(fn.name):
                module_name = fn.py.split("(")[0].removeprefix("math.")
                self.assertTrue(hasattr(math, module_name),
                                f"math.{module_name} does not exist")
                self.assertIn("{}", fn.c)

    def test_libm_is_needed_only_for_transcendentals(self):
        """`core` has abs and the predicates; it has no sqrt."""
        self.assertTrue(expr.needs_libm(expr.parse("sqrt(x)")))
        self.assertFalse(expr.needs_libm(expr.parse("isnan(x) && x < 1")))

    def test_excluded_names_do_not_parse(self):
        for name in ("fmin", "fmax", "frexp", "degrees", "factorial"):
            with self.subTest(name), self.assertRaises(expr.ExprError):
                expr.parse(f"{name}(1)")

    def test_constants_render_in_all_three_languages(self):
        self.assertEqual(to_rust("pi"), "core::f32::consts::PI")
        self.assertEqual(to_c("pi"), "M_PI")
        self.assertEqual(to_python("pi"), "math.pi")


if __name__ == "__main__":
    unittest.main()
