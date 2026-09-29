"""The host firmware: model-independent by construction, and checkably so.

Two claims are worth testing here and they are not the same claim.

The first is STRUCTURAL and needs no toolchain: the generated crate does not
depend on a document, its framing is the framing every other crate here gets,
its build root is keyed on its own sources, its manifest pins what it depends
on, the header offsets in its Rust are the ones `payload.py` writes, and no
vendor is named outside the two files that are allowed to name one. Every one
of those runs on a bare interpreter.

The second needs cargo, and is the one that matters: the crate's own unit tests
pass, they replay `tests/vectors/loader_vectors.json`, and the firmware builds
for both parts and fits. Those skip cleanly, with reasons CI greps for.

THE RECONSTRUCTED SCRIPT IS THE THING MOST LIKELY TO GO STALE, and it has its
own test. `payload_loader.wire_vectors` records request/reply pairs against a
sequence of parts in particular states; the JSON keeps the pairs and loses the
states, so `wasm_host.vector_script` reconstructs them in order to generate a
Rust fixture. `test_the_reconstructed_script_is_the_one_the_vectors_came_from`
replays that reconstruction against the same `VirtualHost` the vectors were
recorded from and asserts the result is the file on disk, name for name and
byte for byte. If somebody adds a case to `wire_vectors`, that test fails in
Python -- immediately, and without a Rust toolchain -- rather than the Rust
side quietly checking a protocol that no longer exists.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import unittest
from pathlib import Path

from model_based import payload, payload_loader, wasm_host
from model_based.codegen_app import generate_framing_rs
from model_based.device import CHIPS
from model_based.project import document_from_dict

CARGO = os.environ.get("CARGO") or shutil.which("cargo")
ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "tests" / "vectors" / "loader_vectors.json"

#: Two documents that share nothing but a schema. Generating from either must
#: produce the same host firmware, because neither of them is in it.
DOCUMENTS = (
    ROOT / "src" / "model_based" / "example-system.json",
    ROOT / "examples" / "sensor-node.json",
)

#: Names that belong to a silicon vendor or to one part's ecosystem. The claim
#: this list makes checkable is that `board.rs` and `main.rs` are the whole of
#: what a third family would have to write.
#:
#: Matched as word-ish tokens rather than as substrings, so `respond` is not an
#: ESP and `restarted` is not an ST.
VENDOR_PATTERNS = (
    r"esp[-_]?(?:hal|alloc|storage|bootloader|flash|idf|sync|rom)",
    r"espressif",
    r"espflash",
    r"esp32\w*",
    r"stm32\w*",
    r"embassy",
    r"cortex[-_]m",
    r"xtensa",
    r"riscv",
    r"thumbv\d",
    r"probe-rs",
    r"usart\d?",
    r"uart\d",
    r"usb[-_]serial[-_]jtag",
)

#: The files allowed to name one. Everything else in `src/` is the same text on
#: every part, which is the whole of the portability claim.
#:
#: `src/vectors.rs` is on the list and does not belong to a part. It carries the
#: wire vectors, and HELLO puts the chip's NAME on the wire -- so the chip names
#: in it are protocol data transcribed from `loader_vectors.json`, not a
#: dependency on a HAL. It is also `#[cfg(test)]` and never reaches a board.
CHIP_SPECIFIC = frozenset({"src/board.rs", "src/main.rs"})
VENDOR_EXEMPT = CHIP_SPECIFIC | {"src/vectors.rs"}


def document(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def rust_constant(text: str, name: str) -> int:
    """One `pub const NAME: T = VALUE;` out of generated Rust.

    Parsed rather than eyeballed, which is the point: the test that the header
    offsets agree with `payload.py` is worthless if a human has to read both.
    """
    match = re.search(
        rf"^pub const {re.escape(name)}: \w+ = (0x[0-9A-Fa-f_]+|[0-9_]+);",
        text, re.MULTILINE)
    if match is None:
        raise AssertionError(f"the generated Rust declares no {name}")
    return int(match.group(1).replace("_", ""), 0)


class TestTheFirmwareHasNoModelInIt(unittest.TestCase):
    """The claim the whole component exists to make."""

    def test_two_documents_produce_the_same_firmware(self):
        """Generate for a part twice, from two unrelated models. Same bytes.

        Not a tautology dressed as a test: `host_sources` takes a chip and
        nothing else, and this is what stops somebody quietly threading a
        document through it later to solve a small problem.
        """
        for path in DOCUMENTS:
            document(path)          # both parse, so the comparison means something
        for chip in wasm_host.HOST_CHIPS:
            with self.subTest(chip=chip):
                first = wasm_host.host_sources(chip)
                second = wasm_host.host_sources(chip)
                self.assertEqual(first, second)
                for name, text in first.items():
                    for path in DOCUMENTS:
                        self.assertNotIn(
                            document(path).name, text,
                            f"{name} names a document")

    def test_the_two_parts_differ_only_where_they_must(self):
        esp = wasm_host.host_sources("esp32c3")
        stm = wasm_host.host_sources("stm32f407vg")
        self.assertEqual(sorted(esp), sorted(stm))
        differing = {name for name in esp if esp[name] != stm[name]}
        self.assertEqual(
            differing,
            {"Cargo.toml", ".cargo/config.toml", "README.md",
             "src/board.rs", "src/main.rs"},
            "a file that should be the same on both parts is not")

    def test_no_vendor_is_named_outside_the_chip_specific_modules(self):
        """`board.rs` and `main.rs` are the whole of a third family's cost."""
        pattern = re.compile("|".join(VENDOR_PATTERNS), re.IGNORECASE)
        for chip in wasm_host.HOST_CHIPS:
            sources = wasm_host.host_sources(chip)
            for name, text in sources.items():
                if name in VENDOR_EXEMPT or not name.endswith(".rs"):
                    continue
                with self.subTest(chip=chip, file=name):
                    found = sorted(set(pattern.findall(text)))
                    self.assertEqual(
                        [], found,
                        f"{name} names {found}, and only "
                        f"{sorted(VENDOR_EXEMPT)} may")

    def test_the_chip_specific_modules_do_name_one(self):
        """The negative above would pass just as well on an empty file."""
        pattern = re.compile("|".join(VENDOR_PATTERNS), re.IGNORECASE)
        for chip in wasm_host.HOST_CHIPS:
            for name in sorted(CHIP_SPECIFIC):
                with self.subTest(chip=chip, file=name):
                    self.assertTrue(
                        pattern.search(wasm_host.host_sources(chip)[name]),
                        f"{name} names no vendor, so the test above proves "
                        f"nothing about the others")


