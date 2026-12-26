"""The transition table, and the questions a table can answer by inspection.

Every check here exists because the same question is unanswerable in a machine
written as nested `if` statements: which states can never be entered, which
rows can never fire, which events a state silently drops. Those are the
findings that justify writing the machine as rows in the first place.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.codegen_sm import camel, generate_machine_rs
from model_based.statemachine import (
    Event,
    State,
    StateMachine,
    StateMachineError,
    Transition,
    Variable,
    machine_from_dict,
    machine_to_dict,
    parse_action,
    reachable,
    validate_machine,
)


def codes(findings) -> list[str]:
    return [f.code for f in findings]


def door(**overrides) -> dict:
    doc = {
        "name": "door",
        "initial": "closed",
        "states": [{"name": "closed"}, {"name": "opening", "on_entry": ["pos = 0"]},
                   {"name": "open"}],
        "events": [{"name": "cmd_open"}, {"name": "tick"}],
        "variables": [{"name": "pos"}],
        "transitions": [
            {"state": "closed", "event": "cmd_open", "target": "opening"},
            {"state": "opening", "event": "tick", "target": "opening",
             "guard": "pos < 1", "actions": ["pos = pos + 0.1"], "internal": True},
            {"state": "opening", "event": "tick", "target": "open", "guard": "pos >= 1"},
            {"state": "open", "event": "cmd_open", "target": "open"},
        ],
    }
    doc.update(overrides)
    return machine_from_dict(doc)


class TestRowOrder(unittest.TestCase):
    """Rows are tried in declaration order, so an unguarded row is a default."""

    def test_a_row_after_an_unguarded_row_can_never_fire(self):
        machine = door(transitions=[
            {"state": "closed", "event": "cmd_open", "target": "open"},
            {"state": "closed", "event": "cmd_open", "target": "opening",
             "guard": "pos < 1"},
        ])
        findings = validate_machine(machine)
        self.assertIn("unreachable-row", codes(findings))

    def test_guards_that_split_the_line_are_not_a_missing_default(self):
        """`pos < 1` beside `pos >= 1` leaves no case uncovered, so asking
        whether the author forgot the else is not advice: it is wrong."""
        self.assertNotIn("no-default-row", codes(validate_machine(door())))

    def test_an_all_guarded_cell_that_really_can_drop_the_event(self):
        """Change one bound and the cell has a hole in it again."""
        machine = door(transitions=[
            {"state": "closed", "event": "cmd_open", "target": "opening"},
            {"state": "opening", "event": "tick", "target": "opening",
             "guard": "pos < 1"},
            {"state": "opening", "event": "tick", "target": "open",
             "guard": "pos >= 2"},
            {"state": "open", "event": "cmd_open", "target": "open"},
        ])
        self.assertIn("no-default-row", codes(validate_machine(machine)))

    def test_a_repeated_guard_shadows(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "guard": "pos > 1"},
            {"state": "closed", "event": "tick", "target": "opening", "guard": "pos > 1"},
        ])
        self.assertIn("shadowed-row", codes(validate_machine(machine)))


class TestReferences(unittest.TestCase):
    def test_a_target_that_is_not_a_state(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "ajar"},
        ])
        self.assertIn("unknown-target", codes(validate_machine(machine)))

    def test_a_guard_must_be_a_condition(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "guard": "pos + 1"},
        ])
        self.assertIn("guard-not-boolean", codes(validate_machine(machine)))

    def test_a_guard_may_only_read_the_machines_own_variables(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "guard": "speed > 1"},
        ])
        self.assertIn("bad-guard", codes(validate_machine(machine)))

    def test_an_action_must_be_an_assignment(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "actions": ["pos + 1"]},
        ])
        self.assertIn("bad-action", codes(validate_machine(machine)))

    def test_an_action_may_only_write_a_declared_variable(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "actions": ["speed = 1"]},
        ])
        self.assertIn("unknown-variable", codes(validate_machine(machine)))

    def test_an_internal_transition_cannot_change_state(self):
        machine = door(transitions=[
            {"state": "closed", "event": "tick", "target": "open", "internal": True},
        ])
        self.assertIn("internal-leaves-state", codes(validate_machine(machine)))

    def test_an_initial_state_that_does_not_exist(self):
        self.assertIn("unknown-initial", codes(validate_machine(door(initial="ajar"))))


class TestCoverage(unittest.TestCase):
    def test_reachability_ignores_guards(self):
        """A guard that is never true is a different question, and undecidable."""
        self.assertEqual(reachable(door()), {"closed", "opening", "open"})

    def test_an_unreachable_state_is_reported(self):
        machine = door(states=[{"name": "closed"}, {"name": "open"}, {"name": "jammed"}],
                       transitions=[{"state": "closed", "event": "tick", "target": "open"}])
        self.assertIn("unreachable-state", codes(validate_machine(machine)))

    def test_the_table_is_dense(self):
        """Every (state, event) pair, including the empty cells.

        The empty cells are the point: a machine's ignored events are as much
        a decision as its handled ones.
        """
        machine = door()
        table = machine.table()
        self.assertEqual(len(table), len(machine.states) * len(machine.events))
        self.assertEqual(table[("closed", "tick")], [])

    def test_an_event_nothing_handles_is_reported(self):
        machine = door(events=[{"name": "cmd_open"}, {"name": "tick"}, {"name": "alarm"}])
        self.assertIn("unhandled-event", codes(validate_machine(machine)))


class TestActions(unittest.TestCase):
    def test_parse_action_requires_an_assignment(self):
        self.assertEqual(str(parse_action(" pos = pos + 1 ")), "pos = pos + 1")
        with self.assertRaises(Exception):
            parse_action("pos + 1")


class TestGeneration(unittest.TestCase):
    def test_camel_case_matches_rust_convention(self):
        self.assertEqual(camel("cmd_open"), "CmdOpen")

    def test_generation_refuses_a_machine_with_errors(self):
        """The compile oracle is not a substitute for refusing bad input.

        A machine with an unknown target would generate a Rust variant that
        does not exist; failing here names the model, not the generated line.
        """
        machine = door(transitions=[{"state": "closed", "event": "tick", "target": "ajar"}])
        with self.assertRaises(StateMachineError):
            generate_machine_rs(machine)

    def test_the_index_covers_every_cell(self):
        source = generate_machine_rs(door())
        self.assertIn("pub static INDEX: [[(u16, u16); EVENT_COUNT]; STATE_COUNT]", source)
        self.assertEqual(source.count("Row {"), 5)  # 4 rows plus the struct

    def test_guard_zero_is_the_unguarded_row(self):
        """A default row must cost nothing, so it compiles to `true`."""
        source = generate_machine_rs(door())
        self.assertIn("0 => true,", source)

    def test_output_is_deterministic(self):
        first, second = generate_machine_rs(door()), generate_machine_rs(door())
        self.assertEqual(first, second)

    def test_no_dynamic_dispatch(self):
        source = generate_machine_rs(door())
        self.assertNotIn("dyn ", source)
        self.assertNotIn("Box", source)


class TestRoundTrip(unittest.TestCase):
    def test_json_survives_a_round_trip(self):
        machine = door()
        self.assertEqual(machine_to_dict(machine_from_dict(machine_to_dict(machine))),
                         machine_to_dict(machine))


if __name__ == "__main__":
    unittest.main()


def nested(**overrides) -> StateMachine:
    """`active` encloses `closed` and `opening`; `fault` sits outside it."""
    doc = {
        "name": "hatch", "initial": "active",
        "states": [
            {"name": "active", "initial": "closed",
             "on_entry": ["armed = 1"], "on_exit": ["armed = 0"]},
            {"name": "closed", "parent": "active", "on_entry": ["visits = visits + 1"]},
            {"name": "opening", "parent": "active"},
            {"name": "fault"},
        ],
        "events": [{"name": "go"}, {"name": "fail"}, {"name": "reset"}],
        "variables": [{"name": "armed"}, {"name": "visits"}],
        "transitions": [
            {"state": "closed", "event": "go", "target": "opening"},
            {"state": "opening", "event": "go", "target": "closed"},
            {"state": "active", "event": "fail", "target": "fault"},
            {"state": "fault", "event": "reset", "target": "active"},
        ],
    }
    doc.update(overrides)
    return machine_from_dict(doc)


class TestHierarchy(unittest.TestCase):
    def test_only_leaves_can_be_occupied(self):
        self.assertEqual(nested().leaves(), ["closed", "opening", "fault"])

    def test_entering_a_composite_means_entering_its_initial_leaf(self):
        machine = nested()
        self.assertEqual(machine.initial_state(), "closed")
        self.assertEqual(machine.initial_leaf("active"), "closed")

    def test_a_leaf_inherits_its_ancestors_rows(self):
        """The reason to nest at all: `fail` is declared once, on `active`."""
        rows = nested().rows_for("closed", "fail")
        self.assertEqual([(r.state, r.target) for r in rows], [("active", "fault")])

    def test_a_leafs_own_row_is_tried_before_an_inherited_one(self):
        """Specific beats general -- that ordering IS the override rule."""
        machine = nested(transitions=[
            {"state": "active", "event": "go", "target": "fault"},
            {"state": "closed", "event": "go", "target": "opening"},
        ])
        rows = machine.rows_for("closed", "go")
        self.assertEqual([r.state for r in rows], ["closed", "active"])

    def test_the_common_ancestor_decides_what_is_really_left(self):
        machine = nested()
        self.assertEqual(machine.common_ancestor("closed", "opening"), "active")
        self.assertIsNone(machine.common_ancestor("closed", "fault"))

    def test_reachability_follows_inherited_rows_and_composite_targets(self):
        """Both are ways a leaf is reached that a flat reading cannot see."""
        self.assertEqual(reachable(nested()), {"closed", "opening", "fault"})

    def test_an_unknown_parent_is_reported(self):
        machine = nested(states=[{"name": "closed", "parent": "ghost"}])
        self.assertIn("unknown-parent", codes(validate_machine(machine)))

    def test_a_composite_pointing_at_a_stranger_as_its_initial(self):
        machine = nested(states=[
            {"name": "active", "initial": "fault"},
            {"name": "closed", "parent": "active"},
            {"name": "fault"},
        ])
        self.assertIn("unknown-initial-substate", codes(validate_machine(machine)))

    def test_an_override_is_not_reported_as_dead_code(self):
        """A leaf's unguarded row shadows an inherited one on purpose. Grouping
        by the state a row is DECLARED on is what keeps that from looking like
        an unreachable row."""
        machine = nested(transitions=[
            {"state": "active", "event": "go", "target": "fault"},
            {"state": "closed", "event": "go", "target": "opening"},
        ])
        self.assertNotIn("unreachable-row", codes(validate_machine(machine)))

    def test_a_flat_machine_generates_no_hierarchy_machinery(self):
        """Machines that do not nest must generate exactly as before."""
        source = generate_machine_rs(door())
        for absent in ("PARENT", "MAX_DEPTH", "exit_to", "common_ancestor"):
            self.assertNotIn(absent, source)

    def test_a_nested_machine_carries_a_parent_table(self):
        source = generate_machine_rs(nested())
        self.assertIn("pub static PARENT: [u8; STATE_COUNT]", source)
        self.assertIn("fn common_ancestor(", source)
        self.assertIn("self.exit_to(leaving, ancestor);", source)

    def test_a_row_targeting_a_composite_resolves_to_a_leaf(self):
        """`fault --reset--> active` must land in `closed`, not in `active`,
        which is a state the machine is never in."""
        source = generate_machine_rs(nested())
        rows = [line for line in source.splitlines() if "Row {" in line and "target:" in line]
        self.assertTrue(any("State::Closed" in row for row in rows))
        self.assertFalse(any("target: State::Active" in row for row in rows))


CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: Written by the suite and run by rustc. Entry and exit ORDER is the thing a
#: hierarchical machine gets wrong silently: a generator that leaves the parent
#: on a sibling move, or enters the leaf before the state enclosing it, still
#: compiles and still transitions.
HIERARCHY_HARNESS = """use nested::hatch::{Event, Hatch, State};

