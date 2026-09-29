"""The Deploy card, and the loader the browser speaks through it.

Two claims, and they are checked in two different ways because they are two
different kinds of claim.

The first is about the page as a document: that the card is a card in the
Device pane rather than a tab of its own, that its buttons have ids a later
test can click, that it adds no field to the model, and that the ten megabytes
of Pyodide behind its first button are fetched on a CLICK and never on open.
All of that is true or false of the source, so it is read rather than run, and
it holds on a bare interpreter with no browser anywhere near it.

The second is about two implementations of one wire format: `payload_loader.py`
and the JavaScript in `editor.html` must frame the same bytes. That is the same
problem the ESP ROM loader had and it is solved the same way -- the browser's
pure functions are driven from Playwright and the bytes compared against the
Python's own exported vectors. Driving pure functions from a test is not the
thing "a UI test clicks" forbids; that rule is about handlers, and there are no
handlers here.

What none of this establishes is that a deploy works. Nothing is written to
anything: the end-to-end deploy belongs to a later phase, and the ids below are
what it will click.
"""

import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
EDITOR_PATH = ROOT / "src/model_based/editor.html"
EDITOR = EDITOR_PATH.read_text(encoding="utf-8")
#: Exported by `payload_loader.py`, which is the other half of the protocol.
VECTORS = ROOT / "tests/vectors/loader_vectors.json"

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - the usual case on a bare machine
    sync_playwright = None


#: The nine stages a deploy may report, in the order they happen. No path runs
#: all of them -- a preview opens no port -- but no path may invent a tenth.
DEPLOY_STAGES = ("model", "wasm", "payload", "connect", "hello", "write",
                 "verify-payload", "boot", "behaviour")

#: Every button the card offers: element id, and the text on it. A later
#: Playwright test clicks these by id; the labels are here so that renaming one
#: is a decision rather than an accident.
DEPLOY_BUTTONS = (
    ("deploy-build", "Build payload in this page"),
    ("deploy-preview", "Preview in this page"),
    ("deploy-board", "Deploy to a board"),
    ("deploy-virtual-host", "Deploy to the virtual host"),
    ("deploy-renode", "Deploy through Renode"),
)


def block(start: str, end: str) -> str:
    """The stretch of the page between two anchors, so a case reads one thing."""
    at = EDITOR.index(start)
    return EDITOR[at:EDITOR.index(end, at)]


DEPLOY_BLOCK = block("const DEPLOY_STAGES", "\n * The flasher")
LOADER_BLOCK = block("const LOADER_CHANNEL", "\n * Wiring")
STARTUP = EDITOR[EDITOR.index("(async function start()"):]


# --------------------------------------------------------------------------
# Read: the card, where it is, and what it costs to open the page
# --------------------------------------------------------------------------