class TestTheGeneratedCrate(unittest.TestCase):
    def test_the_framing_is_the_projects_own(self):
        """Byte-identical to `generate_framing_rs`. Not a copy: the function.

        A second COBS implementation on the part would be a second answer to
        the question the whole wire format rests on, and the first symptom
        would be a frame that decodes differently at the two ends.
        """
        expected = generate_framing_rs(wasm_host.MAX_FRAME)
        for chip in wasm_host.HOST_CHIPS:
            with self.subTest(chip=chip):
                self.assertEqual(
                    expected, wasm_host.host_sources(chip)["src/framing.rs"])

    def test_the_frame_buffer_holds_the_largest_request_the_protocol_allows(self):
        """Including the one DATA vector that is deliberately a byte too big.

        If it did not, the oversized chunk would be dropped by the decoder
        instead of refused by the loader, `E_TOO_BIG` would never be reached,
        and the vector would fail for a reason nowhere near the protocol.
        """
        largest = 2 + 4 + payload_loader.CHUNK + 1
        self.assertGreaterEqual(wasm_host.MAX_FRAME, largest)

    def test_the_header_offsets_are_the_ones_payload_py_writes(self):
        """Probed against a real container, not compared with a second table.

        Every field is given a distinct value, the payload is built by
        `payload.build_payload`, and each constant in the generated Rust is
        used as an offset into those bytes. A constant that had drifted would
        read the wrong field, and this says which.
        """
        digest = bytes(range(32)).hex()
        blob = payload.build_payload(
            payload_loader.VECTOR_MODULE,
            document_sha256=digest,
            timer_periods_us=(0xDEADBEEF, 0x01020304),
            channel_count=0x5A,
            memory_pages=0x1234,
            clock_mode="wall",
        )
        rust = wasm_host.host_sources("esp32c3")["src/payload.rs"]
        at = {name: rust_constant(rust, name) for name in wasm_host.HEADER_OFFSETS}

        self.assertEqual(rust_constant(rust, "HEADER_LEN"), payload.HEADER_LEN)
        self.assertEqual(rust_constant(rust, "VERSION"), payload.VERSION)
        self.assertEqual(blob[at["OFF_MAGIC"]:at["OFF_MAGIC"] + 4], payload.MAGIC)
        self.assertEqual(
            struct.unpack_from("<H", blob, at["OFF_VERSION"])[0], payload.VERSION)
        self.assertEqual(
            struct.unpack_from("<H", blob, at["OFF_HEADER_LEN"])[0],
            payload.HEADER_LEN)
        self.assertEqual(
            struct.unpack_from("<I", blob, at["OFF_PAYLOAD_LEN"])[0],
            len(payload_loader.VECTOR_MODULE))
        self.assertEqual(
            struct.unpack_from("<I", blob, at["OFF_PAYLOAD_CRC32"])[0],
            payload.crc32(payload_loader.VECTOR_MODULE))
        self.assertEqual(
            blob[at["OFF_DOCUMENT_SHA256"]:at["OFF_DOCUMENT_SHA256"] + 32].hex(),
            digest)
        self.assertEqual(
            struct.unpack_from("<H", blob, at["OFF_TIMER_COUNT"])[0], 2)
        self.assertEqual(
            blob[at["OFF_CLOCK_MODE"]], payload.CLOCK_MODES["wall"])
        self.assertEqual(blob[at["OFF_CHANNEL_COUNT"]], 0x5A)
        self.assertEqual(
            struct.unpack_from("<H", blob, at["OFF_MEMORY_PAGES"])[0], 0x1234)
        self.assertEqual(at["OFF_PADDING"], payload.PAD_OFFSET)
        self.assertEqual(at["OFF_HEADER_CRC32"], payload.HEADER_CRC_OFFSET)
        self.assertEqual(
            struct.unpack_from("<I", blob, at["OFF_HEADER_CRC32"])[0],
            payload.header_crc32(blob[:payload.HEADER_LEN]))
        # And the timer table starts where the Rust says the header ends.
        self.assertEqual(
            struct.unpack_from("<I", blob, payload.HEADER_LEN)[0], 0xDEADBEEF)

    def test_the_status_codes_are_the_loaders_own(self):
        """Every `E_*`, every `W_*` and every command, with the same numbers."""
        rust = wasm_host.host_sources("esp32c3")["src/loader.rs"]
        for name, value in vars(payload_loader).items():
            if not isinstance(value, int):
                continue
            if re.fullmatch(r"(E|W|P|CMD)_[A-Z_]+", name):
                with self.subTest(constant=name):
                    self.assertEqual(value, rust_constant(rust, name))
        self.assertEqual(payload_loader.CHANNEL, rust_constant(rust, "CHANNEL"))
        self.assertEqual(payload_loader.CHUNK, rust_constant(rust, "CHUNK"))
        self.assertEqual(
            payload_loader.REPLY_BIT, rust_constant(rust, "REPLY_BIT"))
        self.assertEqual(
            payload_loader.PROTOCOL_VERSION,
            rust_constant(rust, "PROTOCOL_VERSION"))

    def test_the_manifest_pins_every_dependency(self):
        """Tilde, so a build that works today works next Tuesday.

        The whole manifest rather than a list of HAL crates: a dependency this
        test did not know about is exactly the one that would float.
        """
        for chip in wasm_host.HOST_CHIPS:
            manifest = wasm_host.host_sources(chip)["Cargo.toml"]
            for line in manifest.splitlines():
                line = line.strip()
                if line.startswith("#") or " = " not in line:
                    continue
                name, _, rest = line.partition(" = ")
                if name in ("name", "version", "path", "edition",
                            "rust-version", "opt-level", "lto",
                            "codegen-units", "panic", "debug", "test", "bench"):
                    continue
                match = re.search(r'version = "([^"]+)"|^"([^"]+)"', rest)
                self.assertIsNotNone(match, f"{chip}: cannot read {line!r}")
                pin = match.group(1) or match.group(2)
                with self.subTest(chip=chip, dependency=name):
                    self.assertTrue(
                        pin.startswith("~"),
                        f"{name} is pinned {pin!r}, which floats")

    def test_the_slot_in_the_firmware_is_the_slot_in_the_chip_table(self):
        for chip in wasm_host.HOST_CHIPS:
            slot = CHIPS[chip].payload_slot
            self.assertIsNotNone(slot)
            main = wasm_host.host_sources(chip)["src/main.rs"]
            with self.subTest(chip=chip):
                self.assertIn(str(slot.max_payload), main)
                self.assertIn(f"{slot.offset:X}",
                              main + wasm_host.host_sources(chip)["src/board.rs"])


