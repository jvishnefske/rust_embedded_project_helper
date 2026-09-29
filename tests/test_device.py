"""The device binding, and the interpreter that acts as its oracle.

The interpreter is the load-bearing thing here. It is what a flashed device is
compared against, so a bug in it is worse than a bug in the generator: it would
either hide a real disagreement or invent one. The precision test is the
clearest case -- an oracle that accumulates in f64 disagrees with generated f32
code after a handful of iterations, and the disagreement is the oracle's.
"""

import json
import unittest
from pathlib import Path

from model_based import expr
from model_based.device import (
    CHIPS,
    DeviceRun,
    InputBinding,
    MachineRun,
    Telemetry,
    device_from_dict,
    device_to_dict,
    validate_device,
)
from model_based.project import document_from_dict

EXAMPLE = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-system.json"


def example():
    return document_from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


def codes(findings) -> list[str]:
    return [f.code for f in findings]


class TestValidation(unittest.TestCase):
    def check(self, **overrides):
        document = example()
        binding = document.device
        for key, value in overrides.items():
            setattr(binding, key, value)
        return codes(validate_device(binding, document.machines, document.channels,
                                     document.blocks))

    def test_the_example_binding_is_clean(self):
        self.assertEqual([f for f in self.check() if f != "no-telemetry"], [])

    def test_a_condition_must_be_a_condition(self):
        found = self.check(inputs=[InputBinding("hatch.command", "cmd_open", "open + 1")])
        self.assertIn("condition-not-boolean", found)

    def test_a_condition_may_only_read_the_messages_own_fields(self):
        found = self.check(inputs=[InputBinding("hatch.command", "cmd_open", "pos > 1")])
        self.assertIn("bad-condition", found)

    def test_an_event_the_machine_does_not_have(self):
        found = self.check(inputs=[InputBinding("hatch.command", "detonate", "open > 0.5")])
        self.assertIn("unknown-event", found)

    def test_a_telemetry_field_with_no_expression_is_an_error(self):
        """An unmapped field would be sent as a zero nobody chose."""
        found = self.check(telemetry=Telemetry("hatch.telemetry", {"pos": "pos"}))
        self.assertIn("unmapped-field", found)

    def test_telemetry_may_read_the_runtime_names(self):
        found = self.check(telemetry=Telemetry("hatch.telemetry", {
            "pos": "pos", "current_ma": "0", "state": "state", "seq": "seq",
        }))
        self.assertNotIn("bad-field", found)

    def test_an_unknown_chip_is_reported_rather_than_attempted(self):
        self.assertIn("unknown-chip", self.check(chip="esp32p4"))

    #: Architecture prefix -> the rustup toolchain that can build for it.
    #:
    #: EXPLICIT AND EXHAUSTIVE, on purpose. The rule this pins is that a part
    #: is listed only once somebody has built and run it, and the cheap way to
    #: make room for a new family would have been `or target.startswith("thumb")`
    #: -- which degrades the rule to "any target, stable" and lets the next
    #: family in for free. An unlisted architecture fails here instead, loudly,
    #: which is the same conversation happening at the right time.
    #: `"thumbv7em": "stable"` belongs here the day an STM32 enters `CHIPS`,
    #: and not a day earlier -- the test below refuses a rule no part
    #: exercises, which is the same rule as "a catalogue entry means somebody
    #: built and ran it", applied to the check itself. That day has come:
    #: `stm32f407vg` is in `CHIPS`, it builds on plain stable with the target
    #: rustup ships, and it has booted and answered under Renode. The entry
    #: is added because a part now exercises it, which is the order the
    #: comment above asks for.
    TOOLCHAINS = {
        "xtensa": "esp",        # the forked toolchain espup installs
        "riscv32": "stable",
        "thumbv7em": "stable",  # Cortex-M4F; rustup ships the target
    }

    def test_every_offered_part_names_the_toolchain_it_needs(self):
        """A part is listed only once something has been built and run for it.

        The Xtensa parts need the forked toolchain espup installs; the ESP32-S3
        is here because that was done and a board answered. ESP32 and ESP32-S2
        are the same work and have not been, so they are absent -- listing a
        part nobody has run is how a catalogue becomes a promise it cannot
        keep.
        """
        for chip in CHIPS.values():
            with self.subTest(chip.name):
                family = next(
                    (prefix for prefix in self.TOOLCHAINS
                     if chip.target.startswith(prefix)), None)
                self.assertIsNotNone(
                    family,
                    f"{chip.name} targets {chip.target}, which this test has "
                    "never seen. Add it to TOOLCHAINS deliberately, having "
                    "actually built and run for it -- do not relax the check.")
                self.assertEqual(self.TOOLCHAINS[family], chip.toolchain)

    def test_every_toolchain_rule_is_exercised_by_some_part(self):
        """Or the table above rots into a permission slip.

        A rule nothing satisfies constrains nothing, and an entry left behind
        by a part that was removed reads exactly like an entry for a part that
        is coming. This is the half that keeps the first test meaning what it
        says.
        """
        exercised = {
            prefix for prefix in self.TOOLCHAINS
            for chip in CHIPS.values() if chip.target.startswith(prefix)
        }
        self.assertEqual(
            set(self.TOOLCHAINS), exercised,
            "TOOLCHAINS names an architecture no part in the catalogue uses")

    def test_every_part_declares_a_family_and_the_evidence_for_it(self):
        """`family` decides which build, flash and attestation route runs.

        A part whose family carried no consequences would be a label; these
        assertions are what make it a routing decision. In particular an ESP
        part MUST carry its flash description, because every ESP-only path
        reaches for it -- and a part that is not an ESP must NOT, or
        `identify` would silently match nothing and `is_flash_mapped` would
        silently answer False for every address.
        """
        for chip in CHIPS.values():
            with self.subTest(chip.name):
                self.assertIn(chip.family, {"esp", "stm32"})
                if chip.family == "esp":
                    self.assertIsNotNone(chip.esp, "an ESP part with no flash "
                                                   "description")
                    self.assertTrue(chip.esp.magic, "identify would never match")
                    self.assertEqual("esp-rom", chip.flash_method)
                else:
                    self.assertIsNone(chip.esp)

    def test_an_esp_field_on_a_non_esp_part_refuses_rather_than_answers(self):
        """The reason the ESP fields moved under `chip.esp`.

        Every one of them has a plausible-looking zero. Reaching them from a
        family whose route does not go through the ROM loader is a routing bug,
        and it has to read as one.
        """
        from model_based.device import Chip, DeviceError

        stranger = Chip("imaginary", "stm32", "thumbv7em-none-eabihf",
                        flash_method="probe-rs")
        with self.assertRaises(DeviceError) as raised:
            stranger.requires_esp()
        self.assertIn("stm32", str(raised.exception))
        for reach in (lambda: stranger.chip_id,
                      lambda: stranger.magic,
                      lambda: stranger.flash_offset,
                      lambda: stranger.is_flash_mapped(0x08000000)):
            with self.assertRaises(DeviceError):
                reach()

    def test_a_part_that_cannot_be_built_for_is_still_recognised(self):
        """"That is an ESP32-S2, and here is what it would take" is an answer;
        "magic 0x000007c6 matches nothing" is a puzzle."""
        from model_based.device import identify_magic

        name, note = identify_magic(0x000007C6)
        self.assertEqual(name, "esp32s2")
        self.assertIn("espup", note)