class TestTheCardIsInTheDevicePane(unittest.TestCase):
    """A card, not a tab.

    Deploying is the same question the rest of that pane is about -- which
    part, running what, saying what -- and it shares that pane's ledger. A
    seventh tab would have meant a second ledger, and two ledgers is how
    "connect" and "connected" become two different rows in two different runs.
    """

    def test_the_device_pane_renders_it(self):
        pane = block("function renderDevice()", "\nfunction renderDeviceSummary")
        self.assertIn("renderDeploy()", pane)
        # Between the live view and the ledger it writes into.
        self.assertLess(pane.index("renderLive()"), pane.index("renderDeploy()"))
        self.assertLess(pane.index("renderDeploy()"), pane.index("renderLedger()"))

    def test_it_did_not_become_a_seventh_tab(self):
        tabs = block("const TABS = [", "];")
        self.assertNotIn("deploy", tabs.lower())

    def test_the_card_and_its_buttons_have_stable_ids_and_labels(self):
        card = block("function renderDeploy()", "\n/* ---- the run ---- */")
        self.assertIn('class: "card", id: "deploy"', card)
        for element, label in DEPLOY_BUTTONS:
            with self.subTest(element):
                # The two host buttons are built from `DEPLOY_HOSTS`, so their
                # id is a template and their label is a table entry.
                self.assertTrue(f'id: "{element}"' in card
                                or f'id: `deploy-${{target}}`' in card, element)
                self.assertIn(label, EDITOR)

    def test_the_two_host_buttons_are_the_two_the_bridge_offers(self):
        hosts = block("const DEPLOY_HOSTS = [", "];")
        self.assertIn('"virtual-host"', hosts)
        self.assertIn('"renode"', hosts)
        self.assertIn("/device/serial?target=${encodeURIComponent(target)}",
                      DEPLOY_BLOCK)

    def test_a_host_this_server_cannot_run_is_disabled_with_its_reason(self):
        """The same treatment a chip this server cannot build for already gets.

        Answered before the button rather than after it: pressing Renode on a
        deployment that has none and then waiting for a websocket that will
        never open tells a person nothing at all.
        """
        why = block("function hostUnavailable(", "\n//: The two ends")
        self.assertIn("caps.hosts", why)
        self.assertIn("info.available", why)
        self.assertIn("info.missing", why)
        card = block("function renderDeploy()", "\n/* ---- the run ---- */")
        self.assertIn("disabled: running || !!blocked", card)
        self.assertIn('h("div", { class: "banner warn" }', card)

    def test_the_card_adds_no_field_to_the_document(self):
        """Which is how it satisfies `test_editor_reaches_the_schema` for free.

        The payload is derived from the model and is not part of it, so it
        lives in `state.deploy` next to the ledger and the live view. A card
        that wrote to `state.doc` would owe that register an entry.
        """
        self.assertIn("deploy: null,", block("const state = {", "\n};"))
        self.assertNotIn("touch(", DEPLOY_BLOCK)
        self.assertIsNone(re.search(r"state\.doc(\.\w+)*\s*=[^=]", DEPLOY_BLOCK),
                          "the deploy card writes to the document")


class TestPyodideIsFetchedOnAClickAndNeverOnOpen(unittest.TestCase):
    """Ten megabytes nobody asked for is a regression in every other test.

    Every Playwright case in this suite opens the editor and waits for the
    network to go quiet. A page that fetched a Python runtime on load would
    make all of them slower, would make them fail without a network, and would
    charge everybody who came here to draw a diagram for a button they did not
    press. So it loads on the first click of one button and at no other time,
    and that is asserted rather than remembered.
    """

    def test_the_page_carries_no_external_script_tag(self):
        self.assertIsNone(re.search(r"<script\b[^>]*\bsrc=", EDITOR),
                          "something is fetched before any handler runs")

    def test_the_startup_path_has_never_heard_of_it(self):
        self.assertNotIn("pyodide", STARTUP.lower())

    def test_the_runtime_is_only_reached_from_the_build_handler(self):
        """`pyodideRuntime()` is called once, from the function the button runs."""
        builder = block("async function buildPayloadHere()",
                        "\n/* The one place the deploy flow")
        sites = [line for line in EDITOR.splitlines()
                 if "pyodideRuntime()" in line
                 and "async function pyodideRuntime()" not in line]
        self.assertEqual(1, len(sites), sites)
        self.assertIn(sites[0].strip(), builder)

    def test_every_flow_is_entered_from_an_onclick(self):
        """The rule is "a UI test clicks", so there has to be something to click."""
        for line in EDITOR.splitlines():
            if 'runDeploy("' not in line:
                continue
            with self.subTest(line.strip()):
                self.assertIn("onclick:", line)

    def test_a_failure_names_the_url_and_the_escape_hatch(self):
        """The two things a person needs and neither of which they can guess.

        A blocked CDN presents as a button that does nothing, and the fix --
        point the server somewhere reachable -- is not discoverable from a
        stack trace.
        """
        failure = block("could not load Pyodide from",
                        "/capabilities and the page uses")
        self.assertIn("${indexURL}pyodide.js", failure)
        self.assertIn("MBSE_PYODIDE_URL", failure)

    def test_the_version_comes_from_the_server_rather_than_from_here(self):
        """Pinned in one place, or the page and the package drift apart."""
        source = block("function pyodideSource()", "\nfunction pyodideUnavailable")
        self.assertIn("state.capabilities", source)
        self.assertIn("caps.url || PYODIDE_FALLBACK", source)
        self.assertIn("caps.archive || PACKAGE_ARCHIVE", source)
        self.assertIn("/pyodide/model_based.zip", EDITOR)

    def test_the_package_is_unpacked_and_asked_for_exactly_one_name(self):
        """One Python entry point, so the page has one signature to keep up with."""
        self.assertIn('unpackArchive(archive, "zip"', LOADER_BLOCK)
        self.assertIn("from model_based import deploy", LOADER_BLOCK)
        self.assertEqual(1, LOADER_BLOCK.count("deploy.describe_payload("))