class TestTheBuildRoot(unittest.TestCase):
    def test_it_is_keyed_on_the_sources_and_on_nothing_else(self):
        for chip in wasm_host.HOST_CHIPS:
            with self.subTest(chip=chip):
                digest = wasm_host.sources_digest(wasm_host.host_sources(chip))
                root = wasm_host.host_root(chip)
                self.assertIn(digest[:16], root.name)
                self.assertEqual(root, wasm_host.host_root(chip))

    def test_the_two_parts_do_not_share_one(self):
        roots = {wasm_host.host_root(chip) for chip in wasm_host.HOST_CHIPS}
        self.assertEqual(len(roots), len(wasm_host.HOST_CHIPS))

    def test_no_two_source_trees_share_a_cargo_target_directory(self):
        """They are the same package name, so one would serve the other's work.

        Found twice, the hard way. Cargo decides freshness from mtimes and
        `write_host` rewrites only what changed, so a second crate finds
        artefacts newer than its own sources and is declared up to date. The
        Cortex-M crate's unit tests were the ESP crate's, passing, in a
        directory that had never been compiled for it; and the UART build of
        the C3 came back byte-for-byte identical to the USB-serial-JTAG one,
        digest and all.
        """
        variants = [("esp32c3", None), ("esp32c3", "usb-serial-jtag"),
                    ("stm32f407vg", None)]
        targets = {wasm_host.host_target(chip, interface=interface)
                   for chip, interface in variants}
        self.assertEqual(len(targets), len(variants))
        roots = {wasm_host.host_root(chip, interface=interface)
                 for chip, interface in variants}
        self.assertEqual(len(roots), len(variants))
        # And the target directory is inside its own source tree, which is
        # what makes "one per source tree" true rather than merely intended.
        for chip, interface in variants:
            self.assertEqual(
                wasm_host.host_target(chip, interface=interface).parent,
                wasm_host.host_root(chip, interface=interface))

    def test_an_unknown_part_is_refused_by_name(self):
        with self.assertRaises(wasm_host.HostError) as caught:
            wasm_host.host_sources("nrf52840")
        self.assertIn("nrf52840", str(caught.exception))


