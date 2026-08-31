"""Watching a node run, and changing it while it does.

Both LabVIEW and Simulink make this the centrepiece of their hardware story --
LabVIEW binds a front panel to a running target, Simulink's External Mode logs
signals and tunes parameters without a rebuild -- and two vendors arriving at
the same feature from opposite heritages is the strongest evidence there is
that the domain requires it.

Three things had to be true and were not:

  - **A timer had to tick.** `Timer` was in the schema, in the validator and
    in codegen -- `on_<event>` and `<EVENT>_HZ` were both emitted -- and the
    firmware's `main` was a pure byte pump that never called them. So a
    control law ran only when a message happened to arrive, telemetry was
    published only when a transition fired, and a node holding a steady
    reading said nothing at all. Which is most of what a sensor does.
  - **Tuning had to be possible.** Every parameter is a literal in a `const fn`
    constructor, so retuning a gain meant a rebuild and a reflash.
  - **A frame had to say where it came from.** Several nodes reporting on one
    topic is the ordinary shape of a sensor network, and until a message
    carried `node` a subscriber could not tell them apart.

All three are said in the model's own vocabulary rather than in a debug
side-channel, so they work on any transport a node can carry.
"""

import json
import unittest
from pathlib import Path

from model_based.codegen import tunable_setter
from model_based.device import DeviceError, DeviceRun
from model_based.esp32 import generate_firmware_bin
from model_based.project import (
    document_from_dict,
    generate_sources,
    validate_document,
)

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"


def document():
    return document_from_dict(json.loads(NODE.read_text(encoding="utf-8")))


def oracle(doc=None):
    doc = doc or document()
    return DeviceRun(doc.device, doc.machines, doc.channels, doc.blocks,
                     doc.catalogue())


class TestTheTimerTicks(unittest.TestCase):
    def test_the_firmware_calls_the_entry_point_it_generates(self):
        """The gap this iteration exists for.

        `on_sample` and `SAMPLE_HZ` were both emitted, and `main` was
        `loop { read a byte; push it }`. A declared, validated, code-generated
        feature that nothing drove.
        """
        doc = document()
        main = generate_firmware_bin(doc, doc.device)
        self.assertIn("app.on_sample(", main)
        self.assertIn("Instant::now()", main)
        # Advance by a period rather than from now, or a late tick drags the
        # whole schedule and the model's own clock stops matching.
        self.assertIn("due_sample += every_sample;", main)
        self.assertIn("Duration::from_micros(50000)", main)

    def test_a_model_with_no_timers_gets_no_clock(self):
        """A feature that rewrites models which do not use it is not a feature."""
        doc = document()
        doc.device.timers = []
        main = generate_firmware_bin(doc, doc.device)
        self.assertNotIn("Instant", main)
        self.assertNotIn("Duration", main)

    def test_a_tick_publishes_whether_or_not_the_machine_moved(self):
        """A sample is not a state change.

        A node reporting a steady reading is the normal case for a sensor, and
        one that spoke only when something happened would be indistinguishable
        from one that had stopped.
        """
        app = generate_sources(document())["src/app.rs"]
        entry = app[app.index("pub fn on_sample"):]
        entry = entry[:entry.index("\n    }")]
        self.assertIn("self.react(", entry)
        self.assertIn("self.publish(sink);", entry)
        self.assertNotIn("if self.react", entry, "a tick is not conditional")

    def test_an_arriving_message_still_publishes_only_when_it_fired(self):
        """The two rules stay separate: the old one is unchanged."""
        app = generate_sources(document())["src/app.rs"]
        dispatch = app[app.index("fn dispatch<S: Sink>"):]
        dispatch = dispatch[:dispatch.index("\n    }")]
        self.assertIn("if self.react(event)", dispatch)

    def test_the_oracle_ticks_too(self):
        """Otherwise the model cannot say what a live node will send, and the
        live view has nothing to sit beside."""
        run = oracle()
        frames = [run.tick("sample") for _ in range(3)]
        self.assertEqual([1, 1, 1], [len(f) for f in frames],
                         "one sample per tick, whether or not anything moved")
        self.assertEqual([0, 1, 2], [f[0]["seq"] for f in frames],
                         "the sequence has to advance, or two samples are one")
        self.assertEqual(150.0, run.uptime_ms)

    def test_ticking_an_event_no_timer_raises_is_refused(self):
        with self.assertRaises(DeviceError) as caught:
            oracle().tick("arrived")
        self.assertIn("no timer raises", str(caught.exception))

    def test_a_timer_counts_as_raising_the_compute_event(self):
        """`uncaused-compute` looked only at message bindings, and so encoded
        the thing that was actually true -- that nothing drove the timers --
        as if it were a rule about the model."""
        self.assertEqual([], validate_document(document()))
        doc = document()
        doc.device.timers = []
        codes = {f.code for f in validate_document(doc)}
        self.assertIn("uncaused-compute", codes)