class TestTheDeployLedgerHasExactlyNineStages(unittest.TestCase):
    """One ledger, one vocabulary, and a helper that refuses a tenth name.

    The verify flow already renders this ledger and this card reuses it. What
    makes that safe is that a stage name is looked up rather than typed at the
    call site: `deployStage` throws for a name that is not in the table, so a
    run cannot quietly grow a row nobody has agreed to.
    """

    def names(self):
        table = block("const DEPLOY_STAGES = [", "\n];")
        return tuple(re.findall(r'\["([a-z-]+)", "', table))

    def test_they_are_the_nine_and_they_are_in_order(self):
        self.assertEqual(DEPLOY_STAGES, self.names())

    def test_every_stage_the_flow_reports_is_one_of_them(self):
        used = set(re.findall(r'deployStage\("([a-z-]+)"', DEPLOY_BLOCK))
        self.assertTrue(used)
        self.assertEqual(set(), used - set(DEPLOY_STAGES))

    def test_an_unknown_name_is_refused_rather_than_rendered(self):
        helper = block("function deployStage(", "\nconst hexBytes")
        self.assertIn("there is no deploy stage called", helper)

    def test_the_flow_writes_to_the_existing_ledger_and_not_a_second_one(self):
        """`stageUpdate` is the verify flow's; this goes through it, once."""
        self.assertEqual(1, DEPLOY_BLOCK.count("stageUpdate("))
        self.assertIn("return stageUpdate(name, known[1]",
                      block("function deployStage(", "\nconst hexBytes"))


class TestTheModuleCanSatisfyWhatItImports(unittest.TestCase):
    """`WebAssembly.instantiate(module, {})` cannot link an emitted module.

    A module the server compiles from Rust links `libm` in statically and
    imports nothing, which is why an empty import object was enough until now.
    A module emitted from the document has no such luxury: wasm has no `sin`
    instruction, so every transcendental becomes an `env` import and an empty
    object fails at link time with a symbol name and no cause.
    """

    def test_the_port_instantiates_with_what_it_was_given(self):
        port = block("class WasmPort {", "\nclass WebSerialPort")
        self.assertIn("this.imports = options.imports || wasmImports()", port)
        self.assertIn("WebAssembly.instantiate(this.module, this.imports)", port)

    def test_every_function_the_language_offers_has_an_import(self):
        """Derived from the catalogue rather than transcribed from it.

        A function added to `expr.FUNCTIONS` with a `libm::` rendering is a
        function an emitted module can import, and a page that has not got it
        fails at link time on somebody's model rather than here.
        """
        from model_based.expr import FUNCTIONS

        table = block("const LIBM_UNARY = {", "\nfunction wasmImports()")
        wanted = set()
        for fn in FUNCTIONS.values():
            wanted |= set(re.findall(r"libm::(\w+)\(", fn.rust))
        self.assertTrue(wanted)
        for name in sorted(wanted):
            with self.subTest(name):
                self.assertRegex(table, rf"\b{name}:")

    def test_the_rounding_is_there_and_is_explained(self):
        """`Math.fround` on both sides, and an honest sentence about the limit.

        The module's arithmetic is `f32` and the browser's `Math` is `f64`.
        Rounding makes the imports agree with the oracle exactly; it does not
        make them agree with `libm` exactly, and a comment that implied it did
        would be the most expensive kind of wrong in this project.
        """
        prose = block("/* A module the SERVER compiles from Rust",
                      "function roundHalfEven")
        self.assertIn("Math.fround", block("function wasmImports()", "\n}"))
        self.assertIn("bit-identical to the ORACLE", prose)
        self.assertIn("2 ulps", prose)
        self.assertIn("It does NOT make them\n   identical to the Rust build",
                      prose)


