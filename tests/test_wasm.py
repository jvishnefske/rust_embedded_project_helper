"""The model, compiled to WebAssembly, and the claims that go with it.

The editor could already simulate a document, but it did so by posting it to
the server and letting a native binary answer -- a good answer about the model
and a poor one about the artefact. These cases are about the artefact: that the
generated crate compiles to `wasm32-unknown-unknown` with no `wasm-bindgen`, no
allocator and no glue; that the module exports a FIXED interface which does not
vary with the document, so the page's driver is written once and never
regenerated; and that what it produces is byte-for-byte what the host simulator
produces.

That last one is the sharp check, and it is stronger than the equivalence
matrix. Equivalence digests DECODED telemetry, so two substrates that framed
the same values differently would still agree. This compares the bytes, which
is the only way to notice that they did.

The reason it can be that strong is a property of the existing design rather
than of anything added here: the library is `#![no_std]`, so a transcendental
goes through the `libm` crate on BOTH sides rather than through glibc on one
and a wasm shim on the other, and `Saturate` renders as a ternary rather than
as `f32::min`, so the one genuine wasm/x86 divergence -- what `min` does with a
NaN -- is unreachable.
"""

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from model_based.codegen_wasm import ABI, WASM_TARGET, output_capacity, wasm_exports
from model_based.device import DeviceBinding
from model_based.esp32 import firmware_sources
from model_based.project import document_from_dict