#[test]
fn start_runs_the_whole_initial_entry_chain() {
    let mut m = Hatch::new();
    assert_eq!(m.state(), State::Closed, "entering `active` enters its initial leaf");
    assert_eq!(m.armed, 0.0, "construction is inert: `new` is const");
    m.start();
    assert_eq!(m.armed, 1.0, "outermost entry ran");
    assert_eq!(m.visits, 1.0, "then the leaf's");
}

#[test]
fn a_sibling_move_keeps_the_enclosing_context() {
    let mut m = Hatch::new();
    m.start();
    m.visits = 0.0;
    assert!(m.dispatch(Event::Go));
    assert_eq!(m.state(), State::Opening);
    assert_eq!(m.armed, 1.0, "active must NOT be exited when moving within it");
    assert!(m.dispatch(Event::Go));
    assert_eq!(m.state(), State::Closed);
    assert_eq!(m.visits, 1.0, "closed's entry ran again on re-entry");
    assert_eq!(m.armed, 1.0, "still inside active throughout");
}

#[test]
fn leaving_the_parent_runs_its_exit_action() {
    let mut m = Hatch::new();
    m.start();
    // `fail` is declared on `active` and inherited by `closed`.
    assert!(m.dispatch(Event::Fail), "the inherited row fired");
    assert_eq!(m.state(), State::Fault);
    assert_eq!(m.armed, 0.0, "active's exit action ran on the way out");
}

