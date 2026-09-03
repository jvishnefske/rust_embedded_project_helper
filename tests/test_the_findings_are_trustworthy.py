"""A warning that fires on a correct design costs more than it is worth.

The first thing a person evaluating this sees is the worked example with a
finding count under it. It said **five warnings**, and every one of them was
about a decision the example got right: you do not reopen a hatch that is
already open, and `pos < 1` beside `pos >= 1` leaves no case uncovered. A
panel whose advice is wrong five times out of five is a panel nobody reads,
and the cost of that is not the noise -- it is the errors that get skipped
along with it.

`findings.py` already states the contract: ERROR means a claim in the model is
false, WARNING means the model is coherent but INCOMPLETE. A machine that
deliberately ignores an event is complete. So the rule was not being applied
to its own definition.

The standing guard here is that every document this project ships validates
silently. It is the cheapest way to keep the panel honest, because the
examples are the only models the project can be held to.
"""

import json
import unittest
from pathlib import Path

from model_based.project import document_from_dict, validate_document
from model_based.statemachine import exhaustive, machine_from_dict

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = [ROOT / "src/model_based/example-system.json",
           ROOT / "examples/thermostat.json",
           ROOT / "examples/attitude.json"]


class TestTheShippedModelsAreClean(unittest.TestCase):
    def test_every_shipped_document_validates_silently(self):
        """Not "no errors" -- nothing at all.

        A warning on the flagship example is the tool telling a first-time
        reader that its own worked model is not quite right, in the first
        screen, before they have any way to judge whether it is.
        """
        for path in SHIPPED:
            with self.subTest(path.name):
                document = document_from_dict(
                    json.loads(path.read_text(encoding="utf-8")))
                findings = validate_document(document)
                self.assertEqual(
                    [], findings,
                    "\n".join(f"{f.severity} {f.code}: {f.subject}: {f.message}"
                              for f in findings))


class TestTheInitialStateIsEntered(unittest.TestCase):
    """A machine enters its initial state on the way up.

    Entering a state runs its `on_entry`. The generated table has said so
    since it was written -- in a `start()` with a doc comment telling the
    caller to call it once before the first event -- and no caller ever did,
    in the firmware or the simulator. The Python oracle had no `start` at all.

    So the setup of the initial state never happened, anywhere. And the two
    halves were wrong the SAME way, which is exactly what comparing frames
    cannot see: `mbsys verify` compared a device against an oracle that had
    made the identical omission, and they agreed.

    The worked example hides it -- its initial state has no entry actions --
    which is why nothing caught this for thirty-nine iterations.
    """

    def machine(self):
        raw = json.loads((ROOT / "src/model_based/example-system.json")
                         .read_text(encoding="utf-8"))
        machine = raw["machines"][0]
        entry = next(s for s in machine["states"] if s["name"] == machine["initial"])
        entry["on_entry"] = ["pos = 0.25"]
        return document_from_dict(raw)

    def test_the_oracle_runs_them(self):
        from model_based.device import MachineRun

        run = MachineRun(self.machine().machines[0])
        self.assertEqual("closed", run.state)
        self.assertAlmostEqual(0.25, run.variables["pos"], places=6,
                               msg="the initial state's setup never ran")

    def test_the_generated_app_calls_start_before_its_loop(self):
        """Every binary, not just one: they are three separate `main`s."""
        from model_based.esp32 import firmware_sources

        document = self.machine()
        sources = firmware_sources(document, document.device)
        self.assertIn("pub fn start(&mut self)", sources["src/app.rs"])
        self.assertIn("self.machine.start();", sources["src/app.rs"])
        for binary in ("src/bin/firmware.rs", "src/bin/sim.rs"):
            with self.subTest(binary):
                self.assertIn("app.start();", sources[binary])

    def test_a_state_machine_still_generates_start(self):
        """It was never missing -- only never called."""
        from model_based.codegen_sm import generate_machine_rs

        self.assertIn("pub fn start(&mut self)",
                      generate_machine_rs(self.machine().machines[0]))