class TestOracle(unittest.TestCase):
    def test_the_interpreter_runs_at_the_targets_precision(self):
        """Twenty f32 additions do not equal twenty f64 additions rounded once.

        This is not pedantry: the machine below accumulates 0.05 per tick, and
        an f64 oracle drifts from the generated code at the seventh tick.
        """
        document = example()
        run = MachineRun(document.machines[0])
        run.dispatch("cmd_open")
        for _ in range(7):
            run.dispatch("tick")
        wide = 0.0
        for _ in range(7):
            wide += 0.05
        self.assertNotEqual(run.variables["pos"], wide)
        self.assertEqual(run.variables["pos"], expr.single(run.variables["pos"]))

    def test_rows_are_tried_in_order_and_the_first_guard_wins(self):
        document = example()
        run = MachineRun(document.machines[0])
        self.assertTrue(run.dispatch("cmd_open"))
        self.assertEqual(run.state, "opening")
        for _ in range(40):
            run.dispatch("tick")
        self.assertEqual(run.state, "open")

    def test_an_unhandled_event_changes_nothing(self):
        document = example()
        run = MachineRun(document.machines[0])
        self.assertFalse(run.dispatch("tick"))
        self.assertEqual(run.state, "closed")

    def test_entry_actions_run_on_entry(self):
        document = example()
        run = MachineRun(document.machines[0])
        run.dispatch("cmd_open")
        for _ in range(3):
            run.dispatch("tick")
        self.assertGreater(run.variables["pos"], 0)
        run.dispatch("overcurrent")
        self.assertEqual(run.state, "fault")
        self.assertEqual(run.variables["pos"], 0.0)

    def test_telemetry_is_coerced_to_what_the_wire_carries(self):
        """Comparing against un-truncated values reports a difference every time."""
        document = example()
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        out = run.deliver("hatch.command", {"open": 1.0, "rate": 0.0})
        self.assertEqual(len(out), 1)
        self.assertIsInstance(out[0]["state"], int)
        self.assertIsInstance(out[0]["current_ma"], int)

    def test_a_message_raises_only_the_events_whose_condition_holds(self):
        document = example()
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        self.assertEqual(run.events_for("hatch.command", {"open": 1.0, "rate": 0.0}),
                         ["cmd_open"])
        self.assertEqual(run.events_for("hatch.command", {"open": 1.0, "rate": 1.0}),
                         ["tick"])


