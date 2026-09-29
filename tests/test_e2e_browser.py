"""From a click in the editor to bytes on a device, in a real browser.

Everything else in the suite tests a layer. This one tests the seam between
all of them, by doing what a person does: open the editor, edit the model,
press the button, and read the result. It is the only test that exercises the
JavaScript -- the SLIP framing, the ROM command packets and the digest check
that will one day be pointed at somebody's board.

The device on the other end is the virtual one, over the bridge, so the
protocol code is genuinely exercised without hardware. What is not exercised
is a real UART and a real part; nothing here can stand in for those.

Skips cleanly without playwright, its browser, or cargo, since all three are
prerequisites the suite must not assume.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - the usual case on a bare machine
    sync_playwright = None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipIf(sync_playwright is None, "playwright not installed")
@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestEditorDrivesTheChain(unittest.TestCase):
    server: subprocess.Popen
    port: int

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        environment = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        cls.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "model_based.service:app",
             "--port", str(cls.port), "--log-level", "warning"],
            env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.5):
                    break
            except OSError:
                if cls.server.poll() is not None:
                    raise unittest.SkipTest("the service would not start (fastapi?)")
                time.sleep(0.2)
        else:
            raise unittest.SkipTest("the service did not come up")

        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch()
        except Exception as exc:  # pragma: no cover - browser not downloaded
            cls.playwright.stop()
            raise unittest.SkipTest(f"no browser: {exc}") from None

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None):
            cls.browser.close()
            cls.playwright.stop()
        cls.server.terminate()
        cls.server.wait(timeout=10)

    def open_editor(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors: list[str] = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on("console",
                lambda m: self.errors.append(m.text) if m.type == "error" else None)
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(800)
        return page

    def test_the_editor_loads_without_a_single_console_error(self):
        page = self.open_editor()
        self.assertIn("Device", page.inner_text("nav"))
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_ui_edit_reaches_the_model_and_is_validated(self):
        """The first link of the chain: a keystroke changes what gets built."""
        page = self.open_editor()
        page.click("nav button:has-text('Equations')")
        page.wait_for_timeout(300)
        page.fill(".card:has-text('DEFINITION') input.mono >> nth=1", "sqrt(-1) +")
        page.wait_for_timeout(700)
        self.assertIn("expected a value", page.inner_text("#exprlive"))
        page.close()

    def test_clicking_verify_runs_the_whole_chain_to_the_device(self):
        """Click the button a person clicks, then read the ledger they read.

        Everything between is real: the server builds the firmware, the page's
        own flasher opens the bridge, syncs, writes 75 KiB in ROM-protocol
        blocks, asks the device for the digest of its own flash, reboots it,
        and exchanges the modelled messages.
        """
        page = self.open_editor()
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        page.click("button:has-text('Verify (virtual device)')")
        page.wait_for_selector(".stage:has-text('Device agrees')", timeout=600_000)
        page.wait_for_function("() => state.ledger && !state.ledger.running",
                               timeout=600_000)

        stages = page.evaluate("() => state.ledger.stages.map(s => [s.name, s.ok])")
        failed = [name for name, ok in stages if not ok]
        self.assertEqual(failed, [], f"stages: {stages}")

        names = [name for name, _ in stages]
        for expected in ("model", "generate", "build-firmware", "image", "connect",
                         "identify", "flash", "verify-flash", "boot", "behaviour"):
            self.assertIn(expected, names)

        evidence = page.evaluate(
            "() => Object.fromEntries(state.ledger.stages.map(s => [s.name, s.evidence]))")
        self.assertEqual(
            evidence["verify-flash"]["device_md5"],
            evidence["verify-flash"]["image_md5"],
            "the device's digest of its own flash must equal the image's",
        )
        rows = evidence["behaviour"]["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(row["match"] for row in rows),
                        [row for row in rows if not row["match"]][:3])
        self.assertEqual(self.errors, [])
        page.close()

    def test_an_insecure_page_blames_the_page_not_the_browser(self):
        """The failure a hosted deployment actually hits.

        Web Serial is gated on a secure context, so a page served over plain
        http from anywhere but localhost has no `navigator.serial` at all.
        Reporting that as "your browser is unsupported" is wrong and
        unactionable -- the browser is fine, the connection is not -- and it is
        the last thing an evaluator sees before closing the tab.
        """
        page = self.open_editor()
        page.add_init_script(
            "Object.defineProperty(window,'isSecureContext',{get:()=>false});")
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(600)
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        reason = page.evaluate("() => serialUnavailable()")
        self.assertIn("secure context", reason)
        self.assertIn("https", reason)
        self.assertNotIn("unsupported", reason.lower())
        self.assertIn("No serial port available", page.inner_text("main"))
        page.close()

    def test_the_board_is_the_primary_action_when_one_can_be_reached(self):
        """ESPHome's lesson: if the point is flashing the thing on your desk,
        that has to be the button, not the fallback."""
        page = self.open_editor()
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        primary = page.eval_on_selector_all(
            ".card:has-text('END-TO-END') button.primary",
            "els => els.map(e => e.textContent.trim())")
        self.assertEqual(primary, ["Flash a real board"])
        page.close()

    def test_a_cancelled_port_chooser_is_not_reported_as_a_fault(self):
        page = self.open_editor()
        message = page.evaluate("""async () => {
            Object.defineProperty(navigator, 'serial', { configurable: true, get: () => ({
                requestPort: async () => { const e = new Error('x'); e.name = 'NotFoundError'; throw e; }
            })});
            try { await new WebSerialPort(115200).open(); return 'no error'; }
            catch (error) { return error.message; }
        }""")
        self.assertIn("no port chosen", message)
        page.close()

    def test_the_page_runs_the_model_itself_and_agrees_with_it(self):
        """The claim the `wasm` substrate deliberately does NOT make.

        `equivalence`'s wasm row runs the module under `wasmtime`, which proves
        THE MODULE matches the model and says nothing about whether the
        editor's hand-written driver drives it correctly. That is this test,
        and it is here rather than there because the browser job does not gate
        pull requests -- a substrate that needed a browser would never gate one
        either.

        Everything between the click and the ledger is real: the server
        compiles the crate to wasm32, the page instantiates the module, feeds
        it the modelled exchange one byte at a time, and reads the frames back
        out of its linear memory.
        """
        page = self.open_editor()
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        page.click("button:has-text('Verify (in this page)')")
        page.wait_for_selector(".stage:has-text('agrees with the model')",
                               timeout=600_000)
        page.wait_for_function("() => state.ledger && !state.ledger.running",
                               timeout=600_000)

        stages = page.evaluate("() => state.ledger.stages.map(s => [s.name, s.ok])")
        self.assertEqual([], [name for name, ok in stages if not ok],
                         f"stages: {stages}")
        names = [name for name, _ in stages]
        for expected in ("model", "generate", "build-wasm", "instantiate",
                         "boot", "behaviour"):
            self.assertIn(expected, names)
        # The stages that would be meaningless for a module are absent rather
        # than faked. There is no chip to identify and nothing is written to
        # flash, and four green ticks saying otherwise would be stages that
        # look like evidence and are not.
        for absent in ("identify", "flash", "verify-flash"):
            self.assertNotIn(absent, names)

        evidence = page.evaluate(
            "() => Object.fromEntries(state.ledger.stages.map(s => [s.name, s.evidence]))")
        self.assertEqual("wasm32-unknown-unknown", evidence["instantiate"]["target"])
        rows = evidence["behaviour"]["rows"]
        self.assertTrue(rows)
        self.assertTrue(all(row["match"] for row in rows),
                        [row for row in rows if not row["match"]][:3])
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_page_can_watch_the_model_run_with_no_board_and_no_bridge(self):
        """"Watch it in this page" — the highest-value half of this.

        No serial port, no websocket, no `websockets` package: the model is
        compiled to WebAssembly and its timers run here.
        """
        # A model with a TIMER, deliberately. The editor's default document
        # declares none, and a node with no clock only speaks when spoken to --
        # so watching it in a tab with nothing else on the wire would correctly
        # show nothing, for ever, and the test would be measuring the wrong
        # thing while looking like a hang.
        document = json.loads(
            (ROOT / "examples" / "sensor-node.json").read_text(encoding="utf-8"))
        page = self.open_editor()
        page.evaluate(
            "(doc) => { state.doc = doc; state.tab = 'device'; render(); }",
            document)
        page.wait_for_timeout(300)
        page.click("button:has-text('Watch it in this page')")
        page.wait_for_function(
            "() => state.live && state.live.frames > 0", timeout=600_000)
        page.evaluate("() => stopLive()")
        page.wait_for_function("() => state.live && !state.live.running",
                               timeout=30_000)
        self.assertIsNone(page.evaluate("() => state.live.error"))
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_page_builds_a_payload_with_pyodide_and_deploys_it(self):
        """The wasm deployment path, end to end, as a person drives it.

        This is the claim the whole payload route exists to make: a model can
        reach a running part with NO CARGO ANYWHERE. The module is emitted by
        Python running in the tab under Pyodide, wrapped in the loader's
        container by the same code the command line uses, written over the
        bridge by the page's own copy of the protocol, and then checked -- by
        asking the far end to hash its own flash, and by sending the telemetry
        to the server to be decoded against the model.

        Every stage below is therefore a different claim, and the reason this
        asserts the whole ledger rather than a final tick is that the
        interesting failures are in the middle: a payload that writes and does
        not instantiate, or one that instantiates and then disagrees.

        Pyodide is fetched from a CDN on the first click, which is why this
        test can take a while and why a network failure here is a skip rather
        than a red: it is not a statement about this project's code. The
        failure it must NOT be lenient about is a stage that ran and was
        wrong.
        """
        page = self.open_editor()
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        page.click("#deploy-virtual-host")
        try:
            page.wait_for_function(
                "() => state.ledger && !state.ledger.running "
                "&& state.ledger.stages.some(s => s.name === 'behaviour')",
                timeout=600_000)
        except Exception as exc:
            # Distinguish "the CDN did not answer" from "the deploy broke".
            # Only the first is a skip, and it has to be decided from what the
            # page actually said rather than from the timeout alone.
            said = " ".join(
                page.evaluate("() => (state.ledger?.stages || [])"
                              ".map(s => String(s.detail || ''))"))
            if "pyodide" in said.lower() or "cdn" in said.lower():
                page.close()
                self.skipTest(f"Pyodide could not be fetched: {said[:200]}")
            page.close()
            raise AssertionError(f"the deploy never finished: {exc}") from None

        stages = page.evaluate("() => state.ledger.stages.map(s => [s.name, s.ok])")
        failed = [name for name, ok in stages if ok is False]
        self.assertEqual(failed, [], f"stages: {stages}")

        names = [name for name, _ in stages]
        self.assertEqual(
            ["model", "wasm", "payload", "connect", "hello", "write",
             "verify-payload", "boot", "behaviour"], names,
            "the deploy ledger must run all nine stages in order; a path that "
            "quietly skips one reports less than it appears to")

        evidence = page.evaluate(
            "() => Object.fromEntries("
            "state.ledger.stages.map(s => [s.name, s.evidence]))")
        # The attestation: the part hashed its OWN flash and got the module
        # the server packed. Comparing the two digests is the whole point of
        # the stage, so the test compares them too rather than trusting a tick.
        self.assertEqual(evidence["verify-payload"]["device_sha256"],
                         evidence["verify-payload"]["module_sha256"])
        rows = evidence["behaviour"]["rows"]
        self.assertTrue(rows, "no telemetry was compared")
        self.assertTrue(all(row["match"] for row in rows),
                        [row for row in rows if not row["match"]][:3])
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_ledger_shows_the_comparison_rather_than_a_verdict(self):
        """A green tick nobody can audit is not evidence."""
        page = self.open_editor()
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(300)
        page.click("button:has-text('Verify (virtual device)')")
        page.wait_for_selector("h2:has-text('Telemetry: the device')", timeout=600_000)
        # `inner_text` renders the CSS, and the table headings are uppercased.
        table = page.inner_text(
            "div:has(> h2:has-text('Telemetry: the device'))").lower()
        self.assertIn("(model)", table)
        self.assertIn("(device)", table)
        self.assertIn("✓", table)
        page.close()


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestTheEditorInABrowser(unittest.TestCase):
    """The editor, driven the way a person drives it.

    Named for the diagram once, and it has long since outgrown that: the
    schedule, the scope, the requirements, the findings panel, what a first
    visit lands on, and asking for a board. Needs no cargo -- nothing here is
    compiled -- so it runs on more machines than the flashing test above.

    On the diagram, which is where it started: anyone can draw boxes and
    wires. The claim being made is narrower and checkable.

    The layout carries the emitted schedule, and a wire that crosses
    a tick boundary is drawn differently from one that does not. Both come from
    the server calling the same `schedule` the generator calls, so this also
    catches the two drifting apart.

    """

    @classmethod
    def setUpClass(cls):
        cls.port = free_port()
        environment = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        cls.server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "model_based.service:app",
             "--port", str(cls.port), "--log-level", "warning"],
            env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.5):
                    break
            except OSError:
                if cls.server.poll() is not None:
                    raise unittest.SkipTest("the service would not start (fastapi?)")
                time.sleep(0.2)
        else:
            raise unittest.SkipTest("the service did not come up")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch()
        except Exception as exc:  # pragma: no cover - browser not downloaded
            cls.playwright.stop()
            raise unittest.SkipTest(f"no browser: {exc}") from None

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None):
            cls.browser.close()
            cls.playwright.stop()
        cls.server.terminate()
        cls.server.wait(timeout=10)

    def open_blocks(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors: list[str] = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on("console",
                lambda m: self.errors.append(m.text) if m.type == "error" else None)
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.click("nav button:has-text('Blocks')")
        page.wait_for_selector(".diagram svg", timeout=15_000)
        page.wait_for_selector("ol.schedule li", timeout=15_000)
        return page

    def test_the_example_control_law_is_drawn_with_no_console_error(self):
        page = self.open_blocks()
        boxes = page.eval_on_selector_all(
            ".diagram text.gid", "nodes => nodes.map(n => n.textContent)")
        # Two model inputs, six blocks, one output.
        self.assertEqual(
            sorted(boxes),
            sorted(["setpoint", "measured", "err", "kp", "integ", "ki", "sum",
                    "sat", "command"]),
            boxes)
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_ordinals_in_the_picture_are_the_lines_of_the_generated_step(self):
        """Not "a" topological order -- the lines the generator will emit.

        A stateful block occupies two of them, so it carries two ordinals. An
        earlier draft of this pane showed one, which read as "the integrator
        runs here" and is exactly the wrong thing to tell a controls engineer.
        """
        page = self.open_blocks()
        drawn = page.evaluate("""() => {
            const out = {};
            for (const g of document.querySelectorAll('.diagram svg g')) {
                const id = g.querySelector('text.gid');
                const ord = g.querySelector('text.gord');
                if (id && ord) out[id.textContent] = ord.textContent;
            }
            return out;
        }""")
        emitted = page.evaluate("() => state.schedule.emitted")
        expected = {}
        for line, entry in enumerate(emitted, 1):
            expected.setdefault(entry["block"], []).append(str(line))
        self.assertEqual(drawn, {k: "\u00b7".join(v) for k, v in expected.items()})

        # The integrator is read before anything runs and written after
        # everything does -- the whole reason it can sit inside a loop.
        self.assertEqual(drawn["integ"], "1\u00b77", drawn)
        self.assertEqual(emitted[0], {"block": "integ", "phase": "read"})
        self.assertEqual(emitted[-1], {"block": "integ", "phase": "update"})
        self.assertEqual(drawn["sat"], "6", drawn)
        page.close()

    def test_both_sides_of_the_integrator_are_marked_and_say_which(self):
        """The distinction the whole diagram exists to make.

        Every wire that touches a block holding state crosses a tick boundary,
        and the two sides cross it in opposite directions: what comes out is a
        tick old, what goes in is stored for next time. Drawn the same as the
        rest, the picture would be no better than the one on the whiteboard;
        drawn the same as each other, it would answer the wrong question.
        """
        page = self.open_blocks()
        dashed = page.eval_on_selector_all(
            ".diagram path.wire.delayed title", "n => n.map(t => t.textContent)")
        plain = page.eval_on_selector_all(
            ".diagram path.wire:not(.delayed) title", "n => n.map(t => t.textContent)")
        self.assertEqual(sorted(dashed), [
            "err.y → integ.u (stored now, visible next tick)",
            "integ.y → ki.u (last tick's value)",
        ])
        self.assertEqual(len(plain), 7, plain)
        self.assertTrue(all("tick" not in text for text in plain), plain)
        page.close()

    def test_a_wire_is_not_drawn_through_a_block_it_does_not_touch(self):
        """`setpoint -> err` used to pass straight through the integrator.

        A line that enters one edge of a box and leaves the other reads as a
        connection, and on a control diagram a connection that is not there is
        the most expensive kind of wrong. Boundary nodes are placed next to
        what they touch so the long horizontal runs do not happen.
        """
        page = self.open_blocks()
        crossings = page.evaluate("""() => {
            const svg = document.querySelector('.diagram svg');
            const boxes = [...svg.querySelectorAll('rect')].map(r => ({
                id: r.parentNode.querySelector('text.gid').textContent,
                x: +r.getAttribute('x'), y: +r.getAttribute('y'),
                w: +r.getAttribute('width'), h: +r.getAttribute('height'),
            }));
            const bad = [];
            for (const path of svg.querySelectorAll('path.wire')) {
                const label = path.querySelector('title').textContent;
                const ends = label.split(' → ').map(s => s.split('.')[0]
                    .replace('(model)', ''));
                const total = path.getTotalLength();
                for (let i = 1; i < total; i += 2) {
                    const p = path.getPointAtLength(i);
                    for (const b of boxes) {
                        if (ends.includes(b.id)) continue;
                        // Well inside, not merely grazing a rounded corner.
                        if (p.x > b.x + 3 && p.x < b.x + b.w - 3 &&
                            p.y > b.y + 3 && p.y < b.y + b.h - 3) {
                            bad.push(`${label} crosses ${b.id}`);
                        }
                    }
                }
            }
            return [...new Set(bad)];
        }""")
        self.assertEqual(crossings, [])
        page.close()

    def test_declaring_a_second_rate_changes_the_picture_and_the_schedule(self):
        """A rate typed in the table has to survive the round trip.

        The API dropped `rate_hz` silently until this iteration: the graph still
        scheduled, still generated and still compiled -- as a single-rate model,
        which is the kind of wrong answer that gets believed. This is the test
        that would have caught it, driven the way a person would drive it.

        Two rates, not one: a lone declared rate becomes the base clock and
        divides nothing, so a single edit would have passed against the bug.
        """
        page = self.open_blocks()

        def rate(row_index, block_id, value):
            row = page.locator(".card:has-text('Blocks') tbody tr").nth(row_index)
            self.assertEqual(row.locator("input.mono").first.input_value(), block_id)
            row.locator("input[type=number]").last.fill(value)

        rate(0, "err", "100")
        rate(1, "kp", "10")
        page.wait_for_function(
            "() => state.schedule && state.schedule.every "
            "&& state.schedule.every.kp === 10", timeout=15_000)

        self.assertIn("every 10", page.inner_text(".diagram"))
        self.assertIn("every 10", page.inner_text("ol.schedule"))
        # And the crossing it now needs is named rather than quietly generated.
        schedule_card = page.inner_text(".card:has-text('Schedule')")
        self.assertIn("rate-mismatch", schedule_card)
        self.assertIn("different rates", schedule_card)
        self.assertEqual(self.errors, [])
        page.close()

    def test_looking_at_the_tab_does_not_change_the_document(self):
        """A tab visit is not an edit.

        The pane needs an object to bind its tables to, and the lazy way to get
        one is to write an empty `blocks` section into the document. Then a
        model that never had a block diagram acquires one by being looked at,
        and it turns up in the next `git diff` as a change nobody made -- in a
        tool whose whole pitch is that the model is text you can review.
        """
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("""() => {
            state.doc = { name: "no-blocks", equations: [], machines: [] };
            render();
        }""")
        page.click("nav button:has-text('Blocks')")
        page.wait_for_selector(".card:has-text('Blocks')")
        page.wait_for_timeout(600)
        self.assertNotIn("blocks", page.evaluate("() => Object.keys(state.doc)"))

        # ...and it attaches the moment there is something to hold.
        page.click(".card:has-text('Blocks') button:has-text('+ Add')")
        page.wait_for_timeout(300)
        self.assertIn("blocks", page.evaluate("() => Object.keys(state.doc)"))
        self.assertEqual(page.evaluate("() => state.doc.blocks.blocks.length"), 1)
        page.close()

    def test_no_wire_is_drawn_outside_the_canvas(self):
        """A routed wire turning back to the first column needs room to turn.

        Without it the path ran to a negative x, so the arrowhead closing the
        feedback loop was clipped off the left edge -- the one wire on the
        diagram whose whole job is to be noticed.
        """
        page = self.open_blocks()
        outside = page.evaluate("""() => {
            const svg = document.querySelector('.diagram svg');
            const w = +svg.getAttribute('width'), h = +svg.getAttribute('height');
            const bad = [];
            for (const path of svg.querySelectorAll('path.wire')) {
                const box = path.getBBox();
                if (box.x < 0 || box.y < 0 || box.x + box.width > w ||
                    box.y + box.height > h) {
                    bad.push(path.querySelector('title').textContent);
                }
            }
            return bad;
        }""")
        self.assertEqual(outside, [])
        page.close()

    def scope(self, page):
        page.wait_for_selector(".plot svg path.series", timeout=15_000)
        return page.eval_on_selector_all(
            ".plot path.series title", "n => n.map(t => t.textContent)")

    def test_the_scope_plots_a_step_response_without_a_board(self):
        """The loop a controls engineer actually works in: edit, run, look.

        Before this, finding out whether a control law did anything sensible
        meant flashing a part -- a long way round for "is the sign right".
        """
        page = self.open_blocks()
        # The model's interface, under the names it declared -- not the block
        # that currently happens to feed the output.
        self.assertEqual(sorted(self.scope(page)),
                         ["command", "in:measured", "in:setpoint"])
        trace = page.evaluate("() => state.trace.series.command")
        self.assertEqual(trace[0], 0.0)
        self.assertGreater(trace[-1], trace[10], "the integrator never accumulated")
        self.assertEqual(self.errors, [])
        page.close()

    def axis_labels(self, page):
        return page.eval_on_selector_all(
            ".plot text.axis", "n => n.map(t => t.textContent)")

    def test_editing_the_stimulus_changes_the_plot(self):
        """Typing in the box has to move the plot, or it is a decoration.

        Note where the change shows. Below saturation the controller is
        linear, so doubling the input doubles every signal -- and against an
        auto-scaled axis the curve is pixel for pixel the same. What moves is
        the scale. Asserting on the path would have been asserting the wrong
        thing, and passing it by accident on a model that happened to be
        non-linear.
        """
        page = self.open_blocks()
        row = page.locator(".card:has-text('SCOPE') tbody tr").first
        self.assertEqual(row.locator("td").first.inner_text(), "setpoint")

        # Both amplitudes are set here rather than inherited from the example,
        # whose stimulus drives the controller into saturation on purpose --
        # and a saturated response is not linear, so it would not double.
        row.locator("input").fill("t < 0.05 ? 0.0 : 0.02")
        page.wait_for_function(
            "() => state.trace && Math.max(...state.trace.series.command) < 0.5",
            timeout=15_000)
        before = page.evaluate("() => Math.max(...state.trace.series.command)")
        before_labels = self.axis_labels(page)

        row.locator("input").fill("t < 0.05 ? 0.0 : 0.04")
        page.wait_for_function(
            "() => Math.max(...state.trace.series.command) > %r" % (before * 1.5),
            timeout=15_000)

        after = page.evaluate("() => Math.max(...state.trace.series.command)")
        self.assertAlmostEqual(after, before * 2, places=3,
                               msg="doubling the step should double the response")
        self.assertNotEqual(self.axis_labels(page), before_labels,
                            "the axis did not follow the data")
        page.close()

    def test_a_stimulus_the_plot_cannot_scale_away_still_shows(self):
        """A shape change, not an amplitude change, must reach the curve."""
        page = self.open_blocks()
        before = page.get_attribute(".plot path.series", "d")
        page.locator(".card:has-text('SCOPE') tbody tr").first.locator(
            "input").fill("sin(6.28318 * t)")
        page.wait_for_function(
            "() => Math.min(...state.trace.series['in:setpoint']) < -0.5",
            timeout=15_000)
        self.assertNotEqual(page.get_attribute(".plot path.series", "d"), before)
        page.close()

    def test_the_stimulus_is_saved_into_the_scenario(self):
        """So `mbsys simulate` reproduces this plot instead of approximating it.

        A stimulus that lived only in the browser would make every trace a
        thing somebody saw once, which is not something CI can check. It goes
        into the selected scenario, which is the only place a stimulus lives --
        a scope playing with one signal while the checks run against another
        is how a plot and a verdict come to disagree.
        """
        page = self.open_blocks()
        page.locator(".card:has-text('SCOPE') tbody tr").first.locator(
            "input").fill("sin(6.28318 * t)")
        page.wait_for_timeout(900)
        current = page.evaluate("() => state.sim.scenario")
        self.assertEqual(
            page.evaluate("(id) => state.doc.scenarios.find(s => s.id === id)"
                          ".stimulus.setpoint", current),
            "sin(6.28318 * t)")
        stored = page.evaluate(
            "(id) => JSON.parse(localStorage.getItem(STORAGE_KEY))"
            ".scenarios.find(s => s.id === id).stimulus.setpoint", current)
        self.assertEqual(stored, "sin(6.28318 * t)")
        self.assertIsNone(
            page.evaluate("() => state.doc.blocks.stimulus"),
            "the graph must not keep a second copy of the stimulus")
        page.close()

    def test_a_stimulus_that_does_not_parse_says_so(self):
        """Rather than leaving the last good plot up, which reads as agreement."""
        page = self.open_blocks()
        page.locator(".card:has-text('SCOPE') tbody tr").first.locator(
            "input").fill("t +")
        page.wait_for_selector(".card:has-text('SCOPE') p.bad", timeout=15_000)
        self.assertIn("expected a value",
                      page.inner_text(".card:has-text('SCOPE') p.bad"))
        page.close()

    def test_the_legend_shows_and_hides_a_signal(self):
        """The intermediate signals are what say why, and there are too many
        of them to show by default."""
        page = self.open_blocks()
        self.assertNotIn("integ", self.scope(page))
        page.click(".card:has-text('SCOPE') button.chip:has-text('integ')")
        page.wait_for_timeout(400)
        self.assertIn("integ", self.scope(page))
        page.click(".card:has-text('SCOPE') button.chip:has-text('integ')")
        page.wait_for_timeout(400)
        self.assertNotIn("integ", self.scope(page))
        page.close()

    def test_the_requirements_card_shows_both_as_met(self):
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('REQUIREMENTS') td:has-text('met')",
                               timeout=15_000)
        # The card heading is upper-cased by the stylesheet.
        card = page.inner_text(".card:has-text('REQUIREMENTS')").lower()
        self.assertIn("all 5 met", card)
        self.assertNotIn("not met", card)
        # The id is editable now, so it is a field value rather than text.
        ids = page.eval_on_selector_all(
            "#requirements tbody tr td:first-child input", "n => n.map(i => i.value)")
        self.assertIn("REQ-COMMAND-LIMIT", ids)
        self.assertEqual(
            "met by 1 check",
            page.inner_text('[data-verdict="req:REQ-COMMAND-LIMIT"]'))
        self.assertEqual(self.errors, [])
        page.close()

    def test_widening_the_saturation_limit_breaks_a_requirement_in_the_ui(self):
        """The regression a person actually causes, caused the way they cause it.

        Raising a saturation bound while tuning is an ordinary edit that
        silently breaks a safety requirement about actuator range. Typing it
        into the table has to turn the requirement red and mark the sample
        that broke it, or the card is decoration.
        """
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('REQUIREMENTS')", timeout=15_000)

        row = page.locator(".card:has-text('BLOCKS') tbody tr").filter(
            has=page.locator("select")).nth(5)
        self.assertEqual(row.locator("input.mono").first.input_value(), "sat")
        # `hi`, the second of the Saturate block's two parameters.
        row.locator("input[type=number]").nth(1).fill("100")

        page.wait_for_selector(".card:has-text('REQUIREMENTS') span:has-text('NOT MET')",
                               timeout=15_000)
        card = page.inner_text(".card:has-text('REQUIREMENTS')").lower()
        self.assertIn("1 of 5 not met", card)
        self.assertIn("is false", card, "it should name the sample that broke it")

        marked = page.eval_on_selector_all(
            ".plot circle.violation-dot title", "n => n.map(t => t.textContent)")
        self.assertEqual(len(marked), 1, marked)
        self.assertIn("within-actuator-range", marked[0])
        page.close()

    def test_a_scenario_that_does_not_exercise_a_requirement_says_so(self):
        """A verdict is only ever about the run on screen.

        `responds-to-a-step` is scoped to two of the three scenarios. Under
        the third, the requirement it verifies is neither met nor broken --
        it is unasked, and a card that showed the last green verdict, or
        nothing at all, would be claiming coverage this run does not have.
        """
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('REQUIREMENTS') td:has-text('met')",
                               timeout=15_000)
        self.assertEqual("met by 1 check",
                         page.inner_text('[data-verdict="req:REQ-STEP-RESPONSE"]'))

        page.click(".card:has-text('SCOPE') button.chip:text-is('step-down')")
        page.wait_for_function(
            """() => document.querySelector('[data-verdict="req:REQ-STEP-RESPONSE"]')
                       .textContent.includes("not asked")""", timeout=20_000)
        cell = page.locator('[data-verdict="req:REQ-STEP-RESPONSE"]')
        self.assertEqual("not asked in step-down", cell.inner_text())
        self.assertEqual([], cell.locator("span.warn").all(),
                         "a scope somebody chose is not a hole to warn about")
        card = page.inner_text(".card:has-text('REQUIREMENTS')").lower()
        self.assertIn("all 4 met", card, "the summary counts only what was asked")
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_block_kind_authored_here_reaches_the_plot(self):
        """The whole point of a document defining its own kind.

        The stock catalogue has no discontinuity in it, so a deadband cannot
        be built from the nine blocks at all. Writing one has to make it
        appear in the palette, schedule like a builtin, and change the trace
        -- if the simulator ignored it there would be nothing to look at, and
        if the palette ignored it there would be nothing to place.
        """
        page = self.open_blocks()
        page.wait_for_selector("#kindeditor", timeout=15_000)
        page.click("#kindeditor button:has-text('+ Add')")
        page.wait_for_timeout(300)
        page.evaluate("""() => {
            const kind = state.doc.blockKinds.at(-1);
            kind.name = "Deadband";
            kind.inputs = ["u"]; kind.outputs = ["y"]; kind.params = ["width"];
            kind.step = "fabs(u) < width ? 0.0 : u";
            touch({ rerender: true });
        }""")
        page.wait_for_timeout(300)

        # It is offered exactly like a builtin.
        options = page.eval_on_selector_all(
            ".card:has-text('BLOCKS') tbody tr select option",
            "n => n.map(o => o.value)")
        self.assertIn("Deadband", options)

        # Placing it where the controller's output is read has to change what
        # the trace says, and the schedule has to find a place for it.
        page.evaluate("""() => {
            const graph = state.doc.blocks;
            graph.blocks.push({id: "band", kind: "Deadband", params: {width: 0.9}});
            for (const c of graph.connections) {
                if (c.source.block === "sat") c.source = {block: "band", port: "y"};
            }
            graph.connections.push({source: {block: "sat", port: "y"},
                                    target: {block: "band", port: "u"}});
            touch({rerender: true});
        }""")
        page.wait_for_function(
            """() => (state.trace && state.trace.series
                      && state.trace.series.band !== undefined)""", timeout=20_000)
        band = page.evaluate("() => state.trace.series.band")
        self.assertTrue(any(v == 0.0 for v in band),
                        "the deadband should zero the small values")
        self.assertTrue(any(abs(v) > 0.9 for v in band), band[:8])
        self.assertIn("band", page.inner_text("ol.schedule"))
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_kind_that_shadows_a_stock_block_is_reported(self):
        """Silently redefining Gain would make every diagram unreadable."""
        page = self.open_blocks()
        page.wait_for_selector("#kindeditor", timeout=15_000)
        page.evaluate("""() => {
            state.doc.blockKinds = [{name: "Gain", inputs: ["u"], outputs: ["y"],
                                     step: "u"}];
            touch({rerender: true});
        }""")
        page.wait_for_selector("text=shadows", timeout=20_000)
        page.close()

    def test_a_requirement_no_check_verifies_is_called_out(self):
        """Silence about an unverified requirement is how it stays that way."""
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('REQUIREMENTS')", timeout=15_000)
        page.evaluate("""() => {
            state.doc.requirements.push({id: "REQ-ORPHAN", text: "Nobody checks."});
            touch({rerender: true});
        }""")
        cell = page.locator('[data-verdict="req:REQ-ORPHAN"]')
        cell.wait_for(timeout=15_000)
        self.assertEqual("no check asks", cell.inner_text())
        self.assertTrue(cell.locator("span.warn").count(),
                        "a requirement nothing verifies anywhere is a hole")
        self.assertEqual("REQ-ORPHAN", cell.locator("xpath=../td[1]/input").input_value(),
                         "the callout has to sit on the row it is about")
        page.close()

    def test_a_failed_requirement_is_visibly_red_not_merely_present(self):
        """Asserting an element exists is not asserting a person can see it.

        An earlier version of the card marked failures with a class that had
        no stylesheet rule behind it, so "NOT MET" rendered in the body colour
        and the tests -- which checked for the element -- all passed.
        """
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('REQUIREMENTS')", timeout=15_000)
        row = page.locator(".card:has-text('BLOCKS') tbody tr").filter(
            has=page.locator("select")).nth(5)
        row.locator("input[type=number]").nth(1).fill("100")
        page.wait_for_selector(".card:has-text('REQUIREMENTS') span:has-text('NOT MET')",
                               timeout=15_000)

        colours = page.evaluate("""() => {
            const body = getComputedStyle(document.body).color;
            const of = (sel) => getComputedStyle(document.querySelector(sel)).color;
            return {
                body,
                failed: of("#checks span.bad"),
                passed: of("#checks span.ok"),
            };
        }""")
        self.assertNotEqual(colours["failed"], colours["body"],
                            "a failed requirement is the body colour")
        self.assertNotEqual(colours["failed"], colours["passed"],
                            "met and not-met render identically")
        page.close()

    def test_the_machine_pane_shows_what_it_reads_from_the_graph(self):
        page = self.browser.new_page(viewport={"width": 1300, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.click("nav button:has-text('State machines')")
        page.wait_for_selector(".card:has-text('READS FROM THE BLOCK DIAGRAM')",
                               timeout=15_000)
        card = page.locator(".card:has-text('READS FROM THE BLOCK DIAGRAM')")
        self.assertEqual(card.locator("select").first.input_value(), "command")
        self.assertEqual(self.errors, [])
        page.close()

    def test_reading_something_the_graph_does_not_produce_is_called_out(self):
        """It would compile, read zero forever, and take whichever branch zero
        happens to select -- so it has to be visible where it is typed."""
        page = self.browser.new_page(viewport={"width": 1300, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("""() => {
            state.doc.machines[0].inputs = ["nonesuch"];
            state.tab = "machines";
            touch({rerender: true});
        }""")
        page.wait_for_selector(".card:has-text('READS FROM THE BLOCK DIAGRAM') p.bad",
                               timeout=15_000)
        warning = page.inner_text(
            ".card:has-text('READS FROM THE BLOCK DIAGRAM') p.bad")
        self.assertIn("nonesuch", warning)
        self.assertIn("read zero forever", warning)
        page.close()

    BIG_CHAINS, BIG_LINKS = 12, 5

    def big_document(self):
        """A plausible mid-size model: parallel conditioning chains into a mixer.

        Every model in this project is eight blocks or fewer. A tool that
        becomes unusable at real size is a demo, and the way that failure
        hides is that every test on the small models passes.
        """
        blocks, connections = [], []
        for chain in range(self.BIG_CHAINS):
            previous = None
            for link in range(self.BIG_LINKS):
                bid = f"c{chain}_b{link}"
                stateful = link == 2
                blocks.append({
                    "id": bid,
                    "kind": "Integrator" if stateful else "Gain",
                    "params": ({"dt": 0.01, "initial": 0.0} if stateful
                               else {"k": 1.0 + chain * 0.1}),
                })
                connections.append({
                    "source": ({"block": None, "port": f"u{chain}"} if previous is None
                               else {"block": previous, "port": "y"}),
                    "target": {"block": bid, "port": "u"},
                })
                previous = bid
            connections.append({
                "source": {"block": previous, "port": "y"},
                "target": ({"block": "mix", "port": "a" if chain == 0 else "b"}
                           if chain < 2 else {"block": f"sum{chain}", "port": "b"}),
            })
        blocks.append({"id": "mix", "kind": "Sum"})
        previous = "mix"
        for chain in range(2, self.BIG_CHAINS):
            blocks.append({"id": f"sum{chain}", "kind": "Sum"})
            connections.append({"source": {"block": previous, "port": "y"},
                                "target": {"block": f"sum{chain}", "port": "a"}})
            previous = f"sum{chain}"
        connections.append({"source": {"block": previous, "port": "y"},
                            "target": {"block": None, "port": "total"}})
        return {
            "name": "big", "equations": [], "machines": [],
            "blocks": {"name": "big",
                       "inputs": [f"u{c}" for c in range(self.BIG_CHAINS)],
                       "outputs": ["total"], "blocks": blocks,
                       "connections": connections},
            "scenarios": [{"id": "all-on", "steps": 60, "dt": 0.01,
                           "stimulus": {f"u{c}": "1.0"
                                        for c in range(self.BIG_CHAINS)}}],
        }

    def open_big(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1100})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on("console",
                lambda m: self.errors.append(m.text) if m.type == "error" else None)
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("(d) => { state.doc = d; state.tab = 'blocks'; render(); }",
                      self.big_document())
        page.wait_for_selector(".diagram svg", timeout=30_000)
        # The schedule of a big model is folded away, so its rows are absent
        # until somebody asks for them. The header is what is always there.
        page.wait_for_selector("h2.folder:has-text('Schedule')", timeout=30_000)
        return page

    def test_a_seventy_block_model_draws_without_an_error(self):
        page = self.open_big()
        graph = self.big_document()["blocks"]
        expected = len(graph["blocks"]) + len(graph["inputs"]) + len(graph["outputs"])
        self.assertGreater(len(graph["blocks"]), 60, "the premise: this is big")
        drawn = page.eval_on_selector_all(".diagram text.gid", "n => n.length")
        self.assertEqual(drawn, expected, "every block and boundary port is drawn")
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_tables_fold_away_at_this_size_and_the_evidence_does_not(self):
        """Seventy blocks put fourteen screens of table under the diagram.

        The tables are how the model is EDITED; the diagram, the trace and the
        verdicts are how it is understood, and somebody who has just opened a
        real model is doing the second. So the lists that grow without bound
        fold, saying how much is inside them, and everything that answers
        "what does this model do" stays where it was.
        """
        page = self.open_big()
        folded = page.eval_on_selector_all(
            "h2.folder", """n => n.map(h => [h.querySelector('.foldtitle').textContent,
                                             h.querySelector('button.fold').textContent,
                                             h.querySelector('.count').textContent])""")
        by_title = {title: (arrow, count) for title, arrow, count in folded}
        for title in ("Blocks", "Connections", "Schedule"):
            self.assertIn(title, by_title)
            arrow, count = by_title[title]
            self.assertEqual("\u25b8", arrow, f"{title} should start folded")
            # A fold may hide the rows; it may not hide how many there are.
            self.assertRegex(count, r"^\d+ \w+s$", title)
        self.assertEqual(0, page.eval_on_selector_all("ol.schedule li", "n => n.length"))

        # The evidence is untouched.
        self.assertTrue(page.is_visible(".diagram svg"))
        self.assertTrue(page.is_visible(".card:has-text('REQUIREMENTS')"))

        pane = page.evaluate("""() => [...document.querySelectorAll('.card')]
            .filter(c => c.offsetParent)
            .reduce((a, c) => a + c.getBoundingClientRect().height, 0)""")
        self.assertLess(pane, 6000, f"{pane}px is still a wall of table")

        # And it opens when asked, which is the other half of a fold.
        page.click("h2.folder:has-text('Schedule') button.fold")
        page.wait_for_selector("ol.schedule li", timeout=15_000)
        self.assertGreater(
            page.eval_on_selector_all("ol.schedule li", "n => n.length"), 60)
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_small_model_hides_nothing(self):
        """A fold that fires on the example would be a regression dressed up
        as a feature: eight blocks fit, and hiding them costs a click for
        nothing."""
        page = self.open_blocks()
        arrows = page.eval_on_selector_all(
            "h2.folder button.fold", "n => n.map(b => b.textContent)")
        self.assertTrue(arrows)
        self.assertEqual({"\u25be"}, set(arrows), "nothing should be folded here")
        self.assertGreater(
            page.eval_on_selector_all("ol.schedule li", "n => n.length"), 0)
        page.close()

    def test_a_big_diagram_does_not_push_the_page_off_the_bottom(self):
        """It is a view of the model, not the whole pane."""
        page = self.open_big()
        box = page.evaluate("""() => {
            const d = document.querySelector('.diagram');
            const svg = d.querySelector('svg');
            return { shown: d.clientHeight, drawn: +svg.getAttribute('height'),
                     scrolls: d.scrollHeight > d.clientHeight };
        }""")
        self.assertGreater(box["drawn"], box["shown"], "the premise: it is tall")
        self.assertTrue(box["scrolls"], "it should scroll rather than expand")
        self.assertLess(box["shown"], 900, box)
        page.close()

    def port_handle(self, page, side, block, name):
        """The handle for one port, addressed the way the wire is."""
        return page.locator(f'.diagram circle.hit[data-port="{side}:{block or ""}.{name}"]')

    COMPOSED = ROOT / "examples" / "attitude-composed.json"

    def open_composed(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("(text) => { state.doc = JSON.parse(text); "
                      "state.sim = {scenario: 'roll-step', show: []}; "
                      "showTab('blocks'); touch({rerender: true}); }",
                      self.COMPOSED.read_text(encoding="utf-8"))
        page.wait_for_selector("#whichgraph", timeout=20_000)
        page.wait_for_timeout(600)
        return page

    def test_a_composite_is_one_block_in_the_model(self):
        """Eight instances where the flat model has seventy-one blocks.

        An instance has to be drawn, wired and parameterised exactly like a
        builtin, because how it is DEFINED is none of the diagram's business.
        """
        page = self.open_composed()
        drawn = page.eval_on_selector_all(
            ".diagram text.gid", "n => n.map(t => t.textContent)")
        self.assertIn("roll", drawn)
        self.assertIn("m1", drawn)
        self.assertNotIn("roll_p", drawn, "the interior is not in this view")
        # Its ports come from the composite, so a wire can be drawn to one.
        self.assertTrue(page.locator(
            '.diagram circle.hit[data-port="in:roll.gyro"]').count())
        kinds = page.eval_on_selector_all(
            ".card:has-text('BLOCKS') tbody tr select option", "n => n.map(o => o.value)")
        self.assertIn("RateAxis", kinds)
        self.assertEqual(self.errors, [])
        page.close()

    def test_stepping_into_a_composite_edits_it_with_the_same_cards(self):
        """A composite has the shape of the model -- inputs, outputs, blocks,
        connections -- so this is a switch, not a second editor."""
        page = self.open_composed()
        page.click("#whichgraph .chip:has-text('RateAxis')")
        page.wait_for_timeout(800)

        self.assertEqual("RateAxis", page.evaluate("() => state.editing"))
        drawn = page.eval_on_selector_all(
            ".diagram text.gid", "n => n.map(t => t.textContent)")
        for inner in ("db", "filt", "err", "acc", "cmd", "gyro", "demand"):
            self.assertIn(inner, drawn)
        # The scope and the verdicts are about the system, and a composite is
        # not run on its own.
        self.assertEqual(0, page.locator(".card:has-text('SCOPE')").count())
        self.assertEqual(0, page.locator("#requirements").count())

        # A parameter inside a composite is an expression over its own.
        values = page.eval_on_selector_all(
            ".card:has-text('BLOCKS') tbody input.mono", "n => n.map(i => i.value)")
        self.assertIn("band", values, values[:12])
        self.assertIn("-kd / dt", values, values[:20])

        page.click("#whichgraph .chip:has-text('attitude')")
        page.wait_for_timeout(600)
        self.assertIsNone(page.evaluate("() => state.editing"))
        self.assertTrue(page.locator(".card:has-text('SCOPE')").count())
        self.assertEqual(self.errors, [])
        page.close()

    def test_editing_a_composite_changes_every_instance(self):
        """That is what makes it worth having, and what makes it dangerous."""
        page = self.open_composed()
        page.click("#whichgraph .chip:has-text('MotorMix')")
        page.wait_for_timeout(600)
        page.evaluate("""() => {
            const graph = graphOf();
            graph.blocks.find(b => b.id === "lim").params.hi = 0.9;
            touch({rerender: true});
        }""")
        page.wait_for_timeout(500)
        limits = page.evaluate("""() => state.doc.composites
            .find(c => c.name === 'MotorMix').blocks
            .find(b => b.id === 'lim').params.hi""")
        self.assertEqual(0.9, limits)
        # Four instances, one definition: the document says it once.
        self.assertEqual(4, page.evaluate("""() => state.doc.blocks.blocks
            .filter(b => b.kind === 'MotorMix').length"""))
        page.close()

    SENSOR = ROOT / "examples" / "sensor-node.json"

    def open_sensor_device(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("(text) => { state.doc = JSON.parse(text); "
                      "showTab('device'); touch({rerender: true}); }",
                      self.SENSOR.read_text(encoding="utf-8"))
        page.wait_for_selector("#live", timeout=20_000)
        return page

    def test_the_tunable_surface_is_a_list_somebody_wrote_down(self):
        """A part that accepted a write to anything would have a surface
        nobody could review. This is where the list is written."""
        page = self.open_sensor_device()
        rows = page.eval_on_selector_all(
            "#tuning tbody tr",
            """n => n.map(r => [r.querySelector('td').textContent,
                                r.querySelector('select').value])""")
        self.assertEqual([["alpha", "lp.a"], ["gain", "trim.k"]], rows)
        # Every parameter of every block is offered, and nothing else.
        options = page.eval_on_selector_all(
            "#tuning tbody tr select option", "n => n.map(o => o.value)")
        self.assertIn("lp.initial", options, "a parameter it could tune")
        self.assertNotIn("lp.nosuch", options)
        self.assertEqual(self.errors, [])
        page.close()

    def test_nothing_can_be_sent_while_nothing_is_being_watched(self):
        """A tuning frame with no port is a button that lies."""
        page = self.open_sensor_device()
        self.assertTrue(page.locator("#sendtune").is_disabled())
        page.close()

    def test_a_node_with_no_telemetry_cannot_be_watched(self):
        page = self.open_sensor_device()
        page.evaluate("() => { state.doc.device.telemetry = null; "
                      "touch({rerender: true}); }")
        page.wait_for_timeout(400)
        self.assertTrue(
            page.locator("#live button:has-text('Watch a board')").is_disabled())
        page.close()

    def test_watching_the_virtual_device_shows_what_it_is_doing(self):
        """The whole of external mode's first half, without hardware.

        The virtual device links the same app, the same state machine and the
        same wire format as the part; only the peripheral is a pipe. Nothing
        is sent to it here -- it is publishing on its own timer, which before
        this iteration it could not do at all.
        """
        page = self.open_sensor_device()
        page.click("#live button:has-text('Watch the virtual device')")
        # The first build of an esp-hal project is a minute or so; later ones
        # are cached on the document's digest.
        page.wait_for_function(
            "() => state.live && state.live.samples.length > 4", timeout=240_000)
        samples = page.evaluate("() => state.live.samples")
        self.assertEqual([s["seq"] for s in samples],
                         list(range(samples[0]["seq"],
                                    samples[0]["seq"] + len(samples))),
                         "frames were dropped between the device and the page")
        stamps = [s["uptime_ms"] for s in samples]
        self.assertEqual([b - a for a, b in zip(stamps, stamps[1:])],
                         [50.0] * (len(stamps) - 1))
        names = [n["name"] for n in json.loads(
            self.SENSOR.read_text(encoding="utf-8"))["channels"]["nodes"]]
        self.assertTrue(all(s["node"] == names.index("sensor_a") for s in samples))

        # And it is on the page, not just in the state.
        shown = page.inner_text("#live")
        self.assertIn("listening", shown)
        self.assertIn("uptime_ms", shown)
        self.assertIn("sensor_a", shown)
        self.assertFalse(page.locator("#sendtune").is_disabled(),
                         "a watched device can be tuned")
        page.evaluate("() => stopLive()")
        page.wait_for_timeout(300)
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_wire_can_be_drawn_on_the_diagram(self):
        """Connections were four dropdowns a row, a hundred and two times.

        I built the seventy-block example with a Python script rather than
        type them, which is a fair prediction of what somebody evaluating
        this would do instead of using the editor. Positions are still not in
        the model -- the diagram is a view of the schedule, which is what
        keeps it diffable -- but a wire is drawn where wires are drawn.
        """
        page = self.open_blocks()
        page.wait_for_selector(".diagram circle.port", timeout=15_000)
        self.assertFalse(page.evaluate("() => state.wiring"))

        page.evaluate("() => armPort('out', 'integ', 'y')")
        page.wait_for_timeout(300)
        # Only the other end of a wire is offered, so a click cannot make an
        # output-to-output connection that the graph would then refuse.
        opened = page.eval_on_selector_all(
            ".diagram circle.port.open", "n => n.length")
        self.assertGreater(opened, 0)
        self.assertEqual(
            0, page.eval_on_selector_all(".diagram circle.port.out.open",
                                         "n => n.length"))
        self.assertIn("wiring from integ.y", page.inner_text(".diagram"))

        before = page.evaluate("() => state.doc.blocks.connections.length")
        self.port_handle(page, "in", "sat", "u").click()
        page.wait_for_timeout(600)

        # `sat.u` already had a source, and an input driven twice is an error,
        # so landing a wire on one replaces what was there.
        self.assertEqual(before,
                         page.evaluate("() => state.doc.blocks.connections.length"))
        self.assertEqual(
            {"block": "integ", "port": "y"},
            page.evaluate("""() => state.doc.blocks.connections
                .find(c => c.target.block === 'sat' && c.target.port === 'u').source"""))
        self.assertFalse(page.evaluate("() => state.wiring"),
                         "the wire should be put down once it lands")
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_new_wire_reaches_the_table_and_the_schedule(self):
        """The diagram is not a second model. It edits the one document."""
        page = self.open_blocks()
        page.wait_for_selector(".diagram circle.port", timeout=15_000)
        page.evaluate("""() => {
            const graph = state.doc.blocks;
            graph.outputs.push("monitor");
            touch({rerender: true});
        }""")
        page.wait_for_timeout(500)
        page.evaluate("() => armPort('out', 'err', 'y')")
        page.wait_for_timeout(300)
        self.port_handle(page, "in", None, "monitor").click()
        page.wait_for_function(
            """() => state.doc.blocks.connections.some(
                 c => !c.target.block && c.target.port === 'monitor')""",
            timeout=15_000)
        rows = page.inner_text(".card:has-text('CONNECTIONS')")
        self.assertIn("monitor", rows)
        page.wait_for_function(
            "() => (state.trace || {}).series && 'monitor' in state.trace.series",
            timeout=20_000)
        # An output exists for a moment before the wire that drives it, and a
        # graph with an undriven output is a 422 -- correctly. The browser logs
        # every non-2xx as a console error, so only a real page error counts
        # here; the transient refusal is the server being right.
        self.assertEqual([e for e in self.errors if e.startswith("pageerror")], [])
        page.close()

    def test_escape_puts_a_half_drawn_wire_down(self):
        page = self.open_blocks()
        page.wait_for_selector(".diagram circle.port", timeout=15_000)
        page.evaluate("() => armPort('out', 'kp', 'y')")
        page.wait_for_timeout(300)
        self.assertTrue(page.evaluate("() => !!state.wiring"))
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        self.assertFalse(page.evaluate("() => state.wiring"))
        self.assertEqual(
            0, page.eval_on_selector_all(".diagram circle.port.open", "n => n.length"))
        page.close()

    def test_a_handle_sits_where_its_wire_lands(self):
        """A handle somewhere other than the wire is a handle for a port the
        person did not mean. Both come from the same `portRow`, and this is
        what says so."""
        page = self.open_blocks()
        page.wait_for_selector(".diagram circle.port", timeout=15_000)
        agree = page.evaluate("""() => {
            const { nodes, edges } = graphLayout(graphOf());
            const at = Object.fromEntries(nodes.map(n => [n.key, n]));
            return graphOf().connections.map((c, i) => {
                const from = at[c.source.block || `in:${c.source.port}`];
                const to = at[c.target.block || `out:${c.target.port}`];
                const start = from.ports.out[c.source.port];
                const end = to.ports.in[c.target.port];
                const e = edges[i];
                return [start.x === e.x1, start.y === e.y1,
                        end.x === e.x2, end.y === e.y2];
            }).flat();
        }""")
        self.assertTrue(agree and all(agree), agree)
        page.close()

    def test_a_block_holding_state_sits_where_it_is_in_the_chain(self):
        """Pinning them to the left edge is what made this unusable.

        Every integrator here is the third of five in its chain. Dragged to
        column 0 -- on the true but useless grounds that its output depends on
        nothing -- twelve of them ended up stacked against the inputs with
        every one of their feeds routed backwards across the whole diagram.
        """
        page = self.open_big()
        columns = page.evaluate("""() => {
            const out = {};
            for (const g of document.querySelectorAll('.diagram svg g')) {
                const id = g.querySelector('text.gid');
                const rect = g.querySelector('rect');
                if (id && rect) out[id.textContent] = +rect.getAttribute('x');
            }
            return out;
        }""")
        leftmost = min(columns.values())
        integrators = [columns[f"c{c}_b2"] for c in range(self.BIG_CHAINS)]
        self.assertTrue(all(x > leftmost for x in integrators),
                        "a stateful block is pinned to the left edge")
        for chain in range(self.BIG_CHAINS):
            self.assertLess(columns[f"c{chain}_b1"], columns[f"c{chain}_b2"])
            self.assertLess(columns[f"c{chain}_b2"], columns[f"c{chain}_b3"])
        page.close()

    def test_no_wire_crosses_a_block_at_this_size_either(self):
        """The property held at eight blocks. Seventy is where it would break."""
        page = self.open_big()
        crossings = page.evaluate("""() => {
            const svg = document.querySelector('.diagram svg');
            const boxes = [...svg.querySelectorAll('rect')].map(r => ({
                id: r.parentNode.querySelector('text.gid').textContent,
                x: +r.getAttribute('x'), y: +r.getAttribute('y'),
                w: +r.getAttribute('width'), h: +r.getAttribute('height'),
            }));
            const bad = [];
            for (const path of svg.querySelectorAll('path.wire')) {
                const label = path.querySelector('title').textContent;
                const ends = label.split(' \\u2192 ').map(
                    s => s.split('.')[0].replace('(model)', ''));
                const total = path.getTotalLength();
                for (let i = 1; i < total; i += 3) {
                    const p = path.getPointAtLength(i);
                    for (const b of boxes) {
                        if (ends.includes(b.id)) continue;
                        if (p.x > b.x + 3 && p.x < b.x + b.w - 3 &&
                            p.y > b.y + 3 && p.y < b.y + b.h - 3) {
                            bad.push(`${label} crosses ${b.id}`);
                        }
                    }
                }
            }
            return [...new Set(bad)].slice(0, 5);
        }""")
        self.assertEqual(crossings, [])
        page.close()

    def test_opening_a_model_and_saving_it_changes_nothing(self):
        """The claim that makes a git-native tool worth choosing.

        A browser has one number type, so a model that left Python holding
        `0.0` came back holding `0`, and saving a document nobody had edited
        rewrote eight lines of it. A file that changes because it was opened
        is the worst kind of diff noise, and a team alternating between the
        editor and `mbsys` got it on every switch.

        The editor asks the server for the bytes rather than serialising, so
        there is one implementation and nothing to drift.
        """
        on_disk = (ROOT / "src/model_based/example-system.json").read_text()
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        saved = page.evaluate("async () => await documentText()")
        self.assertEqual(saved, on_disk)
        page.close()

    def test_one_edit_is_a_two_line_diff(self):
        import difflib

        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        before = page.evaluate("async () => await documentText()")
        page.evaluate("""() => {
            state.doc.blocks.blocks.find(b => b.id === 'kp').params.k = 2.6;
        }""")
        after = page.evaluate("async () => await documentText()")
        changed = [l for l in difflib.unified_diff(before.splitlines(1),
                                                   after.splitlines(1), n=0)
                   if l[:1] in "+-" and not l.startswith(("+++", "---"))]
        self.assertEqual(len(changed), 2, "".join(changed))
        page.close()

    def test_a_model_too_broken_to_parse_still_saves(self):
        """It is still a model somebody needs to get out of the browser."""
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        text = page.evaluate("""async () => {
            state.doc.machines[0].states = [{}];
            return await documentText();
        }""")
        self.assertIn("hatch", text)
        page.close()

    def test_dozens_of_findings_become_a_handful_of_rows(self):
        """A panel nobody finishes reading is a panel nobody reads.

        The worked example has five warnings and looked fine. A twenty-state
        machine has fifty-two, thirty-three of them the same advice, and flat
        they bury the nine unreachable states -- which are the bugs.
        """
        page = self.browser.new_page(viewport={"width": 1300, "height": 900})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("""() => {
            const states = 20, events = 10, transitions = [];
            for (let i = 0; i < states; i++)
              for (let j = 0; j < events; j++)
                if ((i + j) % 3 === 0) {
                  const row = { state: `s${i}`, event: `e${j}`,
                                target: `s${(i + j + 1) % states}`,
                                actions: ["count = count + 1.0"] };
                  if (j % 2) row.guard = `count < ${j + 1}.0`;
                  transitions.push(row);
                }
            state.doc = { name: "big", equations: [], machines: [{
              name: "big", initial: "s0",
              states: Array.from({length: states}, (_, i) => ({name: `s${i}`})),
              events: Array.from({length: events}, (_, j) => ({name: `e${j}`})),
              variables: [{name: "count", initial: 0.0}],
              transitions }] };
            touch({ rerender: true });
        }""")
        page.wait_for_selector("#findings .finding", timeout=15_000)
        page.wait_for_timeout(600)

        held = page.evaluate("() => state.findings.length")
        self.assertGreater(held, 40, "the premise: this model reports dozens")
        rows = page.eval_on_selector_all("#findings > div > .finding", "n => n.length")
        self.assertLess(rows, 6, f"{held} findings shown as {rows} rows")
        self.assertIn("unreachable-state", page.inner_text("#findings"),
                      "the findings that are bugs must be visible without scrolling")
        self.assertEqual(self.errors, [])
        page.close()

    def open_with_findings(self, width=1300):
        """A model still under design: two states nothing reaches, one of them
        with no way out either.

        The shipped example validates silently now, which is the point of it
        being the first thing anybody sees -- so a test about how findings are
        DISPLAYED has to bring its own, rather than depending on the example
        being untidy and quietly preventing anyone from tidying it.
        """
        page = self.browser.new_page(viewport={"width": width, "height": 900})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_selector(".diagram svg", timeout=15_000)
        page.evaluate("""() => {
            const machine = state.doc.machines[0];
            machine.states.push({name: "orphan_a"}, {name: "orphan_b"});
            machine.transitions.push(
                {state: "orphan_a", event: "tick", target: "orphan_a"});
            touch({rerender: true});
        }""")
        page.wait_for_selector("#findings .finding", timeout=15_000)
        page.wait_for_timeout(500)
        return page

    def test_a_group_opens_to_show_where(self):
        page = self.open_with_findings()
        group = page.locator("#findings .finding:has-text('unreachable-state')")
        before = page.eval_on_selector_all("#findings .finding.sub", "n => n.length")
        group.click()
        page.wait_for_timeout(300)
        after = page.eval_on_selector_all("#findings .finding.sub", "n => n.length")
        self.assertGreater(after, before, "opening a group showed nothing")
        page.close()

    def test_the_example_arrives_with_nothing_to_complain_about(self):
        """The first screen of the first visit.

        Five warnings used to sit under it, every one of them on a decision
        the example got right. A panel whose advice is wrong five times out of
        five teaches somebody to skip it, and what that costs is the errors
        they skip with it.
        """
        page = self.open_blocks()
        page.wait_for_timeout(800)
        self.assertEqual(
            [], page.evaluate("() => (state.groups || []).map(g => g.code)"))
        bar = page.inner_text("#findingsbar")
        self.assertIn("0 errors, 0 warnings", bar)
        self.assertIn("nothing to report", bar)
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_first_visit_lands_on_what_is_worth_switching_for(self):
        """Not on the expression editor.

        Equations were the landing tab for twenty iterations: a function
        palette and a parse tree, which is the least differentiating thing
        here. Everything that makes this worth choosing -- a diagram that is
        the schedule, a scope running the arithmetic the part will run,
        requirements checked across scenarios -- was one click away and
        invisible until you knew to look.
        """
        page = self.browser.new_page(viewport={"width": 1400, "height": 950})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_selector(".diagram svg", timeout=20_000)
        page.wait_for_selector(".plot svg path.series", timeout=20_000)
        page.wait_for_selector("#checks", timeout=20_000)

        self.assertEqual(page.evaluate("() => state.tab"), "blocks")
        pane = page.inner_text("main").lower()
        for evidence in ("schedule", "scope", "requirements"):
            self.assertIn(evidence, pane)
        self.assertEqual(self.errors, [])
        page.close()

    def test_coming_back_resumes_where_they_were(self):
        """A first visit needs steering; somebody mid-edit does not."""
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        page.click("nav button:has-text('Equations')")
        page.wait_for_timeout(600)
        page.reload(wait_until="networkidle")
        page.wait_for_timeout(900)
        self.assertEqual(page.evaluate("() => state.tab"), "equations")
        page.close()

    def test_a_single_finding_does_not_print_its_subject_twice(self):
        """The header already names it; the row underneath was a line of
        nothing, and on a real model there are many of them."""
        page = self.open_with_findings()
        singles = page.evaluate("""() => (state.groups || [])
            .filter(g => g.count === 1).length""")
        self.assertGreater(singles, 0, "the premise: there is a lone finding")
        self.assertEqual(
            page.eval_on_selector_all("#findings .finding.sub", "n => n.length"), 0,
            "nothing should be expanded before anyone clicks")
        page.close()

    def test_the_board_is_asked_for_while_the_click_still_counts(self):
        """The bug that made flashing from a browser impossible for anyone.

        `navigator.serial.requestPort()` needs transient user activation, and
        the first `await` spends it. The flow asked the server to build the
        firmware first -- "a minute or so", says its own progress line -- and
        only then asked for a port. By then the activation was long gone, so
        Chromium rejected the request without opening a chooser, and the
        person was told to pick a port in a dialog nobody had shown them.

        This cannot be caught by a test that checks a chooser appears, because
        no automation here can answer one. It can be caught by asserting the
        property that was violated: the request happens inside the gesture,
        before anything is fetched.
        """
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(400)

        page.evaluate("""() => {
            window.__probe = [];
            const realFetch = window.fetch;
            window.fetch = (...args) => {
                window.__probe.push({ what: "fetch", url: String(args[0]) });
                return realFetch(...args);
            };
            navigator.serial = navigator.serial || {};
            navigator.serial.requestPort = async () => {
                window.__probe.push({
                    what: "requestPort",
                    activation: navigator.userActivation
                               ? navigator.userActivation.isActive : null,
                });
                const error = new Error("stubbed");
                error.name = "NotFoundError";
                throw error;
            };
        }""")

        page.click("button:has-text('Flash a real board')")
        page.wait_for_function("() => (window.__probe || []).length > 0",
                               timeout=15_000)
        page.wait_for_timeout(500)
        probe = page.evaluate("() => window.__probe")

        asked = [e for e in probe if e["what"] == "requestPort"]
        self.assertEqual(len(asked), 1, probe)
        self.assertIs(asked[0]["activation"], True,
                      "the port was asked for after the activation expired")

        first = probe[0]
        self.assertEqual(first["what"], "requestPort",
                         f"something ran before the board was asked for: {probe[:3]}")
        plans = [e for e in probe
                 if e["what"] == "fetch" and "device/plan" in e["url"]]
        self.assertEqual(plans, [], "the build was started before asking")
        page.close()

    def test_cancelling_the_chooser_reads_as_a_choice_not_a_fault(self):
        """Somebody closing the dialog changed their mind. Telling them the
        build failed sends them looking for a problem that is not there."""
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        page.click("nav button:has-text('Device')")
        page.wait_for_timeout(400)
        page.evaluate("""() => {
            navigator.serial = navigator.serial || {};
            navigator.serial.requestPort = async () => {
                const error = new Error("stubbed");
                error.name = "NotFoundError";
                throw error;
            };
        }""")
        page.click("button:has-text('Flash a real board')")
        page.wait_for_function("() => state.ledger && !state.ledger.running",
                               timeout=15_000)
        self.assertIn("no port chosen", page.evaluate("() => state.ledger.error"))
        page.close()

    def cli_signals(self, strategy, into_bootloader):
        """The (DTR, RTS) states the hardware-validated path produces.

        Derived by running `SerialLink`'s own reset against a recording stand-in
        rather than restating what I believe it does, so the comparison below
        is between two implementations and not between one implementation and
        my memory of it.
        """
        from model_based.esp_rom import SerialLink

        class Recorder:
            def __init__(self):
                self._dtr = False
                self._rts = False
                self.states = []

            def _note(self):
                # Every write, as the browser records every call -- the two
                # are compared as written, not as tidied.
                self.states.append([self._dtr, self._rts])

            @property
            def dtr(self):
                return self._dtr

            @dtr.setter
            def dtr(self, value):
                self._dtr = bool(value)
                self._note()

            @property
            def rts(self):
                return self._rts

            @rts.setter
            def rts(self, value):
                self._rts = bool(value)
                self._note()

        link = SerialLink.__new__(SerialLink)
        link.port = Recorder()
        if strategy == "usb-serial-jtag":
            SerialLink._reset_usb_jtag(link, into_bootloader)
        else:
            SerialLink._reset_classic(link, into_bootloader)
        return link.port.states

    def browser_signals(self, page, strategy, into_bootloader):
        return page.evaluate("""async ([strategy, boot]) => {
            const port = new WebSerialPort(115200);
            port.strategy = strategy;
            port.trace = [];
            port.port = { setSignals: async () => {} };
            port.incoming = [];
            // Through `reset`, not the strategy method, because choosing the
            // wrong dance for the part is the bug this is about.
            await port.reset(boot);
            return port.trace;
        }""", [strategy, into_bootloader])

    def test_the_browser_resets_a_part_the_way_the_command_line_does(self):
        """Two implementations of one dance, and only one had ever met a board.

        The browser ran the sequence for a board with a USB-serial bridge on
        every part, including the ones whose own controller is the USB device
        and which want something different -- the worked example's, and the one
        on the desk. Nothing compared them because the browser's half had never
        been executed at all.
        """
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        for strategy in ("usb-serial-jtag", "uart0"):
            for boot in (True, False):
                with self.subTest(strategy=strategy, bootloader=boot):
                    self.assertEqual(
                        self.browser_signals(page, strategy, boot),
                        self.cli_signals(strategy, boot),
                        "the browser and the command line disagree about reset")
        page.close()

    def test_the_usb_jtag_dance_never_shows_both_lines_low_together(self):
        """The property its comment exists for: the controller reads (0,0) as
        something else entirely."""
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        states = self.browser_signals(page, "usb-serial-jtag", True)
        # The claim is about the reset itself, not the settling before it: the
        # sequence starts with both lines low on purpose. From the moment IO0
        # is pulled down until the final release, the pair must never be low
        # on both.
        first_io0 = next(i for i, (dtr, _) in enumerate(states) if dtr)
        window = states[first_io0:-1]
        self.assertTrue(window, states)
        self.assertNotIn([False, False], window, states)
        page.close()

    def test_the_plan_tells_the_browser_which_dance(self):
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        plan = page.evaluate("async () => await api('/device/plan', state.doc)")
        self.assertEqual(plan["interface"], "usb-serial-jtag")
        page.close()

    def cli_requests(self, image, offset):
        """Every request the hardware-validated flasher issues, in order.

        Recorded from the implementation itself rather than transcribed, so
        the comparison below is between two implementations and not between
        one and my reading of it.
        """
        from model_based import esp_rom

        seen = []

        class Recorder(esp_rom.Flasher):
            def __init__(self):
                pass

            def command(self, command, payload=b"", value=0, timeout=3.0, check=True):
                seen.append([command, list(payload), int(value)])
                return esp_rom.Response(command=command, value=0, body=b"",
                                        status=0, error=0)

        flasher = Recorder()
        flasher.attach_spi()
        flasher.write_image(image, offset)
        flasher.flash_md5(offset, len(image))
        return seen

    def browser_requests(self, page, image, offset):
        return page.evaluate("""async ([bytes, offset]) => {
            const requests = [];
            const real = window.packRequest;
            window.packRequest = (c, p, v) => {
                requests.push([c, Array.from(p || []), (v | 0) >>> 0]);
                return real(c, p, v);
            };
            const loader = new EspLoader(null);
            // No port and no waiting: what is being compared is which
            // requests get issued, not how a reply is recognised.
            loader.command = async function (command, payload, value = 0) {
                window.packRequest(command, payload, value);
                return { command, status: 0, error: 0, body: new Uint8Array() };
            };
            const image = Uint8Array.from(bytes);
            await loader.flashImage(image, offset);
            await loader.flashMd5(offset, image.length);
            window.packRequest = real;
            return requests;
        }""", [list(image), offset])

    def test_the_browser_flashes_with_the_same_requests_as_the_command_line(self):
        """The layer above the reset, checked the same way.

        Reset had diverged because the bridge answers it as a message rather
        than as signals, so the browser's half never ran. The protocol above it
        does run against the virtual device -- but the virtual device is also
        mine, so agreement there is not proof the two hosts agree with each
        other. This compares them directly: same image, same offset, every
        request in order, payload for payload.
        """
        import os

        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        # Deliberately not a whole number of blocks, so the last one is padded.
        image = bytes(os.urandom(0x400 * 2 + 137))
        offset = 0x10000
        self.assertEqual(self.browser_requests(page, image, offset),
                         self.cli_requests(image, offset),
                         "the two hosts do not send the same thing")
        page.close()

    def test_the_flash_begin_payload_carries_the_fifth_word(self):
        """The word people forget: every part from the S2 on refuses four."""
        page = self.browser.new_page()
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(700)
        requests = self.browser_requests(page, bytes(64), 0x10000)
        begin = next(r for r in requests if r[0] == 0x02)
        self.assertEqual(len(begin[1]), 20, "FLASH_BEGIN is five words")
        page.close()

    def open_device(self):
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.on("console",
                lambda m: self.errors.append(m.text) if m.type == "error" else None)
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(900)
        page.click("nav button:has-text('Device')")
        page.wait_for_selector(".card:has-text('RAISED BY TIME')", timeout=15_000)
        return page

    def test_a_timer_can_be_declared_without_leaving_the_editor(self):
        """It could not be, for eight iterations after it was built.

        A control law that runs on a period is the ordinary shape of embedded
        control. The model could say so, the generator produced an entry point
        and a constant for it, the oracle ran it -- and the only way to add one
        was to edit the document in another program.
        """
        page = self.open_device()
        page.click(".card:has-text('RAISED BY TIME') button:has-text('+ Add')")
        page.wait_for_timeout(400)

        timers = page.evaluate("() => state.doc.device.timers")
        self.assertEqual(len(timers), 1, timers)
        self.assertIn(timers[0]["event"],
                      page.evaluate("() => state.doc.machines[0].events.map(e => e.name)"))
        self.assertGreater(timers[0]["hz"], 0)
        self.assertIn("ms", page.inner_text(".card:has-text('RAISED BY TIME')"),
                      "the period a caller must honour should be shown")
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_declared_timer_reaches_the_generated_application(self):
        page = self.open_device()
        page.click(".card:has-text('RAISED BY TIME') button:has-text('+ Add')")
        page.wait_for_timeout(400)
        page.evaluate("""() => {
            state.doc.device.timers[0].event = "tick";
            state.doc.device.timers[0].hz = 50;
            touch({ rerender: true });
        }""")
        page.wait_for_timeout(400)
        document = page.evaluate("() => state.doc")

        from model_based.project import document_from_dict, generate_sources

        app = generate_sources(document_from_dict(document))["src/app.rs"]
        self.assertIn("pub fn on_tick<S: Sink>", app)
        self.assertIn("pub const TICK_HZ: f32 = 50.0;", app)
        page.close()

    def test_a_timer_sharing_an_event_with_a_message_is_called_out(self):
        """It then runs at the period plus whatever arrives, which is rarely
        what anyone means -- and the example's `tick` already comes from a
        message, so this is the mistake nearest to hand."""
        page = self.open_device()
        page.click(".card:has-text('RAISED BY TIME') button:has-text('+ Add')")
        page.evaluate("""() => {
            state.doc.device.timers[0].event = "tick";
            touch({ rerender: true });
        }""")
        page.wait_for_selector(".card:has-text('RAISED BY TIME') p.warn", timeout=10_000)
        self.assertIn("plus whatever arrives",
                      page.inner_text(".card:has-text('RAISED BY TIME') p.warn"))
        page.close()

    def test_the_graph_binding_is_editable(self):
        """Which event runs the control law, and what feeds it, were also only
        reachable by editing the document elsewhere."""
        page = self.open_device()
        card = page.locator(".card:has-text('RUNS THE BLOCK DIAGRAM')")
        self.assertEqual(card.count(), 1)
        rows = card.locator("tbody tr")
        self.assertEqual(rows.count(), 2, "one row per graph input")
        self.assertEqual(rows.nth(0).locator("td").first.inner_text(), "setpoint")

        # Swap what feeds the setpoint and watch it reach the model.
        rows.nth(0).locator("select").select_option("rate")
        page.wait_for_timeout(400)
        self.assertEqual(
            page.evaluate("() => state.doc.device.compute.inputs.setpoint"), "rate")
        page.close()

    def test_removing_the_binding_says_the_graph_would_never_run(self):
        page = self.open_device()
        page.click(".card:has-text('RUNS THE BLOCK DIAGRAM') button.icon")
        page.wait_for_timeout(900)
        self.assertIsNone(page.evaluate("() => state.doc.device.compute"))
        self.assertIn("never called",
                      page.inner_text(".card:has-text('RUNS THE BLOCK DIAGRAM')"))
        page.wait_for_function(
            "() => (state.findings || []).some(f => f.code === 'blocks-not-executed')",
            timeout=15_000)
        page.close()

    def test_a_requirement_can_be_written_without_leaving_the_editor(self):
        """The verification story was display-only for five iterations.

        Requirements, checks and the scenario event that lets a check be about
        a state were all readable and none of them writable: the card showed
        verdicts and offered no control at all. The strongest thing this tool
        does could only be authored by editing the document in another
        program.
        """
        page = self.open_blocks()
        page.wait_for_selector("#requirements", timeout=15_000)
        before = page.evaluate("() => state.doc.requirements.length")
        page.click("#requirements button:has-text('+ Add')")
        page.wait_for_timeout(400)
        rows = page.locator("#requirements tbody tr")
        self.assertEqual(rows.count(), before + 1)

        rows.last.locator("input").first.fill("REQ-NEW")
        rows.last.locator("input").last.fill("The hatch closes on demand.")
        page.wait_for_timeout(500)
        added = page.evaluate("() => state.doc.requirements.at(-1)")
        self.assertEqual(added["id"], "REQ-NEW")
        self.assertEqual(added["text"], "The hatch closes on demand.")
        self.assertEqual(self.errors, [])
        page.close()

    def test_a_check_written_in_the_editor_is_judged(self):
        """Authoring it has to reach the thing that runs it."""
        page = self.open_blocks()
        page.wait_for_selector("#checkeditor", timeout=15_000)
        page.click("#checkeditor button:has-text('+ Add')")
        page.wait_for_timeout(400)

        page.evaluate("""() => {
            const check = state.doc.checks.at(-1);
            check.id = "authored";
            check.signal = "command";
            check.expect = "x >= -99.0";
            check.verifies = state.doc.requirements[0].id;
            touch({ rerender: true });
        }""")
        page.wait_for_function(
            "() => ((state.trace || {}).checks || []).some(c => c.id === 'authored')",
            timeout=20_000)
        verdict = page.evaluate("""() => (state.trace.checks || [])
            .find(c => c.id === 'authored')""")
        self.assertTrue(verdict["ok"], verdict)
        self.assertIn("met", page.inner_text('[data-verdict="chk:authored"]'),
                      "the verdict belongs next to the check it judges")
        page.close()

    def test_the_windowing_controls_reach_the_document(self):
        """`always` versus `eventually`, and a window anchored to an event,
        are what keep a check from passing over nothing. They were the least
        reachable part of all."""
        page = self.open_blocks()
        page.wait_for_selector("#checkeditor", timeout=15_000)
        row = page.locator("#checkeditor tbody tr.detail").first
        row.locator("select").first.select_option("eventually")
        page.wait_for_timeout(400)
        self.assertEqual(page.evaluate("() => state.doc.checks[0].mode"), "eventually")

        row.locator("select").last.select_option("command")
        page.wait_for_timeout(400)
        self.assertEqual(
            page.evaluate("() => state.doc.checks[0].after.signal"), "command")
        page.close()

    def test_a_scenario_can_be_made_to_run_the_machine(self):
        """Without an event a scenario exercises only the graph, and a
        requirement about a state has nothing to attach to."""
        page = self.open_blocks()
        page.wait_for_selector(".card:has-text('SCOPE')", timeout=15_000)
        raises = page.locator(".card:has-text('SCOPE') select").last
        self.assertIn("Raises", page.inner_text(".card:has-text('SCOPE')"))
        raises.select_option("tick")
        page.wait_for_timeout(600)
        current = page.evaluate("() => state.sim.scenario")
        self.assertEqual(
            page.evaluate("(id) => state.doc.scenarios.find(s => s.id === id).event",
                          current), "tick")
        page.wait_for_function(
            "() => state.trace && Object.keys(state.trace.series)"
            ".some(k => k.startsWith('state:'))", timeout=20_000)
        page.close()

    def test_a_state_can_be_put_inside_another(self):
        """Hierarchy is generated, validated and interpreted, and until now
        could not be drawn: composite states, inherited rows and the walk up
        to a common ancestor were all reachable only by editing the document
        somewhere else. Neither worked example uses it, which is why deriving
        the schema from them missed it entirely."""
        page = self.browser.new_page(viewport={"width": 1500, "height": 1100})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(800)
        page.click("nav button:has-text('State machines')")
        page.wait_for_selector("table:has(th:text-is('Inside'))", timeout=15_000)

        row = page.locator("table:has(th:text-is('Inside')) tbody tr").first
        name = row.locator("input.mono").first.input_value()
        parent = row.locator("select").first
        options = parent.locator("option").all_text_contents()
        self.assertNotIn(name, options, "a state cannot be inside itself")
        parent.select_option(options[1])
        page.wait_for_timeout(500)

        states = page.evaluate("() => state.doc.machines[0].states")
        self.assertEqual(states[0]["parent"], options[1])
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_matrix_shows_an_event_a_parent_handles_for_it(self):
        """Two implementations of one rule, and only one had met a hierarchy.

        `rows_for` on the Python side walks the enclosing states; the browser
        matrix filtered on the declared state alone. So a child inside a state
        that handles `stop` showed an empty cell and a "+ handle" button --
        telling somebody an event is ignored where the machine follows it, and
        inviting them to add a row that silently shadows one they could not
        see.
        """
        page = self.browser.new_page(viewport={"width": 1400, "height": 1000})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(f"pageerror: {e}"))
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.evaluate("""() => {
            state.doc = {name: "h", equations: [], machines: [{
                name: "m", initial: "run",
                states: [{name: "run", initial: "fast"},
                         {name: "fast", parent: "run"},
                         {name: "slow", parent: "run"}],
                events: [{name: "stop"}, {name: "boost"}],
                transitions: [
                    {state: "run", event: "stop", target: "slow"},
                    {state: "fast", event: "boost", target: "fast"}],
                variables: [], inputs: []}]};
            showTab("machines");
            render();
        }""")
        page.wait_for_selector(".matrix table", timeout=15_000)

        cells = page.evaluate("""() => {
            const table = document.querySelector('.matrix table');
            const events = [...table.querySelectorAll('thead th')]
                .slice(1).map(th => th.textContent);
            const out = {};
            for (const tr of table.querySelectorAll('tbody tr')) {
                const name = tr.querySelector('th').textContent;
                out[name] = {};
                [...tr.querySelectorAll('td')].forEach((td, i) => {
                    out[name][events[i]] = td.innerText.replace(/\\s+/g, ' ').trim();
                });
            }
            return out;
        }""")
        # `slow` never declares `stop`; it inherits it, and the cell says so.
        self.assertIn("\u21b3", cells["slow"]["stop"], cells["slow"])
        self.assertIn("slow", cells["slow"]["stop"])
        self.assertIn("from run", cells["slow"]["stop"])
        # Adding a row here shadows the inherited one, and the button says so.
        self.assertIn("+ override", cells["slow"]["stop"])
        # An event genuinely nobody handles for `slow` still reads as a hole.
        self.assertEqual("+ handle", cells["slow"]["boost"])
        # And a row a state declares itself is not marked inherited.
        self.assertNotIn("\u21b3", cells["fast"]["boost"])
        self.assertEqual(self.errors, [])
        page.close()

    def test_the_enclosing_state_says_which_child_it_starts_in(self):
        page = self.browser.new_page(viewport={"width": 1500, "height": 1100})
        page.goto(f"http://127.0.0.1:{self.port}/editor", wait_until="networkidle")
        page.wait_for_timeout(800)
        page.click("nav button:has-text('State machines')")
        page.wait_for_selector("table:has(th:text-is('Inside'))", timeout=15_000)
        page.evaluate("""() => {
            const states = state.doc.machines[0].states;
            states[0].parent = states[1].name;
            touch({ rerender: true });
        }""")
        page.wait_for_timeout(500)
        rows = page.locator("table:has(th:text-is('Inside')) tbody tr")
        # The second state now encloses the first, so it can say where to land.
        starts = rows.nth(1).locator("select").nth(1)
        self.assertIn(page.evaluate("() => state.doc.machines[0].states[0].name"),
                      starts.locator("option").all_text_contents())
        page.close()