class TestGuardsThatLeaveNothingOut(unittest.TestCase):
    """`no-default-row` asks "did you forget the else?".

    When two guards are complements the answer is provably no, and asking is
    not advice -- it is the tool being wrong. The proof is deliberately
    syntactic: it may fail to notice an exhaustive set, and it may never claim
    one that is not.
    """

    def test_a_complementary_pair_is_exhaustive(self):
        for pair in (["pos < 1.0", "pos >= 1.0"],
                     ["a > b", "a <= b"],
                     ["mode == 2.0", "mode != 2.0"],
                     ["!ready", "ready"],
                     ["hard >= 3.0", "pos < 1.0", "pos >= 1.0"]):
            with self.subTest(pair):
                self.assertTrue(exhaustive(pair))

    def test_anything_it_cannot_prove_keeps_the_finding(self):
        for pair in (["pos < 1.0", "pos > 1.0"],       # 1.0 falls through
                     ["pos < 1.0", "other >= 1.0"],    # different operands
                     ["pos < 1.0", "pos >= 2.0"],      # different bound
                     ["a && b", "!a"],                 # true, and not proven
                     ["pos < 1.0"]):
            with self.subTest(pair):
                self.assertFalse(exhaustive(pair))

    def test_a_fully_guarded_row_set_that_can_miss_is_still_reported(self):
        machine = machine_from_dict({
            "name": "m", "initial": "idle",
            "states": [{"name": "idle"}, {"name": "busy"}],
            "events": [{"name": "tick"}],
            "transitions": [
                {"state": "idle", "event": "tick", "target": "busy",
                 "guard": "x > 1.0"},
                {"state": "busy", "event": "tick", "target": "idle"},
            ],
        })
        from model_based.statemachine import validate_machine
        codes = {f.code for f in validate_machine(machine)}
        self.assertIn("no-default-row", codes)

    def test_the_example_pair_is_why_this_exists(self):
        """`opening/tick` splits on `pos < 1` and `pos >= 1`, and the third row
        is a guarded escape to fault. Nothing is missing."""
        document = document_from_dict(json.loads(
            (ROOT / "src/model_based/example-system.json").read_text(encoding="utf-8")))
        machine = document.machines[0]
        guards = [t.guard for t in machine.transitions
                  if t.state == "opening" and t.event == "tick"]
        self.assertEqual(3, len(guards))
        self.assertTrue(all(guards), "the premise: every row is guarded")
        self.assertTrue(exhaustive(guards))


class TestCoverageSaysWhatTheWarningSaid(unittest.TestCase):
    """The information was real; only the verdict was wrong."""

    def machine(self):
        document = document_from_dict(json.loads(
            (ROOT / "src/model_based/example-system.json").read_text(encoding="utf-8")))
        return document.machines[0]

    def test_every_state_and_event_has_a_cell(self):
        machine = self.machine()
        table = dict(machine.coverage())
        self.assertEqual(set(machine.leaves()), set(table))
        for state, row in table.items():
            self.assertEqual({e.name for e in machine.events}, set(row), state)

    def test_silence_is_the_empty_string_and_not_a_missing_key(self):
        """The empty cells are the point; dropping them would hide them."""
        table = dict(self.machine().coverage())
        self.assertEqual("", table["open"]["cmd_open"])
        self.assertEqual("closed", table["open"]["cmd_close"])

    def test_a_guarded_fan_out_lists_every_way_it_can_go(self):
        """`opening/tick` reaches three states depending on the guard, and a
        cell naming one of them would be a lie about the other two."""
        table = dict(self.machine().coverage())
        self.assertEqual("fault / opening / open", table["opening"]["tick"])

    def test_an_inherited_row_counts_as_handled(self):
        """Because at run time it is.

        This is the rule the editor's matrix did not follow: a leaf inside an
        enclosing state showed a blank cell for an event its parent handles,
        which says "ignored here" about something that is not.
        """
        machine = machine_from_dict({
            "name": "m", "initial": "run",
            "states": [{"name": "run", "initial": "fast"},
                       {"name": "fast", "parent": "run"},
                       {"name": "slow", "parent": "run"}],
            "events": [{"name": "stop"}, {"name": "boost"}],
            "transitions": [
                {"state": "run", "event": "stop", "target": "slow"},
                {"state": "fast", "event": "boost", "target": "fast"},
            ],
        })
        table = dict(machine.coverage())
        self.assertEqual(["fast", "slow"], sorted(table))
        self.assertEqual("slow", table["fast"]["stop"], "inherited from run")
        self.assertEqual("slow", table["slow"]["stop"], "inherited from run")
        self.assertEqual("", table["slow"]["boost"], "and this one really is silent")


if __name__ == "__main__":
    unittest.main()