class TestRoundTrip(unittest.TestCase):
    def test_json_survives_a_round_trip(self):
        binding = example().device
        self.assertEqual(device_to_dict(device_from_dict(device_to_dict(binding))),
                         device_to_dict(binding))


if __name__ == "__main__":
    unittest.main()


class TestComputeBinding(unittest.TestCase):
    """A control law that actually runs on the device.

    Until now a block graph was generated into the firmware and never called:
    the machine ran, the dataflow did not. `compute` says which event runs the
    graph and where its inputs come from, reusing the vocabulary the binding
    already had rather than inventing a scheduling concept.
    """

    def document(self):
        """A graph whose contribution is unmistakable: y = u * 2.5."""
        import json as _json
        from pathlib import Path as _Path

        from model_based.project import document_from_dict

        base = _json.loads(
            (_Path(__file__).resolve().parents[1] / "src" / "model_based"
             / "example-system.json").read_text(encoding="utf-8")
        )
        base["blocks"] = {
            "name": "law", "inputs": ["u"], "outputs": ["y"],
            "blocks": [{"id": "k", "kind": "Gain", "params": {"k": 2.5}}],
            "connections": [
                {"source": {"block": None, "port": "u"},
                 "target": {"block": "k", "port": "u"}},
                {"source": {"block": "k", "port": "y"},
                 "target": {"block": None, "port": "y"}},
            ],
        }
        base["device"]["compute"] = {"on": "tick", "inputs": {"u": "rate"}}
        base["device"]["telemetry"]["fields"]["current_ma"] = "y * 100"
        return document_from_dict(base)

    def test_it_validates(self):
        document = self.document()
        errors = [f for f in validate_device(
            document.device, document.machines, document.channels, document.blocks
        ) if f.severity == "ERROR"]
        self.assertEqual(errors, [])

    def test_an_unbound_graph_input_is_refused(self):
        """A control law with an unbound input computes from a zero nobody
        chose, which is the kind of wrong that looks like data."""
        document = self.document()
        document.device.compute.inputs.clear()
        codes = [f.code for f in validate_device(
            document.device, document.machines, document.channels, document.blocks)]
        self.assertIn("unbound-input", codes)

    def test_an_event_nothing_raises_would_never_run_the_graph(self):
        from model_based.device import Compute

        document = self.document()
        document.device.compute = Compute(on="overcurrent", inputs={"u": "rate"})
        codes = [f.code for f in validate_device(
            document.device, document.machines, document.channels, document.blocks)]
        self.assertIn("uncaused-compute", codes)

    def test_the_oracle_runs_the_graph_and_the_telemetry_shows_it(self):
        """The discriminating check: the value could not arise without the
        graph having run. A control law that outputs zero would pass a test
        that only asked whether the frames matched."""
        document = self.document()
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        # `tick` is only handled once the hatch is opening, so open it first.
        run.deliver("hatch.command", {"open": 1.0, "rate": 0.0})
        frames = run.deliver("hatch.command", {"open": 1.0, "rate": 1.0})
        self.assertTrue(frames)
        self.assertEqual(frames[0]["current_ma"], 250,
                         "u=1 through a gain of 2.5, scaled by 100")

    def test_without_the_binding_the_graph_contributes_nothing(self):
        """Guards the guard: if this stopped being true, the test above would
        pass whether or not the graph ran."""
        document = self.document()
        document.device.compute = None
        document.device.telemetry.fields["current_ma"] = "0"
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        run.deliver("hatch.command", {"open": 1.0, "rate": 0.0})
        frames = run.deliver("hatch.command", {"open": 1.0, "rate": 1.0})
        self.assertEqual(frames[0]["current_ma"], 0)
