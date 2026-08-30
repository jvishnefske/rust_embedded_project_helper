"""A second model, so the tool is not quietly fitted to the first.

Every worked example, generated crate and end-to-end run in this project has
been the same hatch document. A tool that only works on the model it was
developed against is a demo, and the way that failure hides is that every test
passes.

This one was written by using the editor's own vocabulary as an outsider
would -- and it found something: a check could not name the model's declared
outputs at all. See `TestACheckWatchesTheInterfaceNotTheWiring` for what that
cost.
"""

import json
import unittest
from pathlib import Path

from model_based.checks import verify
from model_based.esp32 import firmware_sources
from model_based.project import document_from_dict, generate_sources, validate_document

THERMOSTAT = Path(__file__).resolve().parents[1] / "examples" / "thermostat.json"


class TestTheThermostat(unittest.TestCase):
    """Different shape from the hatch: a different chip, a graph whose output
    feeds the supervisor's guards directly, and two ramps rather than steps."""

    def setUp(self):
        self.document = document_from_dict(json.loads(THERMOSTAT.read_text()))

    def test_it_validates_without_a_single_finding(self):
        findings = validate_document(self.document)
        self.assertEqual([f"{f.severity} {f.code} {f.subject}" for f in findings], [])

    def test_it_is_not_the_hatch(self):
        """Guarding the guard: a copy of the first example proves nothing."""
        self.assertEqual(self.document.device.chip, "esp32c3")
        self.assertNotEqual(self.document.blocks.name, "pi_controller")
        self.assertEqual([m.name for m in self.document.machines], ["thermostat"])

    def test_every_requirement_is_met_under_every_scenario(self):
        result = verify(self.document.blocks, self.document.scenarios,
                        self.document.checks)
        self.assertTrue(result.ok, [r.message for _, r in result.failures])
        self.assertEqual(set(result.by_scenario), {"warming", "cooling"})

    def test_its_checks_watch_declared_outputs(self):
        """Which is what the first model could not do when this was written."""
        self.assertEqual({c.signal for c in self.document.checks}, {"filtered"})
        self.assertIn("filtered", self.document.blocks.outputs)

    def test_the_supervisor_reads_the_graph(self):
        self.assertEqual(self.document.machines[0].inputs, ["filtered"])
        app = firmware_sources(self.document, self.document.device)["src/app.rs"]
        self.assertIn("self.machine.filtered = self.filtered;", app)

    def test_it_generates_a_complete_crate(self):
        sources = generate_sources(self.document)
        for name in ("Cargo.toml", "src/lib.rs", "src/blocks.rs", "src/channels.rs"):
            self.assertIn(name, sources, sorted(sources))

    def test_the_hysteresis_the_model_is_about_is_actually_reachable(self):
        """A supervisor that never changes state would pass everything above."""
        from model_based.device import DeviceRun

        run = DeviceRun(self.document.device, self.document.machines,
                        self.document.channels, self.document.blocks)
        seen = set()
        for tenth in range(40):
            run.deliver("room.sample",
                        {"reading": 18.0 + 0.2 * tenth, "setpoint": 20.0})
            seen.add(run.run.state)
        self.assertEqual(seen, {"idle", "heating"},
                         "the thermostat never switched, so its guards are untested")