try:
    from model_based import service
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    # `service.py` imports fastapi at module scope. The test below only reads
    # its source, but reading it still requires importing it.
    service = None

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src/model_based/example-system.json"
#: The model with a live clock rule: `--clock=stream` has something to do on
#: this one, which is what makes the byte-identity check worth running.
SENSOR = ROOT / "examples/sensor-node.json"
THERMOSTAT = ROOT / "examples/thermostat.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def document(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def has_target() -> bool:
    if CARGO is None:
        return False
    try:
        done = subprocess.run(["rustup", "target", "list", "--installed"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return WASM_TARGET in done.stdout


def has_wasmtime() -> bool:
    try:
        import wasmtime  # noqa: F401
    except ImportError:
        return False
    return True


# --------------------------------------------------------------------------
# Read, so they hold where no toolchain is installed
# --------------------------------------------------------------------------


class TestTheModuleIsBareByConstruction(unittest.TestCase):
    """`wasm-bindgen` exists to marshal types this interface never uses.

    Input is one byte per call, which `App::push` already was, and output is a
    `static` buffer drained after each call. Nothing here is a `String`, a
    `Vec` or a closure, so the tool that marshals them would buy nothing and
    would cost a second host CLI pinned to the crate version, a JavaScript glue
    module in an editor that has no build step, and an allocator in a crate
    whose README says it has none.
    """

    def bin(self, path: Path) -> str:
        doc = document(path)
        assert doc.device is not None
        return firmware_sources(doc, doc.device)["src/bin/wasm.rs"]

    def test_it_is_generated_for_every_model_that_binds_a_device(self):
        for path in (EXAMPLE, SENSOR, THERMOSTAT):
            with self.subTest(path.name):
                self.assertIn("#![no_std]", self.bin(path))
                self.assertIn("#![no_main]", self.bin(path))

    def test_it_names_no_binding_generator_and_no_allocator(self):
        for path in (EXAMPLE, SENSOR, THERMOSTAT):
            text = self.bin(path)
            with self.subTest(path.name):
                self.assertNotIn("wasm_bindgen", text)
                self.assertNotIn("wasm-bindgen", text)
                self.assertNotIn("alloc", text)
                self.assertNotIn("extern crate", text)

    def test_the_manifest_pulls_in_nothing_for_the_browser(self):
        """A wasm build must not add a dependency the chip build does not have.

        If it did, the claim that this is the same crate would stop being true
        at the manifest, which is the first place anybody looks.
        """
        for path in (EXAMPLE, SENSOR, THERMOSTAT):
            doc = document(path)
            assert doc.device is not None
            manifest = firmware_sources(doc, doc.device)["Cargo.toml"]
            with self.subTest(path.name):
                self.assertIn('name = "wasm"', manifest)
                self.assertNotIn("wasm-bindgen", manifest)
                # No `[target.wasm32-...]` section either: nothing is pulled in
                # for the browser that a chip build does not already have.
                self.assertNotIn("[target.wasm32", manifest)

    def test_the_panic_handler_traps_rather_than_spinning(self):
        """A spinning handler in a page is an unkillable tab.

        And it would present as "the wasm substrate hangs" rather than as "the
        model panicked", which is the wrong diagnosis arrived at slowly.
        """
        for path in (EXAMPLE, SENSOR):
            text = self.bin(path)
            # The body of the handler, not the prose above it: the doc comment
            # names `loop {}` in order to say why this one is not that.
            body = text.split("#[panic_handler]", 1)[1].split("}", 1)[0]
            with self.subTest(path.name):
                self.assertIn("core::arch::wasm32::unreachable()", body)
                self.assertNotIn("loop", body)

    def test_the_stream_clock_rule_lives_in_the_generated_rust(self):
        """Not as an `if (byte === 0)` in the page's driver.

        A rule spelled out at two call sites is a rule that drifts, and the
        whole claim being made about this module is that it does not.
        """
        doc = document(SENSOR)
        assert doc.device is not None and doc.device.timers
        text = self.bin(SENSOR)
        self.assertIn("if byte == 0 {", text)
        for timer in doc.device.timers:
            self.assertIn(f"app().on_{timer.event}(&mut Buffer);", text)

    def test_the_interface_does_not_vary_with_the_model(self):
        """What lets the page carry one hand-written driver, forever.

        An ABI shaped by the model -- a function per timer, say -- would force
        generated JavaScript, which forces a build step, which brings back the
        entire argument for `wasm-bindgen`.
        """
        for path in (EXAMPLE, SENSOR, THERMOSTAT):
            text = self.bin(path)
            with self.subTest(path.name):
                for name in ABI:
                    self.assertIn(f'pub extern "C" fn {name}(', text)

    def test_a_model_with_no_timers_still_exports_the_whole_interface(self):
        """Zero is an answer `timers()` is allowed to give.

        The interface has to be the same shape for a model with no clock, or
        the page's driver would need to know which kind of model it had -- and
        a driver that reads the model is a driver that has to be regenerated.
        """
        no_timers = [path for path in (EXAMPLE, SENSOR, THERMOSTAT)
                     if not document(path).device.timers]
        self.assertTrue(no_timers, "no example binds a device without timers")
        for path in no_timers:
            text = self.bin(path)
            with self.subTest(path.name):
                self.assertIn("fn timers() -> u32 {\n    0\n}", text)
                for name in ABI:
                    self.assertIn(f'pub extern "C" fn {name}(', text)

    def test_the_output_buffer_is_sized_for_a_burst_not_a_frame(self):
        """One clock pulse fires every timer, and each may publish."""
        self.assertGreaterEqual(output_capacity(64), 4096)
        self.assertGreaterEqual(output_capacity(4096), 4096 * 4)

    def test_the_linker_is_told_there_is_no_entry_point(self):
        """`#![no_main]` and a linker looking for `main` is a confusing failure."""
        doc = document(SENSOR)
        assert doc.device is not None
        config = firmware_sources(doc, doc.device)[".cargo/config.toml"]
        self.assertIn(f"[target.{WASM_TARGET}]", config)
        self.assertIn("--no-entry", config)


class TestTheExportReaderReadsExports(unittest.TestCase):
    """The build stage's own check, checked."""

    def test_it_refuses_something_that_is_not_a_module(self):
        with self.assertRaises(ValueError):
            wasm_exports(b"not a wasm module at all")

    def test_an_empty_module_exports_nothing(self):
        self.assertEqual(set(), wasm_exports(b"\0asm\x01\x00\x00\x00"))


# --------------------------------------------------------------------------
# Built, which needs a toolchain
# --------------------------------------------------------------------------


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{WASM_TARGET} not installed")
class TestItCompilesAndExportsTheInterface(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from model_based.verify import artifact, build_pipeline, build_root

        cls.document = document(SENSOR)
        assert cls.document.device is not None
        cls.report, _image, cls.steps = build_pipeline(cls.document, wasm=True)
        cls.stage = next(
            (s for s in cls.report.stages if s.name == "build-wasm"), None)
        cls.module = artifact(build_root(cls.document, cls.document.device),
                              "wasm.wasm")

    def test_the_stage_ran_and_passed(self):
        self.assertIsNotNone(self.stage, [s.name for s in self.report.stages])
        self.assertTrue(self.stage.ok, self.stage.detail[-2000:])

    def test_the_stage_sits_before_the_chip_build(self):
        """`build-firmware` returns early when the chip toolchain is missing.

        Putting the module after it would mean the median evaluator -- anybody
        who has not run `espup install` -- got no module for want of something
        the module does not need. That bug has already cost this project the
        host row of its own headline comparison once.
        """
        names = [s.name for s in self.report.stages]
        self.assertLess(names.index("build-wasm"), names.index("build-firmware"))
        self.assertLess(names.index("build-host"), names.index("build-wasm"))

    def test_the_module_exports_the_whole_interface_and_its_memory(self):
        exported = wasm_exports(self.module.read_bytes())
        self.assertEqual(set(), set(ABI) - exported)
        self.assertIn("memory", exported)

    def test_it_was_built_on_stable_rather_than_a_vendor_fork(self):
        """A browser artefact should not need somebody's fork of Rust.

        And it must not: the `esp` toolchain ships no `wasm32-unknown-unknown`
        std, so an Xtensa binding's `rust-toolchain.toml` would fail the build
        with a missing `core` and say nothing about wasm.
        """
        self.assertEqual("stable", self.stage.evidence.get("toolchain"))


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{WASM_TARGET} not installed")
class TestTheModuleDoesNotNeedTheChipToolchain(unittest.TestCase):
    """The same bug as `test_the_host_does_not_need_the_chip_toolchain`.

    That one cost this project the host row of its own headline comparison:
    `observe_host` skipped when the CHIP image was missing, so anybody without
    the part's toolchain -- for an Xtensa part, anybody who has not run `espup
    install`, which is the median evaluator -- watched it build for half a
    minute and was then told NOT COMPARED.

    A browser artefact has even less to do with the chip's toolchain than the
    host simulator does, so `stop_after` exists and both the substrate and the
    editor's endpoint pass it. This machine has the toolchain, so the bug would
    be invisible here; this takes it away.
    """

    def test_stopping_at_the_module_does_not_run_the_chip_build(self):
        from model_based.verify import build_pipeline

        report, image, _steps = build_pipeline(
            document(SENSOR), wasm=True, stop_after="build-wasm")
        names = [s.name for s in report.stages]
        self.assertIn("build-wasm", names)
        self.assertNotIn("build-firmware", names)
        self.assertNotIn("image", names)
        self.assertIsNone(image)
        self.assertTrue(report.ok, [(s.name, s.detail) for s in report.stages])

    @unittest.skipIf(service is None, "fastapi not installed")
    def test_the_substrate_and_the_editor_both_ask_for_that(self):
        """Checked by reading: the alternative is remembering."""
        import inspect

        from model_based import equivalence

        for source in (inspect.getsource(equivalence.observe_wasm),
                       inspect.getsource(service.device_wasm)):
            self.assertIn('stop_after="build-wasm"', source)


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{WASM_TARGET} not installed")
@unittest.skipUnless(has_wasmtime(), "wasmtime is not installed")
class TestTheModuleSaysWhatTheSimulatorSays(unittest.TestCase):
    """The sharp check: identical bytes, not merely identical meanings.

    Strictly stronger than the equivalence matrix, which digests decoded
    telemetry and would therefore accept two substrates that framed the same
    values differently. Run against the model whose clock rule is live, because
    a model with no timers cannot exercise the rule this is guarding.
    """

    @classmethod
    def setUpClass(cls):
        from model_based.equivalence import drive_wasm
        from model_based.verify import artifact, build_pipeline, build_root

        cls.document = document(SENSOR)
        assert cls.document.device is not None
        report, _image, steps = build_pipeline(cls.document, wasm=True)
        built = next((s for s in report.stages if s.name == "build-wasm"), None)
        if built is None or not built.ok:
            raise unittest.SkipTest(
                f"the module was not built: {built.detail if built else 'no stage'}")
        root = build_root(cls.document, cls.document.device)
        cls.stream = b"".join(step.frame for step in steps)
        cls.said = drive_wasm(artifact(root, "wasm.wasm").read_bytes(), cls.stream)
        simulator = artifact(root, "sim")
        proc = subprocess.run([str(simulator), "--clock=stream"], input=cls.stream,
                              capture_output=True, timeout=120)
        cls.simulated = proc.stdout

    def test_it_said_something(self):
        self.assertTrue(self.said, "the module produced no bytes at all")

    def test_the_bytes_are_identical(self):
        self.assertEqual(self.simulated.hex(), self.said.hex())


@unittest.skipUnless(CARGO, "cargo not on PATH")
@unittest.skipUnless(has_target(), f"{WASM_TARGET} not installed")
@unittest.skipUnless(has_wasmtime(), "wasmtime is not installed")
class TestTheSubstrateAgreesWithTheOracle(unittest.TestCase):
    """`mbsys equivalence --substrate wasm`, which is the shipped claim."""

    @classmethod
    def setUpClass(cls):
        from model_based.equivalence import equivalence

        cls.result = equivalence(document(SENSOR),
                                 substrates=("oracle", "host", "wasm"))

    def test_the_module_answered(self):
        ran = {o.substrate for o in self.result.ran}
        self.assertIn("wasm", ran, self.result.table())

    def test_it_agrees_with_the_others(self):
        self.assertTrue(self.result.agree, self.result.table())
        self.assertFalse(self.result.vacuous, self.result.table())


class TestThePageStillDoesNotParseAFrame(unittest.TestCase):
    """`DESIGN.md`: "Decode on the server. The browser never parses a frame."

    Running the model in the page is the one change most likely to have
    weakened that rule by accident, so it is checked by reading rather than
    remembered. `WasmPort` moves bytes into and out of linear memory; the
    framing executing in the page is the GENERATED RUST a board would run,
    which is a strengthening of the rule and not an exception to it.

    Deploying a payload is the SECOND such change, and it goes further: the
    page now frames loader commands itself, and has to separate two
    conversations sharing one wire in order to know which bytes are the
    loader's. That is the closest anything here comes to breaking the rule, so
    the cases below do not relax to accommodate it. They add a named
    carve-out -- two functions, `loaderCobsEncode` and `loaderCobsDecode`,
    inside one block, reachable only for frames the loader has already claimed
    -- and then make the rule sharper than it was: the page-wide check that no
    OTHER decoder exists anywhere did not previously exist, because until now
    there was nothing to carve out and nothing to be careful about.

    The line being drawn is between a protocol and a payload. Framing a
    loader command and unframing its reply is a conversation with a loader:
    the bytes are a command byte, a status byte and a digest, and none of them
    mean anything in the document. Decoding telemetry is interpreting the
    MODEL, and that happens once, in Python, on the server.
    """

    @classmethod
    def setUpClass(cls):
        cls.editor = (ROOT / "src/model_based/editor.html").read_text(encoding="utf-8")
        start = cls.editor.index("class WasmPort {")
        cls.source = cls.editor[start:cls.editor.index("\nclass ", start + 1)]
        # The loader block: from its first constant to the start of the next
        # banner. Everything the page is allowed to frame lives between these.
        cls.loader_at = cls.editor.index("const LOADER_CHANNEL")
        cls.loader = cls.editor[cls.loader_at:
                                cls.editor.index("\n * Wiring", cls.loader_at)]
        # The deploy flow: the card, the four buttons and the run behind them.
        deploy_at = cls.editor.index("const DEPLOY_STAGES")
        cls.deploy = cls.editor[deploy_at:
                                cls.editor.index("\n * The flasher", deploy_at)]

    #: Names that only appear in code that is taking a frame apart.
    FORBIDDEN = ("decodeFrame", "channelIndex", "DataView", "getFloat32",
                 "getUint16", "getInt16", "Float32Array", "decode_message")

    def test_the_port_decodes_nothing(self):
        for forbidden in ("cobs", "Cobs", "COBS") + self.FORBIDDEN:
            with self.subTest(forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_it_only_moves_bytes_across_the_boundary(self):
        """Its whole surface is the module's ABI and the port contract."""
        for expected in ("memory.buffer", "out_ptr()", "push_stream", "push("):
            with self.subTest(expected):
                self.assertIn(expected, self.source)

    def test_it_keeps_the_same_five_method_contract_as_the_other_ports(self):
        """Strictly additive, or everything that drives a port grows a branch."""
        for method in ("async open()", "async write(", "take()",
                       "async reset(", "async close()"):
            with self.subTest(method):
                self.assertIn(method, self.source)

    def test_the_page_still_asks_the_server_to_decode(self):
        """The other half: `ingest` posts hex and gets fields back."""
        self.assertIn('api("/device/live"', self.editor)
        self.assertIn('api("/device/observe"', self.editor)

    # -- the carve-out, which is a list of two names and not a relaxation ---

    def test_the_only_decoder_in_the_page_is_the_loader_s(self):
        """Named, narrow, and checked by call site rather than by spelling.

        The page is allowed exactly two functions whose name contains `cobs`,
        both of them prefixed with what they are permitted to touch. Prose may
        say `COBS` as often as it likes -- three comments do -- so this looks
        for a CALL: an identifier followed by an open bracket. A second
        decoder introduced anywhere, under any name containing `cobs`, fails
        here; one under a name that does not is caught by `FORBIDDEN` above.
        """
        allowed = {"loaderCobsEncode", "loaderCobsDecode"}
        calls = [(m.start(), m.group(1)) for m in
                 re.finditer(r"([A-Za-z_$][\w$]*[Cc][Oo][Bb][Ss][\w$]*)\s*\(",
                             self.editor)]
        self.assertTrue(calls, "the loader's own framing has gone missing")
        for at, name in calls:
            with self.subTest(name):
                self.assertIn(name, allowed)
                self.assertGreaterEqual(at, self.loader_at)
                self.assertLess(at, self.loader_at + len(self.loader))

    def test_the_decoder_is_only_reached_for_a_frame_the_loader_owns(self):
        """One call site, and it is inside the `if` that claimed the frame.

        This is the whole argument that framing loader commands does not
        weaken the rule. If the page ever decoded first and dispatched
        afterwards, it would be parsing telemetry in order to decide that it
        was telemetry, and the rule would be gone while every other case here
        still passed.
        """
        sites = [line.strip() for line in self.loader.splitlines()
                 if "loaderCobsDecode(" in line
                 and not line.lstrip().startswith("function ")]
        self.assertEqual(1, len(sites), sites)
        self.assertIn("loaderOwnsFrame(", sites[0])

    def test_the_demultiplexer_reads_two_bytes_and_decodes_nothing(self):
        """`loaderOwnsFrame` is the rule, so it is read here in full.

        A COBS frame is a code byte and then data, so the first byte of the
        decoded frame is the second byte of the encoded one unless the code is
        1 -- and that case means the frame starts with a zero, which the
        loader's channel is not. Two byte comparisons, no decode, and
        everything else handed on untouched.
        """
        body = self.loader.split("function loaderOwnsFrame(", 1)[1].split("}", 1)[0]
        self.assertIn("LOADER_CHANNEL", body)
        self.assertNotIn("loaderCobsDecode", body)
        for forbidden in self.FORBIDDEN:
            with self.subTest(forbidden):
                self.assertNotIn(forbidden, body)

    def test_a_frame_that_is_not_the_loader_s_is_kept_whole(self):
        """Telemetry goes back out in the bytes it arrived in, delimiter and all.

        Re-encoding it would be a decode; dropping the delimiter would hand
        the server a stream it cannot split. The lone `0x00` that is the
        stream clock's tick survives this for the same reason.
        """
        drain = self.loader.split("  drain() {", 1)[1].split("\n  }", 1)[0]
        self.assertIn("this.telemetry.push(...frame, 0)", drain)

    # -- and the deploy flow, which is the thing that made all that necessary

    def test_the_deploy_flow_parses_nothing_either(self):
        for forbidden in ("cobs", "Cobs", "COBS") + self.FORBIDDEN:
            with self.subTest(forbidden):
                self.assertNotIn(forbidden, self.deploy)

    def test_the_deploy_flow_posts_what_it_heard_to_be_decoded(self):
        """The new code path's half of the bargain.

        It may emit a payload and it may talk to a loader; what came back from
        the device still goes to `/device/observe` as hex and comes back as
        fields already compared against the model.
        """
        self.assertIn('api("/device/observe"', self.deploy)
        self.assertIn("observed_hex", self.deploy)
        judge = self.deploy.split("async function judgeTelemetry(", 1)[1]
        judge = judge.split("\n}", 1)[0]
        self.assertIn('api("/device/observe"', judge)
        # Every stage that reports on telemetry goes through that one function.
        self.assertEqual(1, self.deploy.count('deployStage("behaviour"'))
        self.assertIn("judgeTelemetry(", self.deploy.split(
            "async function previewPayload(", 1)[1])


class TestTheSubstrateIsInTheMatrix(unittest.TestCase):
    """Named in `SUBSTRATES`, or `--substrate wasm` is not a thing to ask for."""

    def test_it_is_listed_and_ordered_before_the_physical_ones(self):
        from model_based.equivalence import SUBSTRATES

        self.assertIn("wasm", SUBSTRATES)
        self.assertLess(SUBSTRATES.index("wasm"), SUBSTRATES.index("mcu"))

    def test_the_browser_substrate_still_means_the_browser(self):
        """Repointing it at wasm would LOSE coverage, not gain it.

        Most of what that row is for is the ROM-loader emulation and the
        bridge; a module exercises neither.
        """
        import inspect

        from model_based.equivalence import observe_browser

        source = inspect.getsource(observe_browser)
        self.assertIn("playwright", source)


if __name__ == "__main__":
    unittest.main()