class TestTheWireVectors(unittest.TestCase):
    def test_the_reconstructed_script_is_the_one_the_vectors_came_from(self):
        """The check that keeps the Rust fixture from going stale.

        `vector_script` reconstructs the sequence of parts and requests that
        `payload_loader.wire_vectors` runs, because the JSON on disk records
        the pairs and not the states. Replaying the reconstruction against the
        same `VirtualHost` must reproduce that file exactly.
        """
        recorded = wasm_host.replay_script(wasm_host.vector_script())
        expected = json.loads(VECTORS.read_text(encoding="utf-8"))
        self.assertEqual([v["name"] for v in recorded],
                         [v["name"] for v in expected])
        for mine, theirs in zip(recorded, expected):
            with self.subTest(vector=theirs["name"]):
                self.assertEqual(mine["request_hex"], theirs["request_hex"])
                self.assertEqual(mine["reply_hex"], theirs["reply_hex"])

    def test_every_vector_reaches_the_rust_fixture(self):
        """All twenty-nine, and the count the Rust side asserts against."""
        expected = json.loads(VECTORS.read_text(encoding="utf-8"))
        fixture = wasm_host.host_sources("esp32c3")["src/vectors.rs"]
        self.assertEqual(
            rust_constant(fixture, "RECORDED"), len(expected))
        for vector in expected:
            with self.subTest(vector=vector["name"]):
                self.assertIn(f'name: "{vector["name"]}"', fixture)

    def test_the_unrecorded_steps_are_the_ones_that_set_a_part_up(self):
        """Without them every END vector would be testing an idle part.

        `end-payload-crc` and its four siblings are only meaningful after a
        BEGIN and a full transfer, and `wire_vectors` records none of those.
        A reconstruction that had dropped them would still produce a passing
        Rust fixture -- every one of those five would answer `E_STATE`, and
        `E_STATE` is what the file says for an END with no BEGIN.
        """
        steps = wasm_host.vector_script()
        unnamed = [step for step in steps if step.name is None]
        self.assertTrue(unnamed, "the script has no setup steps at all")
        # Every unrecorded step is a BEGIN, a DATA or the CLOCK that puts the
        # first part back into stream mode. Never an END: an END is the thing
        # being measured.
        allowed = {payload_loader.CMD_BEGIN, payload_loader.CMD_DATA,
                   payload_loader.CMD_CLOCK}
        for step in unnamed:
            command = payload_loader.cobs_decode(step.request[:-1])[1]
            self.assertIn(command, allowed)
        # The five ENDs that need a transfer in front of them each have one.
        needs_setup = ("end-payload-crc", "end-header-crc", "end-timers",
                       "end-wasm", "end-trap")
        for name in needs_setup:
            index = next(i for i, step in enumerate(steps) if step.name == name)
            self.assertIsNone(steps[index - 1].name, name)
            self.assertIsNotNone(
                steps[index - 1].request, f"{name} has no transfer before it")


