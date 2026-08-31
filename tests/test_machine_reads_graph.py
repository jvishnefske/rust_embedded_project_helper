"""The two halves of a model, able to see each other.

Until this existed the block graph and the state machine ran on the same part
and were blind to one another: a control law computed a number, and the
supervisor deciding what mode the system is in could not react to it. "If the
commanded current stays against its limit, that is a jam" was not something
the model could say -- the device had to be TOLD it was in trouble, by a
message from somewhere else.

The hand-over is one-directional and one-tick: the graph runs, its outputs are
copied into the machine, the machine reacts. That order was fixed when a graph
first ran on a part, so nothing new is being decided here -- only that the
machine may look.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from model_based.checks import Check  # noqa: F401  (kept: parity with siblings)
from model_based.device import DeviceRun
from model_based.esp32 import firmware_sources
from model_based.project import document_from_dict, validate_document
from model_based.statemachine import (
    Event,
    State,
    StateMachine,
    Transition,
    Variable,
    validate_machine,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src/model_based/example-system.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def machine(**edits) -> StateMachine:
    base = dict(
        name="supervisor", initial="run",
        states=[State("run"), State("fault")],
        events=[Event("tick")],
        variables=[Variable("trips", 0.0)],
        inputs=["command"],
        transitions=[Transition(state="run", event="tick", target="fault",
                                guard="fabs(command) >= 1.0",
                                actions=("trips = trips + 1.0",))],
    )
    base.update(edits)
    return StateMachine(**base)


class TestAnInputIsReadOnly(unittest.TestCase):
    """The property that keeps the model and the device from drifting.

    A machine that could assign to an input would be overwriting a value the
    graph computed this same tick. Every later read would be the machine's own
    number rather than the model's, and nothing anywhere would notice.
    """

    def test_a_guard_may_read_an_input(self):
        self.assertEqual(
            [f.code for f in validate_machine(machine()) if f.severity == "ERROR"],
            [])

    def test_an_action_may_read_an_input(self):
        subject = machine(transitions=[
            Transition(state="run", event="tick", target="run", internal=True,
                       actions=("trips = trips + command",))])
        self.assertEqual(
            [f.code for f in validate_machine(subject) if f.severity == "ERROR"], [])

    def test_an_action_may_not_write_one(self):
        subject = machine(transitions=[
            Transition(state="run", event="tick", target="run", internal=True,
                       actions=("command = 0.0",))])
        findings = [f for f in validate_machine(subject) if f.severity == "ERROR"]
        self.assertEqual([f.code for f in findings], ["assigns-to-an-input"])
        self.assertIn("the graph computed", findings[0].message)

    def test_a_name_that_is_both_an_input_and_a_variable_is_refused(self):
        """A guard mentioning it could mean either value."""
        subject = machine(variables=[Variable("command", 0.0)])
        self.assertIn("input-shadows-variable",
                      [f.code for f in validate_machine(subject)])

    def test_an_input_nothing_reads_is_reported(self):
        subject = machine(inputs=["command", "spare"])
        self.assertIn("unread-input", [f.code for f in validate_machine(subject)])


class TestTheInputHasToComeFromSomewhere(unittest.TestCase):
    def document(self, **edits):
        raw = json.loads(EXAMPLE.read_text())
        raw["machines"][0].update(edits)
        return document_from_dict(raw)

    def test_reading_a_name_no_graph_produces_is_an_error(self):
        """It would compile, read zero forever, and take whichever branch zero
        happens to select."""
        findings = [f for f in validate_document(self.document(inputs=["nonesuch"]))
                    if f.severity == "ERROR"]
        codes = [f.code for f in findings]
        self.assertIn("unbound-machine-input", codes)
        named = next(f for f in findings if f.code == "unbound-machine-input")
        self.assertIn("command", named.message,
                      "it should say what the graph does produce")
        # And the guard that mentioned the real input is now unresolvable,
        # which is the same mistake seen from the other end.
        self.assertIn("bad-action", codes)

    def test_the_example_binds_cleanly(self):
        errors = [f for f in validate_document(self.document()) if f.severity == "ERROR"]
        self.assertEqual(errors, [])

    def test_inputs_with_nothing_running_the_graph_is_a_warning(self):
        raw = json.loads(EXAMPLE.read_text())
        raw["device"].pop("compute")
        findings = validate_document(document_from_dict(raw))
        self.assertIn("inputs-never-handed-over", [f.code for f in findings])


class TestTheGeneratedCodeAndTheOracleAgree(unittest.TestCase):
    """Both halves run the hand-over, or the oracle is not an oracle."""

    def setUp(self):
        self.document = document_from_dict(json.loads(EXAMPLE.read_text()))

    def test_the_firmware_hands_the_outputs_over_before_dispatching(self):
        """And in one function, so no caller can do one without the other.

        The hand-over used to sit above `if self.machine.dispatch(event)` in
        `dispatch`. Timers made a second caller necessary -- a tick publishes
        whether or not the machine moved -- and two copies of an ordering rule
        is one copy too many, so both go through `react`.
        """
        source = firmware_sources(self.document, self.document.device)["src/app.rs"]
        react = source.index("fn react(&mut self")
        end = source.index("\n    }", react)
        body = source[react:end]
        self.assertIn("self.machine.command = self.command;", body)
        self.assertLess(body.index("self.machine.command = self.command;"),
                        body.index("self.machine.dispatch(event)"),
                        "the machine would react to last tick's value")
        # Nothing else may dispatch: a caller that skipped `react` would hand
        # the machine a stale output and nothing would say so.
        self.assertEqual(1, source.count("self.machine.dispatch("), source)

    def test_a_machine_with_no_inputs_generates_exactly_what_it_did_before(self):
        """A feature that rewrites models which do not use it is not a feature."""
        raw = json.loads(EXAMPLE.read_text())
        machine_doc = raw["machines"][0]
        machine_doc.pop("inputs")
        # Everything that referenced the input goes with it; what is left is
        # the model as it stood before this existed.
        machine_doc["variables"] = [v for v in machine_doc["variables"]
                                    if v["name"] != "hard"]
        machine_doc["transitions"] = [
            t for t in machine_doc["transitions"] if t.get("guard") != "hard >= 3"]
        for row in machine_doc["transitions"]:
            if row.get("guard") == "pos < 1":
                row["actions"] = ["pos = pos + step"]
        plain = document_from_dict(raw)
        self.assertEqual(
            [f.code for f in validate_document(plain) if f.severity == "ERROR"], [])
        source = firmware_sources(plain, plain.device)["src/app.rs"]
        self.assertNotIn("self.machine.command", source)
        self.assertNotIn("pub command: f32", firmware_sources(
            plain, plain.device)["src/hatch.rs"])

    def drive(self, run, ticks, setpoint, rate):
        """Ticks with a setpoint the measurement does not match.

        The generated exchange sends `open == rate`, which makes the error --
        and so the command -- exactly zero. Every frame matches under those
        conditions whether or not the hand-over happens at all, which is why
        this drives the model somewhere the default script never goes.
        """
        for _ in range(ticks):
            run.deliver("hatch.command", {"open": setpoint, "rate": rate})
        return run

    def test_the_supervisor_faults_on_its_own_control_law(self):
        run = DeviceRun(self.document.device, self.document.machines,
                        self.document.channels, self.document.blocks)
        run.deliver("hatch.command", {"open": 1.0, "rate": 0.0})   # cmd_open
        self.assertEqual(run.run.state, "opening")

        # setpoint 1, measurement 0: the error saturates the command at 1.0.
        self.drive(run, 4, setpoint=1.0, rate=0.25)
        self.assertGreaterEqual(abs(run.run.inputs["command"]), 1.0,
                                "the control law never reached its limit")
        self.assertEqual(run.run.state, "fault",
                         "the supervisor did not notice the jam")

    def test_it_does_not_fault_when_the_law_stays_inside_its_limit(self):
        """Guarding the guard: a rule that always fires is not a rule."""
        run = DeviceRun(self.document.device, self.document.machines,
                        self.document.channels, self.document.blocks)
        run.deliver("hatch.command", {"open": 1.0, "rate": 0.0})
        self.drive(run, 4, setpoint=1.0, rate=0.999)
        self.assertLess(abs(run.run.inputs["command"]), 1.0)
        self.assertEqual(run.run.state, "opening")


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestTheCompiledTableReadsTheInput(unittest.TestCase):
    """String comparison proves the generator wrote something plausible.

    Only the compiler proves the field exists, is writable from outside, and
    is the one the guard reads. A generated `pub command` that the table never
    consulted would pass every test above.
    """

    def test_writing_the_input_changes_which_row_wins(self):
        import tempfile

        from model_based.codegen_sm import generate_machine_rs

        subject = machine(name="sup", transitions=[
            Transition(state="run", event="tick", target="fault",
                       guard="command >= 1.0", actions=("trips = trips + 1.0",))])
        harness = '''
use sup::{Sup, Event, State};

#[test]
fn the_guard_reads_what_the_caller_wrote() {
    let mut m = Sup::new();
    m.command = 0.5;
    m.dispatch(Event::Tick);
    assert_eq!(m.state(), State::Run, "faulted below the limit");

    m.command = 1.0;
    m.dispatch(Event::Tick);
    assert_eq!(m.state(), State::Fault, "did not react to the input");
    assert_eq!(m.trips, 1.0, "the action did not run");
}

#[test]
fn an_input_starts_at_zero() {
    let m = Sup::new();
    assert_eq!(m.command, 0.0);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "Cargo.toml").write_text(
                '[package]\nname = "sup"\nversion = "0.1.0"\nedition = "2021"\n'
                "\n[dependencies]\n")
            (root / "src" / "lib.rs").write_text(generate_machine_rs(subject))
            (root / "tests" / "input.rs").write_text(harness)
            proc = subprocess.run([CARGO, "test", "--offline"], cwd=root,
                                  capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0,
                         proc.stdout[-2500:] + proc.stderr[-2500:])
