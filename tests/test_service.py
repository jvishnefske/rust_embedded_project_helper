"""Pins the HTTP surface, including the status-code split.

The split is a deliberate design choice, not an accident: a model with no
evaluation order is a 422 (the client sent something unschedulable), while a
model that schedules but does not COMPILE is a 200 with ``ok: false`` and
rustc's stderr. The request was well-formed; the diagnostic IS the answer, and
burying it in an error status would make it harder to read.

Skips cleanly when FastAPI is absent, so the suite still runs on a bare Python.
"""

import unittest

try:
    from fastapi.testclient import TestClient

    from model_based.service import app

    CLIENT = TestClient(app)
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    CLIENT = None

PI = {
    "name": "pi_controller",
    "inputs": ["setpoint", "measured"],
    "outputs": ["command"],
    "blocks": [
        {"id": "err", "kind": "Sub"},
        {"id": "kp", "kind": "Gain", "params": {"k": 2.5}},
        {"id": "integ", "kind": "Integrator", "params": {"dt": 0.01, "initial": 0.0}},
        {"id": "ki", "kind": "Gain", "params": {"k": 0.4}},
        {"id": "sum", "kind": "Sum"},
        {"id": "sat", "kind": "Saturate", "params": {"lo": -1.0, "hi": 1.0}},
    ],
    "connections": [
        {"source": {"block": None, "port": "setpoint"}, "target": {"block": "err", "port": "a"}},
        {"source": {"block": None, "port": "measured"}, "target": {"block": "err", "port": "b"}},
        {"source": {"block": "err", "port": "y"}, "target": {"block": "kp", "port": "u"}},
        {"source": {"block": "err", "port": "y"}, "target": {"block": "integ", "port": "u"}},
        {"source": {"block": "integ", "port": "y"}, "target": {"block": "ki", "port": "u"}},
        {"source": {"block": "kp", "port": "y"}, "target": {"block": "sum", "port": "a"}},
        {"source": {"block": "ki", "port": "y"}, "target": {"block": "sum", "port": "b"}},
        {"source": {"block": "sum", "port": "y"}, "target": {"block": "sat", "port": "u"}},
        {"source": {"block": "sat", "port": "y"}, "target": {"block": None, "port": "command"}},
    ],
}

