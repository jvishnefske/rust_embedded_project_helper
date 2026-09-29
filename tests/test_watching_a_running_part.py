"""A board running your model, and a way to see it do so.

The tool could flash a part, check its digest, compare its behaviour -- and
then close the only handle on it and exit, leaving somebody with a node
publishing at 20 Hz into nothing. `screen /dev/ttyUSB0` shows COBS-framed
little-endian binary, which is to say nothing.

The decoder for exactly those frames existed, was tested, and was reachable
only over HTTP: `service.py`'s `/device/live`, whose own docstring says it
answers "what is the part doing", which is the question somebody with a board
on the desk actually has. The command line never called it. Sixth instance of
this project's recurring bug, and the reason `mbsys watch` is thirty lines
around code that was already under test.

The part a terminal emulator can never do: a telemetry field carrying the
runtime variable `state` is an INDEX. `state = 1` is a number to go and look
up; the document knows it is called `alarm`.
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from model_based.project import document_from_dict
from model_based.verify import CARGO, watched

try:
    from model_based import service
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    # `service.py` imports fastapi at module scope, so this is an ordinary
    # absence, not a fault: the two tests below read its source and skip.
    service = None

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"


def load(path: Path = NODE):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def mbsys(*args: str, timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "model_based.system_cli", *args],
        capture_output=True, text=True, timeout=timeout,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": __import__("os").environ["PATH"],
             "HOME": __import__("os").environ.get("HOME", "/tmp")},
        cwd=ROOT)


class TestTheModelIsPutBack(unittest.TestCase):
    """Decoding is not the interesting part; a `screen` session decodes
    nothing but so does a hex dump. Naming what the numbers mean is."""

    def test_a_state_field_carries_the_machines_state_names(self):
        document = load()
        result = watched(document, document.device, b"")
        self.assertEqual({"state": ["nominal", "alarm"]}, result["states"])

    def test_the_premise_that_state_is_an_index(self):
        """If telemetry ever stops carrying the runtime `state`, the mapping
        above is silently about nothing."""
        document = load()
        self.assertEqual("state", document.device.telemetry.fields["state"])

    def test_a_field_that_is_not_a_state_gets_no_names(self):
        document = load()
        result = watched(document, document.device, b"")
        self.assertNotIn("filtered", result["states"])

    def test_a_document_with_no_machine_state_field_has_no_map(self):
        document = load(ROOT / "src" / "model_based" / "example-system.json")
        result = watched(document, document.device, b"")
        for field, names in result["states"].items():
            self.assertTrue(names, field)

    @unittest.skipIf(service is None, "fastapi not installed")
    def test_the_decoder_is_the_one_the_service_uses(self):
        """A second implementation would be a second thing to keep right, and
        the two would disagree in exactly the cases worth watching."""
        import inspect

        self.assertIn("watched", inspect.getsource(service.device_live))


@unittest.skipIf(CARGO is None, "needs cargo to build the host simulator")
class TestWatchingWithoutABoard(unittest.TestCase):
    """It has to work with no hardware, or it cannot be demonstrated, tested,
    or tried by somebody deciding whether to buy a board at all."""

    def test_it_prints_decoded_frames(self):
        done = mbsys("watch", str(NODE), "--frames", "4")
        self.assertEqual(0, done.returncode, done.stderr)
        lines = [ln for ln in done.stdout.splitlines() if ln.strip()]
        self.assertEqual(4, len(lines), done.stdout)
        for line in lines:
            self.assertIn("uptime_ms=", line)
            self.assertIn("seq=", line)

    def test_the_state_is_a_name_not_a_number(self):
        done = mbsys("watch", str(NODE), "--frames", "2")
        self.assertIn("state=nominal", done.stdout, done.stdout)
        self.assertNotIn("state=0", done.stdout)

    def test_the_clock_runs(self):
        """A device that is not running its own timer says nothing, and this
        would pass by printing nothing at all."""
        done = mbsys("watch", str(NODE), "--frames", "3")
        stamps = [float(part.split("=")[1])
                  for line in done.stdout.splitlines() if line.strip()
                  for part in line.split() if part.startswith("uptime_ms=")]
        self.assertEqual(3, len(stamps))
        self.assertEqual(sorted(stamps), stamps)
        self.assertGreater(stamps[-1], stamps[0])

    def test_csv_pipes_somewhere(self):
        done = mbsys("watch", str(NODE), "--frames", "3", "--format", "csv")
        rows = [ln for ln in done.stdout.splitlines() if ln.strip()]
        self.assertEqual(4, len(rows), "a header and three frames")
        self.assertEqual("node,uptime_ms,filtered,readings,state,seq", rows[0])
        self.assertEqual(6, len(rows[1].split(",")))

    def test_json_is_one_object_per_line(self):
        done = mbsys("watch", str(NODE), "--frames", "2", "--format", "json")
        rows = [json.loads(ln) for ln in done.stdout.splitlines() if ln.strip()]
        self.assertEqual(2, len(rows))
        self.assertEqual("nominal", rows[0]["state"])

    def test_the_banner_goes_to_stderr_so_stdout_pipes_clean(self):
        done = mbsys("watch", str(NODE), "--frames", "2", "--format", "csv")
        self.assertIn("sensor.sample", done.stderr)
        self.assertNotIn("#", done.stdout)


class TestItSaysWhyWhenItCannot(unittest.TestCase):
    def test_a_document_with_no_device_points_at_one_that_has(self):
        from model_based.system_cli import STARTER
        path = ROOT / "build" / "no-device.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(STARTER)))
        try:
            done = mbsys("watch", str(path), timeout=120)
        finally:
            path.unlink()
        self.assertEqual(1, done.returncode)
        self.assertIn("no `device` section", done.stderr)
        self.assertIn("mbsys example", done.stderr,
                      "and where to find a document that has one")

    def test_a_device_that_publishes_nothing_says_so(self):
        raw = json.loads(NODE.read_text())
        raw["device"].pop("telemetry")
        path = ROOT / "build" / "mute.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(raw))
        try:
            done = mbsys("watch", str(path), timeout=120)
        finally:
            path.unlink()
        self.assertEqual(1, done.returncode)
        self.assertIn("publishes no telemetry", done.stderr)


class TestTheNeighbouringCommandsPointAtIt(unittest.TestCase):
    """A capability nobody is told about is the bug this whole iteration is
    an instance of. `verify --port` on any model with a timer now flashes,
    refuses the comparison and exits -- leaving the reader in exactly the
    place this command is for."""

    def test_firmware_says_what_to_run_next(self):
        out = ROOT / "build" / "watch-fw"
        done = mbsys("firmware", str(NODE), "-o", str(out), timeout=300)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("mbsys watch", done.stderr)

    def test_the_demo_footer_lists_it(self):
        from model_based import system_cli
        import inspect
        self.assertIn("mbsys watch", inspect.getsource(system_cli.cmd_demo))

    def test_it_is_in_the_subcommand_list(self):
        done = mbsys("--help", timeout=120)
        self.assertIn("watch", done.stdout)


if __name__ == "__main__":
    unittest.main()


class TestTheDeterministicClockReachedEveryCaller(unittest.TestCase):
    """Last iteration gave the simulator a second clock and wired it into
    `verify`. It has three callers. `mbsys equivalence` on the sensor node
    reported DISAGREE -- the host substrate ran the binary on its wall clock
    and the browser substrate flashed over a bridge that did the same -- so
    the command whose entire purpose is "every realisation, one table" said
    the realisations differed, on a shipped example.

    Half-wiring a new option into one of its callers is the same bug this
    project keeps finding. These are source assertions on purpose: the real
    thing takes a cargo build and a browser per document, and a cheap test
    that pins the wiring is what stops it drifting between the slow runs.
    """

    def test_the_host_substrate_asks_for_it(self):
        import inspect

        from model_based import equivalence
        self.assertIn('"--clock=stream"',
                      inspect.getsource(equivalence.observe_host))

    @unittest.skipIf(service is None, "fastapi not installed")
    def test_the_bridge_accepts_it_and_passes_it_to_the_far_end(self):
        """Two assertions now, because the bridge and the far end split apart.

        `device_serial` used to build the virtual device itself, so one source
        assertion covered the whole path. It is now written against `Link` and
        nothing else -- so that the same socket can serve a virtual ESP32, the
        payload loader's virtual host, or Renode -- and the `--clock=stream`
        argument moved into `_virtual_device_link` with the device it belongs
        to.

        The temptation on seeing this break was to drop the second assertion,
        which would have left a test that passes whether or not the parameter
        reaches anything. The wiring is the thing under test, so the test
        follows the wiring: the endpoint must still ACCEPT the parameter, and
        the function it hands off to must still ACT on it.
        """
        import inspect

        endpoint = inspect.getsource(service.device_serial)
        self.assertIn("clock", endpoint,
                      "the endpoint stopped taking a clock parameter")
        self.assertIn("_virtual_device_link(key, clock)", endpoint,
                      "the endpoint takes a clock and no longer passes it on, "
                      "so `&clock=stream` is now silently ignored and the "
                      "comparison path is back on a wall clock")

        far_end = inspect.getsource(service._virtual_device_link)
        self.assertIn("--clock=stream", far_end,
                      "the virtual device is no longer started with the "
                      "deterministic clock, so the number of timer frames "
                      "between two of the script's frames is once again a "
                      "fact about how fast this process happened to run")

    def test_the_editors_verification_path_asks_and_its_live_path_does_not(self):
        editor = (ROOT / "src" / "model_based" / "editor.html").read_text()
        self.assertIn('plan.bridge + "&clock=stream"', editor,
                      "the comparison path needs predictable timers")
        self.assertIn("new BridgePort(plan.bridge)", editor,
                      "and the live view must NOT have them, or a node that "
                      "reports without being asked stops doing so")


@unittest.skipIf(CARGO is None, "needs cargo")
class TestEveryRealisationAgrees(unittest.TestCase):
    """Slow, and the only test that would have caught it."""

    def test_the_sensor_node_agrees_across_substrates(self):
        from model_based.equivalence import equivalence
        document = load()
        self.assertTrue(document.device.timers, "the premise: it has a timer")
        result = equivalence(document, substrates=("oracle", "host"))
        self.assertFalse(result.vacuous, result.table())
        self.assertTrue(result.agree, result.table())


class TestAListenerDoesNotDisturbTheBoard(unittest.TestCase):
    """`watch` opened the port the way a FLASHER does and then reset the part.

    Opening a serial port asserts DTR and RTS by default. On a board with a
    bridge chip that pair is wired to IO0 and EN, so opening it IS a reset;
    on a native USB-serial-JTAG part the reset takes the whole USB device
    down and every handle onto it dies -- including the one `watch` is
    holding. And `verify` derived its reset strategy from the model's
    `interface` while `watch` did not, so a model declaring
    `usb-serial-jtag` got the bridge-chip dance anyway.

    The board is already running. A listener resets nothing and touches no
    control line.
    """

    def test_the_link_is_opened_without_control_lines(self):
        import inspect

        from model_based import system_cli
        source = inspect.getsource(system_cli._watch_link)
        self.assertIn("control_lines=False", source)

    def test_the_serial_branch_does_not_reset(self):
        """The virtual branch still starts its device -- that one is ours to
        start. A board is not."""
        import inspect

        from model_based import system_cli
        source = inspect.getsource(system_cli._watch_link)
        serial_branch = source[source.index("if args.port:"):
                               source.index("if CARGO is None:")]
        self.assertIn("SerialLink", serial_branch)
        self.assertNotIn("reset(", serial_branch)

    def test_the_link_supports_being_opened_quietly(self):
        import inspect

        from model_based.esp_rom import SerialLink
        self.assertIn("control_lines",
                      inspect.signature(SerialLink.__init__).parameters)

    def test_a_flasher_still_asserts_them(self):
        """`verify` is about to write an image and must be able to reset."""
        import inspect

        from model_based import verify
        source = inspect.getsource(verify.verify)
        self.assertIn('strategy = "usb-jtag" if binding.interface', source)

    def test_the_silence_message_does_not_blame_a_timer_that_exists(self):
        """It ended with "a model with no timer only answers when asked",
        which is untrue of the one model anybody will point this at."""
        import inspect

        from model_based import system_cli
        source = inspect.getsource(system_cli.cmd_watch)
        self.assertIn("if not binding.timers", source)


class TestAnUnreachedDeviceIsNotVerified(unittest.TestCase):
    """`--no-build` against a port that does not exist printed VERIFIED and
    exited 0, two lines above "Nothing was connected, so nothing ran"."""

    def test_the_verdict_is_guarded(self):
        import inspect

        from model_based import system_cli
        source = inspect.getsource(system_cli.cmd_verify)
        self.assertIn('nothing_ran = report.device_kind == "none"', source)
        self.assertIn("not nothing_ran", source)

    def test_it_reaches_the_exit_code(self):
        import inspect

        from model_based import system_cli
        source = inspect.getsource(system_cli.cmd_verify)
        verdict = source[source.index("return 0 if report.ok"):]
        self.assertIn("nothing_ran", verdict)