# --------------------------------------------------------------------------
# Run: the two implementations of the loader, byte for byte
# --------------------------------------------------------------------------


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class BrowserCase(unittest.TestCase):
    """The page's pure functions, driven from Python.

    Opened from the filesystem rather than from a running service, because
    nothing below touches the network: `loaderFrame` and its two neighbours are
    functions of their arguments, and a server here would only add a way for
    this to skip. The editor's startup fetches fail and are ignored -- the
    functions are top-level declarations and exist regardless.
    """

    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch()
        except Exception as exc:  # pragma: no cover - browser not downloaded
            cls.playwright.stop()
            raise unittest.SkipTest(f"no browser: {exc}") from None
        cls.page = cls.browser.new_page()
        cls.page.goto(EDITOR_PATH.as_uri())

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def frame(self, command: int, body: bytes) -> bytes:
        return bytes(self.page.evaluate(
            "([command, body]) => Array.from("
            "  loaderFrame(command, Uint8Array.from(body)))",
            [command, list(body)]))

    def decode(self, frame: bytes) -> bytes:
        return bytes(self.page.evaluate(
            "(f) => Array.from(loaderCobsDecode(Uint8Array.from(f)))", list(frame)))

    def owns(self, frame: bytes) -> bool:
        return self.page.evaluate(
            "(f) => loaderOwnsFrame(Uint8Array.from(f))", list(frame))


class TestTheTwoLoadersFrameTheSameBytes(BrowserCase):
    """The same comparison the ESP ROM flasher gets, for the same reason.

    Both halves of that protocol are exercised against a virtual device, but
    the virtual device is also mine, so agreement there is not evidence that
    the two hosts agree with each other. This compares them directly, against
    vectors the Python exported from its own implementation: every request, its
    command, its body and its framing, hex for hex.
    """

    @classmethod
    def setUpClass(cls):
        if not VECTORS.exists():
            raise unittest.SkipTest(
                "tests/vectors/loader_vectors.json has not been exported yet")
        cls.vectors = json.loads(VECTORS.read_text(encoding="utf-8"))
        super().setUpClass()

    def unframe(self, wire_hex: str) -> tuple[int, bytes]:
        """A vector's frame, taken apart by the PYTHON so the JS can be asked
        to put the same thing back together."""
        from model_based.verify import cobs_decode

        wire = bytes.fromhex(wire_hex)
        self.assertEqual(0, wire[-1], "a loader frame ends with its delimiter")
        decoded = cobs_decode(wire[:-1])
        self.assertEqual(0xFF, decoded[0], "a loader frame starts with its channel")
        return decoded[1], decoded[2:]

    def test_there_are_vectors_to_replay(self):
        self.assertTrue(self.vectors)
        for vector in self.vectors:
            self.assertIn("request_hex", vector)

    def test_every_request_frames_identically_in_both(self):
        for vector in self.vectors:
            command, body = self.unframe(vector["request_hex"])
            with self.subTest(vector["name"]):
                self.assertEqual(vector["request_hex"],
                                 self.frame(command, body).hex(),
                                 vector.get("note", ""))

    def test_every_reply_unframes_identically_in_both(self):
        """The browser has to read a status byte and a digest back out again."""
        from model_based.verify import cobs_decode

        for vector in self.vectors:
            reply = bytes.fromhex(vector["reply_hex"])
            with self.subTest(vector["name"]):
                self.assertEqual(cobs_decode(reply[:-1]).hex(),
                                 self.decode(reply[:-1]).hex())

    def test_the_browser_recognises_both_halves_as_the_loader_s(self):
        for vector in self.vectors:
            with self.subTest(vector["name"]):
                self.assertTrue(self.owns(bytes.fromhex(vector["request_hex"])[:-1]))
                self.assertTrue(self.owns(bytes.fromhex(vector["reply_hex"])[:-1]))