LOOP = {
    "inputs": ["x"],
    "outputs": ["y"],
    "blocks": [
        {"id": "a", "kind": "Gain", "params": {"k": 1.0}},
        {"id": "b", "kind": "Gain", "params": {"k": 1.0}},
    ],
    "connections": [
        {"source": {"block": "a", "port": "y"}, "target": {"block": "b", "port": "u"}},
        {"source": {"block": "b", "port": "y"}, "target": {"block": "a", "port": "u"}},
        {"source": {"block": "b", "port": "y"}, "target": {"block": None, "port": "y"}},
    ],
}


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestService(unittest.TestCase):
    def test_catalogue_reports_feedthrough(self):
        body = CLIENT.get("/blocks").json()
        self.assertTrue(body["Gain"]["direct_feedthrough"])
        self.assertFalse(body["UnitDelay"]["direct_feedthrough"])

    def test_schedule_returns_kahn_order(self):
        order = CLIENT.post("/schedule", json=PI).json()["order"]
        self.assertLess(order.index("err"), order.index("kp"))
        self.assertLess(order.index("kp"), order.index("sum"))
        self.assertLess(order.index("sum"), order.index("sat"))

    def test_algebraic_loop_is_422(self):
        response = CLIENT.post("/schedule", json=LOOP)
        self.assertEqual(response.status_code, 422)
        self.assertIn("algebraic loop", response.json()["detail"])

    def test_generate_emits_no_std_sources(self):
        body = CLIENT.post("/generate", json=PI).json()
        self.assertIn("#![no_std]", body["src/lib.rs"])
        self.assertIn('name = "pi_controller"', body["Cargo.toml"])
        # The payoff of generating the wiring: no registry, no dynamic dispatch.
        self.assertNotIn("dyn ", body["src/lib.rs"])
        self.assertNotIn("distributed_slice", body["src/lib.rs"])

    def test_compile_actually_builds(self):
        body = CLIENT.post("/compile", json=PI).json()
        if not body.get("compiled"):
            self.skipTest("cargo not available to the service")
        self.assertTrue(body["ok"], body.get("stderr"))
        # Sources come back either way, so a failure is diagnosable in place.
        self.assertIn("src/lib.rs", body["sources"])


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestRatesSurviveTheAPI(unittest.TestCase):
    """`rate_hz` used to be dropped on the way in.

    `BlockIn` had no such field, so a multi-rate graph posted to `/schedule`,
    `/generate` or `/compile` was answered as a single-rate one. Nothing
    errored: the schedule was a real schedule, the Rust compiled, and the
    numbers it produced were wrong in a way that only shows up as a control
    loop behaving differently on the bench than in the model. Silence about a
    field the caller supplied is the worst available answer, so it is pinned
    here at every endpoint that takes a graph.
    """

    def graph(self):
        return {
            "name": "two_rates", "inputs": ["fast", "slow"], "outputs": ["y"],
            "blocks": [
                {"id": "sensor", "kind": "Gain", "params": {"k": 1.0}, "rate_hz": 100},
                {"id": "setpoint", "kind": "Gain", "params": {"k": 2.0}, "rate_hz": 10},
                {"id": "cross", "kind": "ZeroOrderHold", "params": {"initial": 0.0},
                 "rate_hz": 100},
                {"id": "err", "kind": "Sub"},
            ],
            "connections": [
                {"source": {"block": None, "port": "fast"},
                 "target": {"block": "sensor", "port": "u"}},
                {"source": {"block": None, "port": "slow"},
                 "target": {"block": "setpoint", "port": "u"}},
                {"source": {"block": "setpoint", "port": "y"},
                 "target": {"block": "cross", "port": "u"}},
                {"source": {"block": "sensor", "port": "y"},
                 "target": {"block": "err", "port": "a"}},
                {"source": {"block": "cross", "port": "y"},
                 "target": {"block": "err", "port": "b"}},
                {"source": {"block": "err", "port": "y"},
                 "target": {"block": None, "port": "y"}},
            ],
        }

    def test_schedule_reports_the_division(self):
        body = CLIENT.post("/schedule", json=self.graph()).json()
        self.assertEqual(body["base_rate"], 100.0)
        self.assertEqual(body["every"]["setpoint"], 10)
        self.assertEqual(body["every"]["sensor"], 1)

    def test_generate_emits_the_divided_schedule(self):
        source = CLIENT.post("/generate", json=self.graph()).json()["src/lib.rs"]
        self.assertIn("if self.tick % 10 == 0 {", source)
        self.assertIn("h_setpoint: f32", source,
                      "a divided block must hold its output between runs")

    def test_a_graph_with_no_rates_is_unchanged(self):
        """The field is optional, and its absence must stay meaningless."""
        source = CLIENT.post("/generate", json=PI).json()["src/lib.rs"]
        self.assertNotIn("tick", source)


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestScheduleDescribesTheEmittedStep(unittest.TestCase):
    """`/schedule` answers with the lines, not just the topological order."""

    def test_a_stateful_block_appears_twice_around_the_others(self):
        body = CLIENT.post("/schedule", json=PI).json()
        emitted = [(e["block"], e["phase"]) for e in body["emitted"]]
        self.assertEqual(emitted[0], ("integ", "read"))
        self.assertEqual(emitted[-1], ("integ", "update"))
        self.assertEqual([b for b, _ in emitted].count("integ"), 2)
        self.assertEqual(
            [b for b, phase in emitted if phase == "compute"],
            [b for b in body["order"] if b != "integ"])

    def test_an_algebraic_loop_is_still_a_422(self):
        """The pane has an order to draw or it has a reason; never both."""
        loop = {
            "name": "loop", "inputs": ["x"], "outputs": ["y"],
            "blocks": [{"id": "a", "kind": "Gain", "params": {"k": 1.0}},
                       {"id": "b", "kind": "Sum"}],
            "connections": [
                {"source": {"block": None, "port": "x"},
                 "target": {"block": "b", "port": "a"}},
                {"source": {"block": "a", "port": "y"},
                 "target": {"block": "b", "port": "b"}},
                {"source": {"block": "b", "port": "y"},
                 "target": {"block": "a", "port": "u"}},
                {"source": {"block": "b", "port": "y"},
                 "target": {"block": None, "port": "y"}},
            ],
        }
        self.assertEqual(CLIENT.post("/schedule", json=loop).status_code, 422)
