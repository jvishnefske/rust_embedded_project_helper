"""The transition table, and the questions a table can answer by inspection.

Every check here exists because the same question is unanswerable in a machine
written as nested `if` statements: which states can never be entered, which
rows can never fire, which events a state silently drops. Those are the
findings that justify writing the machine as rows in the first place.
"""

import unittest

from model_based.codegen_sm import camel, generate_machine_rs
from model_based.statemachine import (
    StateMachineError,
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

    def test_an_all_guarded_cell_can_drop_the_event(self):
        self.assertIn("no-default-row", codes(validate_machine(door())))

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
        self.assertEqual(generate_machine_rs(door()), generate_machine_rs(door()))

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
