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
import os
import shutil
import time
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient

    from model_based.service import app as service_app
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    TestClient = None
    service_app = None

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


@unittest.skipIf(TestClient is None, "fastapi not installed")
class TestDecodingAStream(unittest.TestCase):
    """What `/device/live` does with bytes that are not whole frames.

    A reader gets whatever happened to be in the buffer, which is not a whole
    number of messages. The browser holds the tail back until a zero arrives,
    so the server should never see a partial one -- but "should never" is not
    a reason for it to do something bad when it does.
    """

    def setUp(self):
        self.raw = json.loads(NODE.read_text(encoding="utf-8"))
        self.client = TestClient(service_app)

    def stream(self, hex_bytes):
        return self.client.post(
            "/device/live",
            json={"document": self.raw, "observed_hex": hex_bytes}).json()

    def whole(self):
        """Three frames, as the device would send them."""
        run = oracle()
        from model_based.verify import cobs_encode, encode_message

        types = self.raw
        del types
        message = oracle().channels.types_by_name()["Sample"]
        names = [c["name"] for c in self.raw["channels"]["channels"]]
        index = names.index("sensor.sample")
        out = b""
        for _ in range(3):
            values = run.tick("sample")[0]
            out += cobs_encode(bytes([index]) + encode_message(message, values)) + b"\x00"
        return out

    def test_whole_frames_decode(self):
        self.assertEqual(3, len(self.stream(self.whole().hex())["samples"]))

    def test_a_stream_cut_mid_frame_yields_only_the_whole_ones(self):
        """Not two good frames and one made of whatever was there."""
        data = self.whole()
        cut = data[:-4]
        samples = self.stream(cut.hex())["samples"]
        self.assertEqual(2, len(samples))
        self.assertEqual([0, 1], [s["seq"] for s in samples])

    def test_garbage_is_dropped_rather_than_decoded(self):
        self.assertEqual([], self.stream("ffffff00")["samples"])
        self.assertEqual([], self.stream("")["samples"])

    def test_a_device_that_publishes_nothing_is_refused_clearly(self):
        raw = json.loads(NODE.read_text(encoding="utf-8"))
        raw["device"].pop("telemetry")
        body = self.client.post("/device/live",
                                json={"document": raw, "observed_hex": ""})
        self.assertEqual(422, body.status_code)
        self.assertIn("nothing to watch", body.json()["detail"])


CARGO = os.environ.get("CARGO") or shutil.which("cargo")


@unittest.skipIf(CARGO is None, "cargo not on PATH")
@unittest.skipIf(TestClient is None, "fastapi not installed")
class TestARunningNodeEndToEnd(unittest.TestCase):
    """The whole point, against the virtual device.

    The simulator links the same `app`, the same state machine and the same
    wire format as the part; only the peripheral is a pipe. So everything
    below is true of the firmware too, except what a HAL could get wrong.
    """

    @classmethod
    def setUpClass(cls):
        from model_based.verify import artifact, build_pipeline, build_root

        cls.raw = json.loads(NODE.read_text(encoding="utf-8"))
        cls.doc = document()
        report, _, _ = build_pipeline(cls.doc, cls.doc.device, build=True)
        if not all(stage.ok for stage in report.stages):
            raise unittest.SkipTest(
                "; ".join(f"{s.name}: {s.detail}" for s in report.stages if not s.ok))
        cls.binary = artifact(build_root(cls.doc, cls.doc.device), "sim")
        if not cls.binary.exists():
            raise unittest.SkipTest("no simulator binary was produced")
        cls.client = TestClient(service_app)

    def setUp(self):
        from model_based.esp_rom import Application

        self.app = Application(self.binary)
        self.app.start()
        self.addCleanup(self.app.stop)

    def watch(self, seconds=0.35):
        """Whatever the device said on its own, decoded by the server."""
        time.sleep(seconds)
        data = b""
        while True:
            chunk = self.app.read_available()
            if not chunk:
                break
            data += chunk
        body = self.client.post(
            "/device/live",
            json={"document": self.raw, "observed_hex": data.hex()}).json()
        return body["samples"]

    def frame(self, channel, values):
        from model_based.verify import cobs_encode, encode_message

        types = self.doc.channels.types_by_name()
        names = [c.name for c in self.doc.channels.channels]
        message = types[
            next(c.type for c in self.doc.channels.channels if c.name == channel)]
        payload = bytes([names.index(channel)]) + encode_message(message, values)
        return cobs_encode(payload) + b"\x00"

    def test_it_reports_without_being_asked_anything(self):
        """Before this, a node that received no message published nothing.

        There is no stimulus here at all: the device is started and watched.
        """
        samples = self.watch()
        self.assertGreater(len(samples), 4, "a 20 Hz node said almost nothing")
        self.assertEqual([s["seq"] for s in samples],
                         list(range(len(samples))), "frames were dropped")
        stamps = [s["uptime_ms"] for s in samples]
        self.assertEqual(stamps, [50.0 * (i + 1) for i in range(len(stamps))],
                         "the device's clock and the model's disagree")

    def test_every_frame_says_which_node_it_came_from(self):
        names = [n.name for n in self.doc.channels.nodes]
        expected = names.index(self.doc.device.node)
        self.assertTrue(all(s["node"] == expected for s in self.watch()))

    def test_a_gain_changes_while_it_runs(self):
        """External mode, in one test: no rebuild, no reflash.

        Retuning otherwise means regenerating, recompiling and writing the
        part again -- about a minute, which is long enough that nobody tunes a
        loop that way.
        """
        self.app.write(self.frame("sensor.reading", {"raw": 10.0}))
        settled = self.watch(1.0)[-1]["filtered"]
        self.assertAlmostEqual(10.0, settled, delta=0.5,
                               msg="the filter had not converged, so the ratio "
                                   "below would be of two moving numbers")

        tune = self.client.post("/device/tune", json={
            "document": self.raw, "values": {"alpha": 0.2, "gain": 3.0}}).json()
        self.assertEqual({"alpha": "lp.a", "gain": "trim.k"}, tune["writes"])
        self.app.write(bytes.fromhex(tune["frame_hex"]))
        after = self.watch(1.0)[-1]["filtered"]

        self.assertAlmostEqual(3.0, after / settled, delta=0.25,
                               msg=f"{settled} -> {after} is not a tripled gain")

    def test_a_tuning_frame_moves_no_state(self):
        """A parameter is not an input: the machine is not told anything
        happened, because nothing did."""
        before = self.watch()[-1]["state"]
        tune = self.client.post("/device/tune", json={
            "document": self.raw, "values": {"alpha": 0.9, "gain": 1.0}}).json()
        self.app.write(bytes.fromhex(tune["frame_hex"]))
        self.assertEqual(before, self.watch()[-1]["state"])

    def test_the_oracle_predicted_what_the_device_said(self):
        """The claim the whole project rests on, now for a device running on
        its own clock rather than answering a script."""
        run = oracle()
        predicted = [run.tick("sample")[0] for _ in range(5)]
        observed = self.watch()[:5]
        self.assertEqual(len(predicted), len(observed))
        for want, got in zip(predicted, observed):
            self.assertEqual(want, got)