#[test]
fn re_entering_the_parent_runs_outermost_entry_first() {
    let mut m = Hatch::new();
    m.start();
    m.dispatch(Event::Fail);
    assert_eq!(m.state(), State::Fault);
    m.armed = 0.0;
    m.visits = 0.0;
    // `fault --reset--> active` must land in active's initial leaf, with
    // active's entry running before closed's.
    assert!(m.dispatch(Event::Reset));
    assert_eq!(m.state(), State::Closed, "a composite target resolves to its leaf");
    assert_eq!(m.armed, 1.0, "the enclosing state was entered");
    assert_eq!(m.visits, 1.0, "and then the leaf was");
}
"""


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestGeneratedHierarchyBehaves(unittest.TestCase):
    def test_entry_and_exit_run_in_the_right_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "hatch.rs").write_text(generate_machine_rs(nested()), encoding="utf-8")
            (root / "src" / "lib.rs").write_text(
                "#![allow(dead_code)]\npub mod hatch;\n", encoding="utf-8")
            (root / "Cargo.toml").write_text(
                '[package]\nname = "nested"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8")
            (root / "tests" / "hierarchy.rs").write_text(HIERARCHY_HARNESS, encoding="utf-8")
            proc = subprocess.run([CARGO, "test", "--offline"], cwd=root,
                                  capture_output=True, text=True, timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestAGuardCanNameACondition(unittest.TestCase):
    """Equations were a vocabulary the rest of the model could not use.

    A document declares named arithmetic -- the worked example has one called
    `slew_ok`, which is plainly a guard condition -- and generates it into the
    crate for callers outside the model to use. Nothing inside the model could
    say it. A guard had to restate the arithmetic, and then two places had to
    be kept in step by hand.

    A call is substituted where the expression is read, so everything after it
    sees the arithmetic written out: the same type check, the same three
    renderings, the same interpreter, and byte-for-byte the same firmware as
    writing the condition out by hand.
    """

    def machine(self, guard):
        from model_based.equations import Equation

        return StateMachine(
            name="m", initial="a",
            states=[State("a"), State("b")],
            events=[Event("go")],
            variables=[Variable("pos", 0.0), Variable("step", 0.1)],
            equations=(Equation("at_limit", "fabs(x) >= 1.0", inputs=("x",)),
                       Equation("near", "fabs(a - b) < t", inputs=("a", "b", "t"))),
            transitions=[Transition("a", "go", "b", guard=guard)],
        )

    def test_a_call_expands_to_the_arithmetic(self):
        from model_based.render import RUST, render

        machine = self.machine("at_limit(pos)")
        rendered = render(machine.read("at_limit(pos)"), RUST, lambda n: f"self.{n}")
        self.assertEqual(rendered, "libm::fabsf(self.pos) >= 1.0")

    def test_it_generates_what_writing_it_out_generates(self):
        from model_based.codegen_sm import generate_machine_rs

        named = generate_machine_rs(self.machine("at_limit(pos)"))
        spelt = generate_machine_rs(self.machine("fabs(pos) >= 1.0"))
        self.assertEqual(named.replace("at_limit(pos)", "fabs(pos) >= 1.0"), spelt)

    def test_a_guard_that_calls_one_type_checks(self):
        findings = validate_machine(self.machine("at_limit(pos)"))
        self.assertEqual([f.code for f in findings if f.severity == "ERROR"], [])

    def test_the_wrong_number_of_arguments_is_refused(self):
        findings = [f for f in validate_machine(self.machine("at_limit(pos, step)"))
                    if f.severity == "ERROR"]
        self.assertTrue(findings)
        self.assertIn("takes 1 argument", findings[0].message)

    def test_a_name_no_equation_declares_is_still_refused(self):
        findings = [f for f in validate_machine(self.machine("nonesuch(pos)"))
                    if f.severity == "ERROR"]
        self.assertTrue(findings)
        self.assertIn("unknown function", findings[0].message)

    def test_arguments_are_bound_positionally_not_by_name(self):
        """`near(a, b, t)` called with the machine's own variables must not
        capture the equation's parameter names."""
        from model_based.render import RUST, render

        machine = self.machine("near(pos, step, 0.5)")
        self.assertEqual(
            render(machine.read("near(pos, step, 0.5)"), RUST, lambda n: f"self.{n}"),
            "libm::fabsf(self.pos - self.step) < 0.5")

    def test_a_machine_with_no_equations_behaves_as_before(self):
        machine = StateMachine(
            name="m", initial="a", states=[State("a")], events=[Event("go")],
            variables=[Variable("pos", 0.0)],
            transitions=[Transition("a", "go", "a", guard="pos > 0.0")],
        )
        self.assertEqual(machine.declared(), {})
        self.assertEqual([f.code for f in validate_machine(machine)
                          if f.severity == "ERROR"], [])