class TestTuning(unittest.TestCase):
    def test_only_declared_parameters_get_a_setter(self):
        """A part that accepted a write to anything would have a surface
        nobody could review."""
        blocks = generate_sources(document())["src/blocks.rs"]
        self.assertIn(f"pub fn {tunable_setter('lp', 'a')}", blocks)
        self.assertIn(f"pub fn {tunable_setter('trim', 'k')}", blocks)
        # `initial` is a parameter of `lp` and is not declared tunable.
        self.assertNotIn(tunable_setter("lp", "initial"), blocks)

    def test_the_firmware_writes_them_from_the_declared_channel(self):
        app = generate_sources(document())["src/app.rs"]
        self.assertIn("self.blocks.set_lp_a(message.alpha);", app)
        self.assertIn("self.blocks.set_trim_k(message.gain);", app)

    def test_a_tuning_frame_raises_no_event(self):
        """It changes the model. The machine is not told anything happened,
        because nothing did: a parameter is not an input."""
        run = oracle()
        before = run.run.state
        self.assertEqual([], run.deliver("sensor.tune", {"alpha": 0.5, "gain": 2.0}))
        self.assertEqual(before, run.run.state)

    def test_tuning_changes_what_the_model_computes(self):
        run = oracle()
        run.retained["raw"] = 10.0
        settled = [run.tick("sample")[0]["filtered"] for _ in range(40)][-1]
        run.deliver("sensor.tune", {"alpha": 0.2, "gain": 3.0})
        after = run.tick("sample")[0]["filtered"]
        self.assertAlmostEqual(settled * 3.0, after, delta=0.2)

    def test_tuning_something_that_is_not_there_is_refused(self):
        run = oracle()
        for block, param in (("nosuch", "a"), ("lp", "nosuch")):
            with self.subTest(block=block, param=param):
                with self.assertRaises(DeviceError):
                    run.tune(block, param, 1.0)

    def test_the_generator_refuses_an_undeclarable_target(self):
        from model_based.codegen import generate_lib_rs
        from model_based.graph import GraphError

        doc = document()
        with self.assertRaises(GraphError) as caught:
            generate_lib_rs(doc.blocks, doc.catalogue(), tunable=(("lp", "nope"),))
        self.assertIn("has no parameter", str(caught.exception))


class TestNodeIdentity(unittest.TestCase):
    def test_a_frame_says_which_node_sent_it(self):
        run = oracle()
        self.assertEqual("sensor_a", run.binding.node)
        names = [n.name for n in run.channels.nodes]
        self.assertEqual(names.index("sensor_a"), run.tick("sample")[0]["node"])

    def test_the_firmware_carries_the_same_ordinal(self):
        doc = document()
        names = [n.name for n in doc.channels.nodes]
        app = generate_sources(doc)["src/app.rs"]
        # The field cast wraps it, so match the literal rather than the shape.
        self.assertIn(f"{names.index('sensor_a')}.0f32", app)
        self.assertIn("node: ", app)

    def test_a_second_node_reports_a_different_one(self):
        """Which is the whole point: two parts, one topic, told apart."""
        raw = json.loads(NODE.read_text(encoding="utf-8"))
        raw["device"]["node"] = "sensor_b"
        other = document_from_dict(raw)
        b = DeviceRun(other.device, other.machines, other.channels, other.blocks,
                      other.catalogue())
        self.assertNotEqual(oracle().tick("sample")[0]["node"],
                            b.tick("sample")[0]["node"])

    def test_several_publishers_are_only_a_warning_without_it(self):
        """`multiple-publishers` says a subscriber cannot tell them apart --
        and carrying `node` is exactly what makes it able to."""
        self.assertEqual([], validate_document(document()))
        raw = json.loads(NODE.read_text(encoding="utf-8"))
        raw["device"]["telemetry"]["fields"]["node"] = "0"
        codes = {f.code for f in validate_document(document_from_dict(raw))}
        self.assertIn("multiple-publishers", codes)

    def test_uptime_puts_the_samples_on_one_timeline(self):
        run = oracle()
        stamps = [run.tick("sample")[0]["uptime_ms"] for _ in range(4)]
        self.assertEqual([50.0, 100.0, 150.0, 200.0], stamps)

    def test_the_firmware_counts_the_same_periods(self):
        """Not a hardware clock: the oracle counts periods, so the two agree
        exactly -- including as they drift, which a clock would not."""
        doc = document()
        app = generate_sources(doc)["src/app.rs"]
        self.assertIn("self.uptime_ms += 50.0;", app)
        self.assertIn("uptime_ms: f32", app)


if __name__ == "__main__":
    unittest.main()