class TestTheBrowserTellsTheTwoConversationsApart(BrowserCase):
    """One wire, two protocols, and the page may only decode one of them.

    The rule is that a decoded frame beginning `0xFF` is the loader's and
    everything else is telemetry bound for `/device/observe`. The awkward case
    is the lone `0x00`: it is not an empty frame to be discarded, it is the
    stream clock's tick, and the server's decoder needs it.
    """

    def frames_of(self, payload: bytes) -> bytes:
        from model_based.verify import cobs_encode

        return cobs_encode(payload)

    def test_a_loader_frame_is_the_loader_s(self):
        for command in range(0x01, 0x0A):
            for channel_byte in (command, command | 0x80):
                wire = self.frames_of(bytes([0xFF, channel_byte, 0x00]))
                with self.subTest(hex(channel_byte)):
                    self.assertTrue(self.owns(wire[:-1]))

    def test_a_telemetry_frame_is_not(self):
        for channel in range(0, 8):
            wire = self.frames_of(bytes([channel]) + b"\x01\x02\x03\x04")
            with self.subTest(channel=channel):
                self.assertFalse(self.owns(wire[:-1]))

    def test_a_frame_that_starts_with_a_zero_is_not(self):
        """Channel zero encodes as a code byte of 1, which is the other case."""
        wire = self.frames_of(b"\x00\xff\xff")
        self.assertEqual(0x01, wire[0])
        self.assertFalse(self.owns(wire[:-1]))

    def test_the_stream_clock_s_tick_is_telemetry(self):
        """A lone delimiter: an empty frame, and not the loader's."""
        self.assertFalse(self.owns(b""))

    def test_the_demultiplexer_hands_telemetry_back_untouched(self):
        """Interleave the two and check that what comes out is what went in.

        Driven through `PayloadLoader.drain` over a port that is a literal, so
        what is being tested is the split and nothing else.
        """
        from model_based.verify import cobs_encode

        telemetry = (cobs_encode(b"\x00\x11\x22") + b"\x00"
                     + cobs_encode(b"\x03\x44\x55"))
        stream = (cobs_encode(b"\xff\x81\x00") + telemetry[:5]
                  + telemetry[5:] + cobs_encode(b"\xff\x85\x00\xde\xad"))
        out = self.page.evaluate("""(bytes) => {
            const incoming = Uint8Array.from(bytes);
            const port = { take: () => incoming, write: async () => {} };
            const loader = new PayloadLoader(port);
            loader.drain();
            port.take = () => new Uint8Array(0);
            return {
              telemetry: Array.from(loader.takeTelemetry()),
              replies: loader.replies.map((r) => Array.from(r)),
            };
        }""", list(stream))
        self.assertEqual(telemetry.hex(), bytes(out["telemetry"]).hex())
        self.assertEqual([[0xFF, 0x81, 0x00], [0xFF, 0x85, 0x00, 0xDE, 0xAD]],
                         out["replies"])


