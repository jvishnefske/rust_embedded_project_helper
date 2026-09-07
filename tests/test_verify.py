"""The whole chain, in one test.

This is the test the rest of the project exists to make possible: a document
goes in, a flashable image comes out, a device is written to and interrogated,
and what it says is compared against what the model says it should say. It is
slow -- it invokes cargo -- and it is the only test that would catch a
generator that compiles and lies.

The build directory is content-addressed and reused, so the first run pays for
esp-hal and the rest do not.
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from model_based.esp_rom import SlipReader, VirtualDevice, flash_program, parse_response
from model_based.project import document_from_dict
from model_based.verify import (
    build_pipeline,
    cobs_decode,
    cobs_encode,
    compare_observed,
    default_script,
    document_digest,
    verify,
)

CARGO = os.environ.get("CARGO") or shutil.which("cargo")
EXAMPLE = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-system.json"


def example():
    return document_from_dict(json.loads(EXAMPLE.read_text(encoding="utf-8")))


class TestFraming(unittest.TestCase):
    """COBS is implemented in Python here and in Rust in the firmware."""

    def test_round_trip_including_the_bytes_that_need_escaping(self):
        for payload in (b"", b"\x00", b"\x00\x00", b"hello", bytes(range(255)),
                        b"\x01" * 300, bytes(254) + b"\x01"):
            with self.subTest(len(payload)):
                encoded = cobs_encode(payload)
                self.assertNotIn(0, encoded[:-1], "only the delimiter may be zero")
                self.assertEqual(encoded[-1], 0)
                self.assertEqual(cobs_decode(encoded[:-1]), payload)


class TestScript(unittest.TestCase):
    def test_a_step_is_generated_for_every_binding(self):
        document = example()
        steps = default_script(document, document.device)
        events = {step.label.split(" ")[0] for step in steps}
        self.assertEqual(events, {i.event for i in document.device.inputs})

    def test_the_solver_reaches_the_event_it_generated_the_step_for(self):
        """A step that cannot raise its own event verifies nothing."""
        document = example()
        steps = default_script(document, document.device)
        self.assertTrue(any(step.expected for step in steps),
                        "no step produced any telemetry at all")

    def test_a_mismatch_is_reported_rather_than_averaged_away(self):
        document = example()
        steps = default_script(document, document.device)
        corrupt = cobs_encode(b"\x01" + b"\x00" * 8)
        ok, rows = compare_observed(document, document.device, steps, corrupt)
        self.assertFalse(ok)
        self.assertTrue(any(not row["match"] for row in rows))


class TestPipelineWithoutCargo(unittest.TestCase):
    def test_generation_stops_where_the_model_does(self):
        document = example()
        document.device.machine = "not-a-machine"
        report, image, _ = build_pipeline(document, build=False)
        self.assertFalse(report.ok)
        self.assertIsNone(image)
        self.assertEqual(report.stages[0].name, "model")

    def test_the_chain_starts_at_a_digest_of_the_document(self):
        document = example()
        report, _, _ = build_pipeline(document, build=False)
        self.assertEqual(
            report.stages[0].evidence["document_sha256"], document_digest(document)
        )

    def test_editing_the_document_changes_the_first_link(self):
        document = example()
        before = document_digest(document)
        document.device.baud = 921600
        self.assertNotEqual(document_digest(document), before)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestEndToEnd(unittest.TestCase):
    """Builds, flashes and interrogates. The first run compiles esp-hal."""

    @classmethod
    def setUpClass(cls):
        cls.report = verify(example())
        if not cls.report.ok:
            failed = [s for s in cls.report.stages if not s.ok]
            if failed and failed[0].name in ("build-host", "build-firmware"):
                raise unittest.SkipTest(
                    f"the toolchain could not build it: {failed[0].detail[:300]}"
                )

    def stage(self, name):
        return next(s for s in self.report.stages if s.name == name)

    def test_every_stage_passes(self):
        failed = [s.name for s in self.report.stages if not s.ok]
        self.assertEqual(failed, [], [s.detail for s in self.report.stages if not s.ok])

    def test_the_device_computed_the_same_digest_as_the_image(self):
        """The link that proves the transfer, and only the transfer."""
        stage = self.stage("verify-flash")
        self.assertEqual(stage.evidence["device_md5"], stage.evidence["image_md5"])

    def test_every_telemetry_frame_matches_the_model(self):
        """The link that proves the program.

        A codegen bug that emits the wrong variable, orders the rows wrongly or
        writes the wire big-endian compiles perfectly and fails here.
        """
        rows = self.stage("behaviour").evidence["rows"]
        self.assertTrue(rows, "the device said nothing at all")
        self.assertTrue(all(row["match"] for row in rows),
                        [row for row in rows if not row["match"]][:3])

    def test_the_report_says_what_kind_of_device_answered(self):
        """A virtual device must never be reported as a board."""
        self.assertEqual(self.report.device_kind, "virtual")
        self.assertIn("host build", self.stage("boot").detail.lower())

    def test_the_evidence_chains_from_the_document_to_the_flash(self):
        chain = [
            ("model", "document_sha256"),
            ("generate", "sources_sha256"),
            ("build-firmware", "elf_sha256"),
            ("image", "md5"),
        ]
        for name, key in chain:
            with self.subTest(name):
                self.assertIn(key, self.stage(name).evidence)
        self.assertEqual(
            self.stage("image").evidence["md5"],
            self.stage("verify-flash").evidence["device_md5"],
        )


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestFlashIsChecked(unittest.TestCase):
    def test_a_corrupted_flash_fails_the_digest(self):
        """The verification has to be able to fail, or it is decoration."""
        document = example()
        report, image, _ = build_pipeline(document)
        if image is None:
            self.skipTest("the firmware did not build here")
        device = VirtualDevice(chip=document.device.chip)
        reader = SlipReader()
        for packet in flash_program(image.data, 0x10000):   # attaches first
            reader.feed(device.feed(packet))
        device.flash[0x10000 + 1024] ^= 0x01
        from model_based.esp_rom import flash_md5_request

        packets = reader.feed(device.feed(flash_md5_request(0x10000, len(image.data))))
        self.assertNotEqual(parse_response(packets[-1]).body.decode(), image.md5)


if __name__ == "__main__":
    unittest.main()


class TestDeterminism(unittest.TestCase):
    """Same document in, same bytes out -- or the evidence chain is unreadable.

    The chain in a report only means something if a reader can RE-DERIVE it.
    A digest you can read but not reproduce records what happened; it does not
    let anyone check it later, which is most of the point.
    """

    def test_the_build_environment_pins_the_timestamp(self):
        """Without this, two clean builds of one document differ.

        Measured, not assumed: they differed by exactly one byte -- the tens
        digit of the seconds in the build time that `esp-bootloader-esp-idf`
        stamps into the ESP-IDF application descriptor. Everything else the
        compiler emits is already deterministic.
        """
        from model_based.verify import esp_environment

        self.assertEqual(esp_environment()["SOURCE_DATE_EPOCH"], "0")

    def test_a_caller_may_still_ask_for_a_real_timestamp(self):
        from model_based.verify import esp_environment

        original = os.environ.get("SOURCE_DATE_EPOCH")
        os.environ["SOURCE_DATE_EPOCH"] = "1700000000"
        try:
            self.assertEqual(esp_environment()["SOURCE_DATE_EPOCH"], "1700000000")
        finally:
            if original is None:
                del os.environ["SOURCE_DATE_EPOCH"]
            else:
                os.environ["SOURCE_DATE_EPOCH"] = original

    def test_the_generated_sources_are_a_function_of_the_document(self):
        from model_based.esp32 import firmware_sources

        document = example()
        first = firmware_sources(document, document.device)
        second = firmware_sources(example(), example().device)
        self.assertEqual(first, second)

    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_the_image_is_a_function_of_the_document(self):
        """The whole chain, twice, compared on the digest a device reports."""
        first = build_pipeline(example())[1]
        second = build_pipeline(example())[1]
        if first is None or second is None:
            self.skipTest("the firmware did not build here")
        self.assertEqual(first.md5, second.md5)
        self.assertEqual(first.data, second.data)


class TestTermination(unittest.TestCase):
    """Every wait is bounded. None of them can hang a caller."""

    def test_draining_a_flood_returns(self):
        """The producer only speaks when spoken to -- but that is a fact about
        one program, not a termination argument for this loop."""
        from model_based.esp_rom import Application

        app = Application("/nonexistent")
        for _ in range(Application.DRAIN_LIMIT + 1000):
            app.output.put(b"x")
        self.assertEqual(len(app.read_available()), Application.DRAIN_LIMIT)

    def test_a_silent_device_gives_up_rather_than_waits(self):
        from model_based.esp_rom import FlashError, Flasher, Link

        class Deaf(Link):
            def write(self, data): pass
            def read_available(self): return b""
            def reset(self, into_bootloader): pass

        start = time.monotonic()
        with self.assertRaises(FlashError):
            Flasher(Deaf()).command(0x08, timeout=0.2)
        # Loose on purpose. The claim is that it TERMINATES, not that it is
        # quick, and a bound tight enough to be a latency assertion is one that
        # fails on a loaded machine for reasons that have nothing to do with
        # the property being tested.
        self.assertLess(time.monotonic() - start, 30.0)

    def test_the_exchange_bounds_every_step(self):
        """A device that says nothing must not stall the report."""
        from model_based.esp_rom import Link
        from model_based.verify import exchange

        class Deaf(Link):
            def write(self, data): pass
            def read_available(self): return b""
            def reset(self, into_bootloader): pass

        document = example()
        steps = default_script(document, document.device)[:2]
        start = time.monotonic()
        observed = exchange(Deaf(), steps, per_step=0.1)
        self.assertEqual(observed, b"")
        self.assertLess(time.monotonic() - start, 30.0)   # see above


class TestBuildCaching(unittest.TestCase):
    """How long a hosted deployment makes a visitor wait.

    Dependencies are almost all of a build and do not vary with the model, so
    they belong in one target directory rather than one per document. Measured
    before this: 21s for a model the machine had never seen, against 3s once
    the graph is shared -- and in a hosted flow that difference is the whole
    gap between this and an installer that ships prebuilt images.
    """

    def test_every_model_builds_into_one_target_directory(self):
        from model_based.verify import build_root, shared_target

        document = example()
        self.assertNotIn(str(build_root(document, document.device)),
                         str(shared_target()))
        self.assertTrue(shared_target().name.startswith("_"))

    def test_the_target_directory_can_be_pointed_elsewhere(self):
        """A deployment may want it on a real disk rather than a tmpfs."""
        from model_based.verify import shared_target

        with tempfile.TemporaryDirectory() as tmp:
            original = os.environ.get("MBSE_TARGET_DIR")
            os.environ["MBSE_TARGET_DIR"] = tmp
            try:
                self.assertEqual(str(shared_target()), tmp)
            finally:
                if original is None:
                    del os.environ["MBSE_TARGET_DIR"]
                else:
                    os.environ["MBSE_TARGET_DIR"] = original

    def test_artifacts_are_kept_per_model_not_in_the_shared_directory(self):
        """Two documents can carry the same crate name, so their binaries
        collide in a shared target directory. They are copied out."""
        from model_based.verify import artifact, build_root

        document = example()
        root = build_root(document, document.device)
        self.assertEqual(artifact(root, "sim").parent.parent, root)

    def test_pruning_keeps_the_most_recent_and_spares_the_shared_directory(self):
        from model_based.verify import build_roots_dir, prune_build_roots

        parent = build_roots_dir()
        parent.mkdir(parents=True, exist_ok=True)
        shared = parent / "_shared-target"
        shared.mkdir(exist_ok=True)
        made = []
        for index in range(4):
            path = parent / f"prunetest{index}"
            path.mkdir(exist_ok=True)
            os.utime(path, (1000 + index, 1000 + index))
            made.append(path)
        try:
            existing = [p for p in parent.iterdir()
                        if p.is_dir() and not p.name.startswith("_")]
            prune_build_roots(keep=max(0, len(existing) - 2))
            self.assertTrue(shared.exists(), "the expensive directory was pruned")
            self.assertFalse(made[0].exists(), "the least recently used survived")
            self.assertTrue(made[-1].exists(), "the most recently used was dropped")
        finally:
            for path in made:
                shutil.rmtree(path, ignore_errors=True)


class TestTheReportDoesNotContradictItself(unittest.TestCase):
    """Found by running on the board rather than by reading the code.

    The boot stage said "the flashed RISC-V image" for every part, two lines
    under a build stage that said `xtensa-esp32s3-none-elf`. The S3 and S2 are
    Xtensa; only the C and H parts are RISC-V. An evidence chain that
    contradicts itself in the same report is the one thing this cannot afford,
    whatever else is true of it.
    """

    #: Target prefix -> what the report is allowed to call it. Explicit and
    #: exhaustive, for the same reason `test_device.TOOLCHAINS` is: the cheap
    #: way to admit a new family would be a fallback, and a fallback is how the
    #: report came to say "RISC-V" about an Xtensa build in the first place.
    #:
    #: `thumbv7em-none-eabihf` gets "Arm Cortex-M with FPU" and NOT
    #: "Arm Cortex-M4F", because the triple does not distinguish a Cortex-M4F
    #: from a Cortex-M7F -- both build for it. Naming a core would be inventing
    #: exactly the kind of detail this function exists to stop the report
    #: inventing. What the triple does say is the profile and whether floating
    #: point is in the ABI, and the second half is load-bearing: an image built
    #: for `eabihf` faults on a part with no FPU.
    ARCHITECTURES = {
        "xtensa": "Xtensa",
        "riscv32": "RISC-V",
        "thumbv6m": "Arm Cortex-M",
        "thumbv7em-none-eabi": "Arm Cortex-M",
        "thumbv7em-none-eabihf": "Arm Cortex-M with FPU",
    }

    def test_the_architecture_comes_from_the_target_triple(self):
        from model_based.device import CHIPS, architecture

        for name, chip in CHIPS.items():
            with self.subTest(name):
                # Longest prefix wins, so `-eabihf` is not answered by `-eabi`.
                prefix = max(
                    (p for p in self.ARCHITECTURES if chip.target.startswith(p)),
                    key=len, default=None)
                self.assertIsNotNone(
                    prefix,
                    f"{name} targets {chip.target}; add it to ARCHITECTURES "
                    "deliberately rather than letting a fallback name it")
                self.assertEqual(self.ARCHITECTURES[prefix], architecture(chip))

    def test_every_architecture_the_table_names_is_derived_the_same_way(self):
        """The table is checked against the function, not only the catalogue.

        `CHIPS` holds no Arm part yet and will not until a board answers, so
        the rows for one would otherwise be untested prose sitting in a test
        file -- which is where wrong prose survives longest.
        """
        from model_based.device import Chip, architecture

        for target, expected in self.ARCHITECTURES.items():
            triple = target if target.count("-") >= 2 else f"{target}-none-elf"
            with self.subTest(target):
                self.assertEqual(
                    expected,
                    architecture(Chip("hypothetical", "esp", triple)))

    def test_no_stage_names_an_architecture_the_chip_is_not(self):
        import json
        from pathlib import Path

        from model_based.device import architecture
        from model_based.project import document_from_dict
        from model_based.verify import verify

        example = (Path(__file__).resolve().parents[1]
                   / "src/model_based/example-system.json")
        document = document_from_dict(json.loads(example.read_text()))
        report = verify(document, build=False)
        wrong = "RISC-V" if architecture(document.device.chip_spec) == "Xtensa" \
            else "Xtensa"
        for stage in report.stages:
            with self.subTest(stage.name):
                blob = f"{stage.detail} {stage.evidence}"
                self.assertNotIn(wrong, blob,
                                 f"{stage.name} names the wrong architecture")
