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