class TestTheBrowserWritesWhatTheCommandLineWrites(BrowserCase):
    """The whole transfer, request for request, against the Python's own.

    The vectors above pin the framing; this pins the CONVERSATION -- which
    commands come out, in what order, with which bodies -- and it is recorded
    from `payload_loader.PayloadLoader.write` rather than transcribed from it,
    so what is being compared is two implementations and not one
    implementation and my reading of it. Exactly the technique
    `test_e2e_browser` uses on the ESP ROM flasher, for exactly the same
    reason: both halves of this protocol are mine, so agreement against my own
    virtual host is not evidence that the two hosts agree with each other.

    The cases that make it worth running are the ones a careful reader gets
    wrong: the four magic bytes that are never sent, so the first offset is 4
    and not 0; and the tail chunk padded up to a word with 0xFF, which is a
    flash-programming rule rather than a protocol one.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from model_based import payload_loader  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("model_based.payload_loader does not exist yet")
        super().setUpClass()

    def cli_requests(self, blob: bytes):
        """Every request the Python loader issues for this payload, in order."""
        from model_based import payload_loader as pl

        seen = []

        class Recorder(pl.PayloadLoader):
            def __init__(self):
                # No link and no patience: the timeouts are not what is being
                # compared, and constructing a real one would need a port.
                self.timeout = self.slow = 0.0
                self.greeting = b""

            def request(self, cmd, body=b"", timeout=None, check=True):
                seen.append([cmd, list(body)])
                #: END and RESET read a `u16` length out of the reply, so the
                #: recorder has to answer with one. An empty greeting will do.
                return pl.Reply(cmd=cmd, status=pl.E_OK, body=b"\x00\x00")

        Recorder().write(blob)
        return seen

    def browser_requests(self, blob: bytes):
        """The same, from the page, decoded back out of its own framing.

        `command` is replaced BELOW the framing, so the bytes counted here
        still went through `loaderFrame` -- what is stubbed out is the wire and
        the wait, not the protocol.
        """
        from model_based.verify import cobs_decode

        sent = self.page.evaluate("""async (bytes) => {
            const sent = [];
            const port = {
              take: () => new Uint8Array(0),
              write: async (frame) => { sent.push(Array.from(frame)); },
            };
            const loader = new PayloadLoader(port);
            loader.command = async function (command, body) {
              await port.write(loaderFrame(command, body || new Uint8Array(0)));
              return Uint8Array.from([0, 0]);
            };
            await loader.writePayload(Uint8Array.from(bytes));
            return sent;
        }""", list(blob))
        out = []
        for frame in sent:
            decoded = cobs_decode(bytes(frame)[:-1])
            self.assertEqual(0xFF, decoded[0], "a loader frame carries its channel")
            out.append([decoded[1], list(decoded[2:])])
        return out

    def test_a_payload_of_several_chunks_is_written_identically(self):
        import os

        # Deliberately not a whole number of chunks, and deliberately not a
        # whole number of words either, so the tail exercises both rules.
        blob = b"MBWP" + os.urandom(512 * 3 + 137)
        self.assertEqual(self.cli_requests(blob), self.browser_requests(blob),
                         "the two hosts do not write the same payload")

    def test_a_payload_shorter_than_one_chunk_is_too(self):
        blob = b"MBWP" + bytes(range(70))
        self.assertEqual(self.cli_requests(blob), self.browser_requests(blob))

    def test_a_payload_that_is_exactly_the_magic_writes_no_data(self):
        """The degenerate end of the loop, where an off-by-one lives."""
        from model_based import payload_loader as pl

        written = self.browser_requests(b"MBWP")
        self.assertEqual([pl.CMD_BEGIN, pl.CMD_END],
                         [command for command, _ in written])
        self.assertEqual(self.cli_requests(b"MBWP"), written)

    def test_the_magic_is_never_on_the_wire(self):
        """The part writes it itself, once END has checked what landed.

        So an interrupted transfer reads back as an empty slot rather than as
        a payload that traps, and that property only holds if the host really
        does start at offset four.
        """
        from model_based import payload_loader as pl

        blob = b"MBWP" + bytes([0xA5]) * 600
        first = next(body for command, body in self.browser_requests(blob)
                     if command == pl.CMD_DATA)
        self.assertEqual([4, 0, 0, 0], first[:4], "the first chunk goes at 4")
        self.assertNotIn(b"MBWP", b"".join(
            bytes(body[4:]) for command, body in self.browser_requests(blob)
            if command == pl.CMD_DATA))

    def test_the_clock_modes_are_the_python_s_numbers(self):
        """`stream` is 1 and `wall` is 0, and the page asks by name.

        Getting these the wrong way round would deploy cleanly and then
        compare a wall-clocked part against a stream-clocked model, which
        fails as a behaviour mismatch nowhere near its cause.
        """
        from model_based.payload import CLOCK_MODES

        self.assertEqual(CLOCK_MODES, self.page.evaluate("() => LOADER_CLOCK"))
        for mode, value in CLOCK_MODES.items():
            body = self.page.evaluate("""async (mode) => {
                let sent = null;
                const port = {
                  take: () => new Uint8Array(0),
                  write: async (frame) => { sent = Array.from(frame); },
                };
                const loader = new PayloadLoader(port);
                loader.command = async function (command, body) {
                  await port.write(loaderFrame(command, body));
                  return new Uint8Array(0);
                };
                await loader.setClock(mode);
                return sent;
            }""", mode)
            with self.subTest(mode):
                from model_based.payload_loader import frame

                self.assertEqual(frame(0x06, bytes([value])).hex(),
                                 bytes(body).hex())


class TestThePageSuppliesWhatAPayloadMayImport(BrowserCase):
    """An emitted module imports `env.sinf`; an empty import object cannot link.

    `payload.HOST_MATH_IMPORTS` is the bounded list the host firmware promises,
    derived from `expr.FUNCTIONS` so that adding a function to the language
    adds it to the promise. The page has to keep exactly that promise: a name
    short and the module will not instantiate, a name extra and the page is
    quietly more capable than the part, which is the worse of the two because
    a preview would pass and the deploy would not.
    """

    @classmethod
    def setUpClass(cls):
        try:
            from model_based.payload import HOST_MATH_IMPORTS  # noqa: F401
        except ImportError:
            raise unittest.SkipTest("model_based.payload does not exist yet")
        super().setUpClass()

    def test_the_page_provides_exactly_that_list(self):
        from model_based.payload import HOST_MATH_IMPORTS

        self.assertEqual(
            set(HOST_MATH_IMPORTS),
            set(self.page.evaluate("() => Object.keys(wasmImports().env)")))

    def test_what_it_computes_is_what_the_oracle_computes(self):
        """The claim the comment in the page makes, checked rather than asserted.

        The oracle evaluates in Python floats and rounds to `f32` at each step;
        the page rounds the argument in and the result out with `Math.fround`.
        Those are the same operation, so for every function the browser has
        natively the two agree to the bit -- which is what makes a preview
        worth looking at. Where they would not agree is against `libm`'s own
        single-precision kernels, and the page says so in as many words.
        """
        import math

        from model_based.expr import single

        native = {
            "sqrtf": math.sqrt, "expf": math.exp, "logf": math.log,
            "log2f": math.log2, "log10f": math.log10, "sinf": math.sin,
            "cosf": math.cos, "tanf": math.tan, "atanf": math.atan,
            "tanhf": math.tanh, "floorf": math.floor, "ceilf": math.ceil,
            "fabsf": math.fabs,
        }
        for name, fn in native.items():
            for x in (0.5, 1.0, 2.5, 7.125, 0.0001):
                with self.subTest(name=name, x=x):
                    self.assertEqual(
                        single(fn(single(x))),
                        self.page.evaluate(
                            "([name, x]) => wasmImports().env[name](x)", [name, x]))

    def test_the_four_it_cannot_do_say_so_rather_than_guessing(self):
        """`erf`, `erfc`, `lgamma` and `tgamma` have no JavaScript.

        A hand-rolled one would disagree with the chip, and a preview that
        disagrees for a reason that is not in the model is worse than a
        preview that declines.
        """
        for name in ("erff", "erfcf", "lgammaf", "tgammaf"):
            with self.subTest(name):
                message = self.page.evaluate(
                    "(name) => { try { wasmImports().env[name](1); return ''; }"
                    "            catch (error) { return error.message; } }", name)
                self.assertIn("this page has no", message)
                self.assertIn("Verify", message)


class TestThePageDeploysThePayloadAndPreviewsTheModule(unittest.TestCase):
    """Two artefacts, and sending the wrong one is a whole class of bug.

    `describe_payload` returns the bare module AND the packed payload because
    they are for different things: `WebAssembly.instantiate` takes the module,
    and the loader takes the container with the header and the timer table in
    front of it. A page that wrote the module would produce a slot whose first
    word is not `MBWP`, which reads back as empty -- a deploy that reports
    success and changes nothing.
    """

    def test_the_preview_instantiates_the_module(self):
        preview = block("async function previewPayload(", "\nasync function deployOverPort")
        self.assertIn("bytesFromBase64(built.wasm)", preview)
        self.assertNotIn("built.payload", preview)

    def test_the_deploy_writes_the_packed_payload(self):
        """The container goes on the wire; the module is only ever hashed.

        Writing the module instead would produce a slot whose first word is
        not `MBWP`, which reads back as empty -- a deploy that reports success
        and changes nothing.
        """
        over = block("async function deployOverPort(", "\nasync function runDeploy")
        self.assertIn("const blob = bytesFromBase64(built.payload)", over)
        self.assertIn("loader.writePayload(blob", over)
        for line in over.splitlines():
            if "built.wasm" in line:
                with self.subTest(line.strip()):
                    self.assertIn("moduleDigest(", line)

    def test_the_attestation_does_not_depend_on_a_secure_context(self):
        """The comparand is the server's digest, not one the page must compute.

        This stage used to hash the module with `crypto.subtle`, which exists
        only in a secure context -- so over plain http the whole stage
        reported NOT CHECKED and went red on a deploy that had worked. That is
        a verification gap created by an API shape rather than by anything
        about the deploy, and the fix was to change the API: `describe_payload`
        returns `module_sha256`, so the comparison is a string comparison.
        """
        over = block("async function deployOverPort(", "\nasync function runDeploy")
        self.assertIn("const expected = built.module_sha256", over)
        self.assertIn("digest.payloadSha256 === expected", over)
        self.assertNotIn("NOT CHECKED.", over,
                         "the stage can always attest now; a NOT CHECKED "
                         "branch here would be unreachable text pretending "
                         "to be a safeguard")

    def test_the_digest_compared_is_the_module_s(self):
        """What DIGEST answers with, which is not what `sha256` in the answer is.

        The loader hashes the wasm that follows the timer table -- the header
        carries `payload_len` and `payload_crc32` over exactly those bytes and
        `VirtualHost._digest` hashes exactly those bytes -- while
        `describe_payload`'s `sha256` is of the whole packed container. They
        are different numbers, and comparing them turned a deploy that had
        worked perfectly into a red `verify-payload`, which is the most
        expensive kind of wrong a ledger can be.
        """
        over = block("async function deployOverPort(", "\nasync function runDeploy")
        self.assertIn("digest.payloadSha256 === expected", over)
        self.assertIn("const expected = built.module_sha256", over)
        self.assertIn("moduleDigest(bytesFromBase64(built.wasm))", over)

    def test_a_page_that_cannot_cross_check_says_which_check_it_skipped(self):
        """`crypto.subtle` is behind a secure context, like Web Serial.

        The page's own hash is now a SECOND check rather than the only one: it
        hashes the `wasm` field, while the bytes that travelled were the
        `payload` field, so the two agreeing exercises both halves of one
        answer against each other. Outside a secure context it cannot run.

        The rule being kept is the same one as before -- a check that did not
        happen must not render as one that did -- but it now applies to the
        cross-check alone, and the detail has to SAY which check was skipped.
        A stage that silently drops a comparison is the thing this project
        keeps finding, one layer down.
        """
        over = block("async function deployOverPort(", "\nasync function runDeploy")
        self.assertIn("const agrees = mine === null || mine === expected", over)
        self.assertIn("not cross-checked", over)
        self.assertIn("no SubtleCrypto outside a ", over)
        self.assertIn("matches && agrees", over,
                      "a disagreement between the two fields of one answer "
                      "must fail the stage, not be reported beside a tick")

    def test_the_two_digests_really_are_different_numbers(self):
        """Read from the Python, so the case above is not merely my opinion."""
        try:
            import base64
            import hashlib
            import json

            from model_based.deploy import describe_payload
        except ImportError:
            self.skipTest("model_based.deploy does not exist yet")
        document = json.loads(
            (ROOT / "src/model_based/example-system.json").read_text(encoding="utf-8"))
        described = describe_payload(document)
        module = base64.b64decode(described["wasm"])
        self.assertNotEqual(hashlib.sha256(module).hexdigest(), described["sha256"])
        self.assertEqual(len(module), described["wasm_size"])
        # And the one the loader answers with is the module's, named so that
        # the page never has to work out which of the two it wanted.
        self.assertEqual(hashlib.sha256(module).hexdigest(),
                         described["module_sha256"])

    def test_nothing_is_reset_on_the_way_in(self):
        """The reason this protocol exists rather than the ROM flasher.

        Half the value of a wasm payload is that the host firmware, the HAL and
        the radio stay up while the model underneath them changes. A deploy
        that opened with a reset would have thrown that away before the first
        byte -- and it would have looked like it worked.
        """
        over = block("async function deployOverPort(", "\nasync function runDeploy")
        self.assertNotIn("port.reset(", over)
        self.assertIn("No reset.", over)


if __name__ == "__main__":
    unittest.main()