class TestTheSectionReader(unittest.TestCase):
    def test_it_refuses_what_is_not_an_elf(self):
        with self.assertRaises(wasm_host.HostError):
            wasm_host.elf_sections(b"not an elf at all")


@unittest.skipIf(CARGO is None, "cargo is not on PATH")
class TestTheCrateBuildsAndAgrees(unittest.TestCase):
    """The half that needs a toolchain. Everything above runs without one."""

    def test_the_crates_own_tests_pass_and_replay_every_vector(self):
        expected = len(json.loads(VECTORS.read_text(encoding="utf-8")))
        for chip in wasm_host.HOST_CHIPS:
            with self.subTest(chip=chip):
                done = wasm_host.check_host(chip)
                self.assertEqual(
                    0, done.returncode,
                    f"cargo test --lib failed for {chip}:\n"
                    f"{done.stdout}\n{done.stderr}")
                self.assertIn("every_wire_vector_replays ... ok", done.stdout)
                self.assertRegex(done.stdout, r"test result: ok\. \d+ passed")
                # The Rust test asserts the count itself; this asserts that
                # the count the fixture carries is the file's.
                fixture = wasm_host.host_sources(chip)["src/vectors.rs"]
                self.assertEqual(
                    expected, rust_constant(fixture, "RECORDED"))


class TestTheFirmwareFits(unittest.TestCase):
    """One case per part, so a missing target skips only that part."""

    def _build(self, chip: str, **kwargs) -> wasm_host.HostBuild:
        if CARGO is None:
            self.skipTest("cargo is not on PATH")
        from model_based.verify import installed_targets

        target = CHIPS[chip].target
        installed = installed_targets()
        if installed and target not in installed:
            self.skipTest(f"{target} not installed")
        try:
            return wasm_host.build_host(chip, **kwargs)
        except wasm_host.HostError as error:
            self.fail(str(error))

    def _check(self, chip: str, **kwargs) -> None:
        build = self._build(chip, **kwargs)
        self.assertTrue(build.elf.exists(), "the host firmware was not built")
        self.assertGreater(build.text, 0)
        fitted, why = wasm_host.fits(build)
        self.assertTrue(fitted, f"{chip}: {why}")
        # And the numbers, spelled out, so a size regression is visible in the
        # failure rather than only in a report nobody ran.
        chip_spec = CHIPS[chip]
        room = build.slot.offset - (
            chip_spec.esp.flash_offset if chip_spec.esp else 0)
        self.assertLess(build.flash, room)
        self.assertLess(build.ram, chip_spec.ram_bytes)
        self.assertGreater(chip_spec.ram_bytes - build.ram, 8 * 1024,
                           "less than 8 KiB left for the stack")

    def test_the_cortex_m_firmware_fits_below_its_slot(self):
        self._check("stm32f407vg")

    def test_the_risc_v_firmware_fits_below_its_slot(self):
        self._check("esp32c3")

    def test_the_second_interface_on_the_risc_v_part_also_builds(self):
        """The USB-serial-JTAG binding, which no other test would reach.

        It is a different peripheral with a different read call -- one byte at
        a time rather than a buffered drain -- so "the crate builds" says
        nothing about it. Left untested it would rot, and the symptom would be
        a build failure for somebody who chose the socket that does not need a
        USB-serial bridge.
        """
        self._check("esp32c3", interface="usb-serial-jtag")


if __name__ == "__main__":       # pragma: no cover - the suite runs this
    unittest.main()
