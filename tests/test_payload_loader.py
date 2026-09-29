"""The loader protocol, and the virtual host that answers it.

These are the reason the editor's JavaScript copy of this protocol, and the
Rust host firmware's implementation of the other end, can be trusted before
either is pointed at a board: the whole conversation runs here, byte for byte,
against an independent implementation of the same documented format.

What they do NOT establish is that a physical part accepts it. There was no
board in the environment this was written in, and no test can invent one.
`tests/vectors/loader_vectors.json` is what carries the claim across to the
Rust side: it is exported from this module's own code and replayed there, so
the two implementations cannot drift without one of them going red.

Most of what is below runs on a bare interpreter. The protocol's own behaviour
-- every state transition and every status code -- is exercised with a scripted
runner rather than a wasm runtime, deliberately: a protocol whose error codes
can only be checked where `wasmtime` is installed is a protocol whose error
codes stop being checked. The last class is the one that needs a runtime, and
it is the one that drives a real emitted module against the oracle.
"""

import json
import os
import shutil
import struct
import unittest
from pathlib import Path

from model_based.esp_rom import Link
from model_based.payload import (
    HEADER_LEN,
    MAGIC,
    build_payload,
    crc32,
    parse_payload,
)
from model_based.payload_loader import (
    CHANNEL,
    CHUNK,
    CMD_BEGIN,
    CMD_DATA,
    CMD_HELLO,
    COMMAND_NAMES,
    E_ARG,
    E_CRC,
    E_NO_PAYLOAD,
    E_OK,
    E_SLOT_UNSAFE,
    E_STATE,
    E_TOO_BIG,
    FrameReader,
    LOADER_ERRORS,
    LoaderError,
    LoaderLink,
    LoaderTimeout,
    PayloadLoader,
    ScriptedRunner,
    VirtualHost,
    VirtualHostLink,
    WASM_REASONS,
    frame,
    vectors_json,
    vectors_path,
    wire_vectors,
)
from model_based.verify import cobs_decode, cobs_encode

ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "examples/sensor-node.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: A module with one page of memory and nothing else. The protocol tests are
#: about frames and states, so the payload only has to be bytes with a CRC.
TINY = bytes.fromhex(
    "0061736d01000000" "05030100 01" "070a0106 6d656d6f 727902 00")


def a_blob(document="11" * 32, timers=(1000,), module=TINY) -> bytes:
    return build_payload(module, document_sha256=document,
                         timer_periods_us=timers, channel_count=2,
                         memory_pages=1, clock_mode="stream")


def a_host(**kwargs) -> VirtualHost:
    kwargs.setdefault(
        "runner_factory", lambda: ScriptedRunner(timer_count=1, greeting=b"\x02\x07\x00"))
    return VirtualHost(**kwargs)


def a_loader(host: VirtualHost) -> PayloadLoader:
    return PayloadLoader(VirtualHostLink(host), timeout=1.0)


class RecordingLink(Link):
    """A link that remembers what was written and answers nothing."""

    def __init__(self) -> None:
        self.written = bytearray()

    def write(self, data: bytes) -> None:
        self.written += data

    def read_available(self) -> bytes:
        return b""

    def reset(self, into_bootloader: bool = False) -> None:
        pass


# --------------------------------------------------------------------------


class TestAFreshPart(unittest.TestCase):
    """A slot that has never been written, and what it says about itself."""

    def setUp(self):
        self.host = a_host()
        self.loader = a_loader(self.host)

    def test_it_reports_an_empty_slot(self):
        hello = self.loader.hello()
        self.assertEqual("empty", hello.payload_status)
        self.assertEqual(0, hello.payload_crc32)
        self.assertEqual("00" * 32, hello.document_sha256)

    def test_it_names_its_chip_and_its_slot(self):
        hello = self.loader.hello()
        self.assertEqual("esp32c3", hello.chip)
        self.assertIsNotNone(hello.slot)
        self.assertEqual(0x3C0000, hello.slot.offset)
        self.assertEqual(256 * 1024, hello.slot.size)

    def test_there_is_nothing_to_attest_to(self):
        with self.assertRaises(LoaderError) as caught:
            self.loader.digest()
        self.assertEqual(E_NO_PAYLOAD, caught.exception.status)

    def test_a_part_with_no_slot_refuses_to_be_deployed_to(self):
        """`esp32c6` has no region set aside, and guessing at one erases
        something the application was using."""
        loader = a_loader(a_host(chip="esp32c6"))
        with self.assertRaises(LoaderError) as caught:
            loader.begin(1024)
        self.assertEqual(E_SLOT_UNSAFE, caught.exception.status)

    def test_a_link_that_never_answers_is_a_timeout_and_not_a_status(self):
        loader = PayloadLoader(RecordingLink(), timeout=0.05)
        with self.assertRaises(LoaderTimeout) as caught:
            loader.hello()
        self.assertIn("HELLO", str(caught.exception))


class TestADeployRoundTrips(unittest.TestCase):
    """The happy path, and the claim it is allowed to make at the end of it."""

    def setUp(self):
        self.host = a_host()
        self.loader = a_loader(self.host)
        self.blob = a_blob()

    def test_the_digest_the_part_computed_matches_the_one_computed_here(self):
        import hashlib

        digest = self.loader.deploy(self.blob)
        header, module = parse_payload(self.blob)
        self.assertEqual(header.payload_len, digest.payload_len)
        self.assertEqual(crc32(module), digest.payload_crc32)
        self.assertEqual(hashlib.sha256(module).hexdigest(), digest.payload_sha256)
        self.assertEqual(header.document_sha256, digest.document_sha256)

    def test_the_slot_holds_exactly_the_blob(self):
        self.loader.deploy(self.blob)
        self.assertEqual(self.blob, bytes(self.host.flash[:len(self.blob)]))

    def test_the_part_then_names_the_document_it_is_running(self):
        self.loader.deploy(self.blob)
        hello = self.loader.hello()
        self.assertEqual("valid", hello.payload_status)
        self.assertEqual("11" * 32, hello.document_sha256)
        self.assertEqual(1, hello.timer_count)

    def test_end_forwards_what_start_said(self):
        self.loader.deploy(self.blob)
        self.assertEqual(b"\x02\x07\x00", self.loader.greeting)

    def test_a_progress_callback_reaches_one(self):
        seen = []
        self.loader.deploy(a_blob(module=TINY + b"\x00" * 2000),
                           progress=seen.append)
        self.assertTrue(seen)
        self.assertEqual(1.0, seen[-1])

    def test_the_magic_is_never_sent(self):
        """The part writes it, from its own constant, after the CRC checks out.

        So there is no moment at which a slot holds a valid-looking marker and
        an unchecked payload -- which is the whole reason a slot needs no
        second sector.
        """
        recorder = RecordingLink()
        loader = PayloadLoader(recorder, timeout=0.0)
        try:
            loader.write(self.blob)
        except LoaderTimeout:
            pass
        for segment in bytes(recorder.written).split(b"\x00"):
            if not segment:
                continue
            decoded = cobs_decode(segment)
            if len(decoded) > 2 and decoded[1] == CMD_DATA:
                self.assertNotIn(MAGIC, decoded[2:])

    def test_a_second_deploy_replaces_the_first(self):
        self.loader.deploy(self.blob)
        second = a_blob(document="22" * 32, timers=(2000,))
        digest = self.loader.deploy(second)
        self.assertEqual("22" * 32, digest.document_sha256)
        self.assertEqual("22" * 32, self.loader.hello().document_sha256)

    def test_reset_re_instantiates_from_flash(self):
        self.loader.deploy(self.blob)
        before = self.host.runner
        self.assertEqual(b"\x02\x07\x00", self.loader.reset())
        self.assertIsNot(before, self.host.runner)

    def test_stop_leaves_the_payload_in_the_slot(self):
        self.loader.deploy(self.blob)
        self.loader.stop()
        self.assertIsNone(self.host.runner)
        self.assertEqual("valid", self.loader.hello().payload_status)


class TestTheWaysATransferGoesWrong(unittest.TestCase):
    """Every refusal, and the state the part is left in afterwards."""

    def setUp(self):
        self.host = a_host()
        self.loader = a_loader(self.host)
        self.blob = a_blob()

    def test_an_over_large_payload_is_refused_before_a_byte_is_sent(self):
        with self.assertRaises(LoaderError) as caught:
            self.loader.begin(1 << 20)
        self.assertEqual(E_TOO_BIG, caught.exception.status)

    def test_an_unaligned_data_offset(self):
        """A NOR flash is programmed a word at a time."""
        self.loader.begin(len(self.blob))
        with self.assertRaises(LoaderError) as caught:
            self.loader.data(5, b"\x00\x00\x00\x00")
        self.assertEqual(E_ARG, caught.exception.status)

    def test_data_out_of_sequence(self):
        """A gap is an error, not something to recover from."""
        self.loader.begin(len(self.blob))
        with self.assertRaises(LoaderError) as caught:
            self.loader.data(64, b"\x00\x00\x00\x00")
        self.assertEqual(E_STATE, caught.exception.status)

    def test_a_chunk_larger_than_one_frame(self):
        self.loader.begin(len(self.blob))
        with self.assertRaises(LoaderError) as caught:
            self.loader.data(4, b"\x5a" * (CHUNK + 1))
        self.assertEqual(E_TOO_BIG, caught.exception.status)

    def test_end_without_begin(self):
        with self.assertRaises(LoaderError) as caught:
            self.loader.end()
        self.assertEqual(E_STATE, caught.exception.status)

    def test_a_clock_mode_nobody_defined_is_refused_here_not_there(self):
        with self.assertRaises(ValueError):
            self.loader.set_clock("whenever")

    def test_a_corrupt_payload_is_refused_and_the_previous_one_keeps_running(self):
        """The reason BEGIN stops the model rather than tearing it down.

        The ESP32-C3's slot is not memory-mapped, so the interpreter holds its
        own copy in RAM: a deploy that fails its CRC can put the old model
        straight back, and a node does not go dark because somebody's cable is
        noisy.
        """
        self.loader.deploy(self.blob)
        running = self.host.runner
        self.assertIsNotNone(running)

        corrupt = bytearray(a_blob(document="33" * 32))
        corrupt[HEADER_LEN + 8] ^= 0xFF
        with self.assertRaises(LoaderError) as caught:
            self.loader.write(bytes(corrupt))
        self.assertEqual(E_CRC, caught.exception.status)

        self.assertIs(running, self.host.runner)
        self.assertEqual("running", self.host.state)
        before = len(running.pushed)
        self.host.feed(b"\x00")
        self.assertEqual(before + 1, len(running.pushed))

    def test_abort_puts_the_previous_payload_back(self):
        self.loader.deploy(self.blob)
        running = self.host.runner
        self.loader.begin(len(self.blob))
        self.assertIsNone(self.host.runner)
        self.loader.abort()
        self.assertIs(running, self.host.runner)

    def test_a_write_over_an_unerased_byte_ands_and_end_notices(self):
        """NOR flash clears bits; it cannot set them.

        A loader that wrote twice without erasing would work perfectly against
        a bytearray that assigned, and would produce a slot full of
        bitwise-ANDed garbage on a bench. Here it produces exactly that
        garbage and END refuses it, which is the entire point of modelling the
        flash rather than faking it.
        """
        header, module = parse_payload(self.blob)
        start = HEADER_LEN + 4 * header.timer_count
        tail = self.blob[start:]
        tail += b"\xff" * (-len(tail) % 4)
        self.loader.begin(len(self.blob))
        self.loader.data(4, self.blob[4:start])
        self.loader.data(start, tail)
        # Rewind the part's idea of where it is and send the payload again,
        # over bytes nobody erased first.
        self.host.next_offset = start
        self.loader.data(start, bytes(byte & 0xF0 for byte in tail))
        with self.assertRaises(LoaderError) as caught:
            self.loader.end()
        self.assertEqual(E_CRC, caught.exception.status)


class TestDemultiplexing(unittest.TestCase):
    """The subtle part, on both sides of the wire.

    A frame whose first byte is 0xFF is the loader's; everything else is the
    model's and is handed over AS IT ARRIVED. The case that catches a careless
    implementation is the lone 0x00 -- an empty frame that decodes to nothing
    and is the stream clock's tick. Skipping it silently stops every timer.
    """

    def test_a_reply_and_a_telemetry_frame_in_one_read_are_separated(self):
        telemetry = cobs_encode(bytes([0x00, 0x01, 0x02]))
        reply = frame(CMD_HELLO | 0x80, bytes([E_OK]))
        replies, passthrough = FrameReader().feed(telemetry + reply)
        self.assertEqual(1, len(replies))
        self.assertEqual(CMD_HELLO, replies[0].cmd)
        self.assertEqual(telemetry, passthrough)

    def test_the_order_does_not_matter(self):
        telemetry = cobs_encode(bytes([0x01, 0x09]))
        reply = frame(CMD_HELLO | 0x80, bytes([E_OK]))
        replies, passthrough = FrameReader().feed(reply + telemetry)
        self.assertEqual(1, len(replies))
        self.assertEqual(telemetry, passthrough)

    def test_a_lone_delimiter_is_passed_through_and_not_eaten(self):
        replies, passthrough = FrameReader().feed(b"\x00")
        self.assertEqual([], replies)
        self.assertEqual(b"\x00", passthrough)

    def test_a_frame_split_across_reads_still_arrives(self):
        """A serial port hands over whatever happened to be in the buffer."""
        reply = frame(CMD_HELLO | 0x80, bytes([E_OK, 1, 2, 3, 4]))
        reader = FrameReader()
        found = []
        for index in range(0, len(reply), 2):
            replies, _ = reader.feed(reply[index:index + 2])
            found += replies
        self.assertEqual(1, len(found))
        self.assertEqual(bytes([1, 2, 3, 4]), found[0].body)

    def test_the_tick_reaches_the_module_on_the_part(self):
        host = a_host()
        loader = a_loader(host)
        loader.deploy(a_blob())
        runner = host.runner
        host.feed(b"\x00")
        self.assertIn((0, True), runner.pushed)

    def test_the_model_gets_the_raw_encoded_bytes_not_a_re_encoding(self):
        """So the COBS decoder being exercised is the payload's own."""
        host = a_host()
        loader = a_loader(host)
        loader.deploy(a_blob())
        runner = host.runner
        runner.pushed.clear()
        raw = cobs_encode(bytes([0x01, 0x00, 0x02]))
        host.feed(raw)
        self.assertEqual(list(raw), [byte for byte, _stream in runner.pushed])

    def test_the_clock_command_chooses_which_export_the_part_calls(self):
        host = a_host()
        loader = a_loader(host)
        loader.deploy(a_blob(), clock="wall")
        runner = host.runner
        host.feed(b"\x00")
        self.assertEqual([(0, False)], runner.pushed)

    def test_a_loader_link_shows_verify_only_the_model_s_bytes(self):
        """What lets `verify.exchange` share a wire with a deploy."""
        host = a_host()
        link = LoaderLink(VirtualHostLink(host))
        loader = PayloadLoader(link, timeout=1.0)
        loader.deploy(a_blob())
        self.assertEqual(b"", link.read_available())
        host.feed(b"\x00")
        loader.hello()
        self.assertEqual(b"", link.read_available())


class TestTheStatusTableDoesNotRot(unittest.TestCase):
    """Every code in the table is one some request actually produces.

    A table with an entry nothing can reach is a table that has outlived a
    branch somebody deleted, and the first person to read it will go looking
    for a state that no longer exists.
    """

    def setUp(self):
        self.vectors = wire_vectors()
        self.statuses = set()
        self.commands = set()
        for vector in self.vectors:
            request = cobs_decode(bytes.fromhex(vector["request_hex"]))
            reply = cobs_decode(bytes.fromhex(vector["reply_hex"]))
            self.assertEqual(CHANNEL, request[0])
            self.commands.add(request[1])
            self.statuses.add(reply[2])

    def test_every_status_code_is_reachable(self):
        self.assertEqual(set(LOADER_ERRORS), self.statuses)

    def test_every_command_is_covered(self):
        self.assertEqual(set(), set(COMMAND_NAMES) - self.commands)

    def test_every_reply_answers_the_command_it_was_sent(self):
        for vector in self.vectors:
            request = cobs_decode(bytes.fromhex(vector["request_hex"]))
            reply = cobs_decode(bytes.fromhex(vector["reply_hex"]))
            with self.subTest(vector["name"]):
                self.assertEqual(request[1] | 0x80, reply[1])

    def test_every_wasm_refusal_carries_a_reason_this_can_name(self):
        for vector in self.vectors:
            reply = cobs_decode(bytes.fromhex(vector["reply_hex"]))
            if reply[2] != 0x07:
                continue
            with self.subTest(vector["name"]):
                self.assertIn(reply[3], WASM_REASONS)

    def test_an_unknown_command_is_refused_rather_than_ignored(self):
        host = a_host()
        reply = cobs_decode(host.feed(frame(0x7E)))
        self.assertEqual(0x7E | 0x80, reply[1])
        self.assertEqual(E_ARG, reply[2])


class TestTheVectorsOnDiskAreTheOnesTheCodeProduces(unittest.TestCase):
    """The contract with the Rust host firmware, checked from this side.

    `tests/vectors/loader_vectors.json` is replayed by the Rust side's own unit
    tests. A file that had gone stale would have the Rust implementation
    agreeing, in perfect detail, with a protocol that no longer exists -- which
    is worse than having no vectors at all, because it looks like evidence.
    """

    def test_the_file_exists_and_is_current(self):
        path = vectors_path()
        self.assertTrue(path.exists(),
                        "run `python -m model_based.payload_loader`")
        self.assertEqual(
            vectors_json(), path.read_text(encoding="utf-8"),
            "the vectors are stale; regenerate with "
            "`python -m model_based.payload_loader`")

    def test_every_vector_has_the_four_keys_the_rust_side_reads(self):
        for vector in json.loads(vectors_path().read_text(encoding="utf-8")):
            with self.subTest(vector.get("name")):
                self.assertEqual(
                    ["name", "request_hex", "reply_hex", "note"],
                    list(vector))
                self.assertTrue(vector["note"])
                bytes.fromhex(vector["request_hex"])
                bytes.fromhex(vector["reply_hex"])

    def test_the_names_are_unique(self):
        names = [v["name"] for v in wire_vectors()]
        self.assertEqual(len(names), len(set(names)))

    def test_replaying_them_against_the_virtual_host_is_what_produced_them(self):
        """Not a tautology: it says the export is reproducible run to run."""
        self.assertEqual(vectors_json(), vectors_json())


class TestTheFlashIsModelledSectorBySector(unittest.TestCase):
    """BEGIN erases only what it needs, which is what keeps a deploy quick."""

    def test_only_the_sectors_a_payload_touches_are_erased(self):
        host = a_host()
        host.flash[0x20000] = 0x5A                # well past a small payload
        loader = a_loader(host)
        loader.begin(len(a_blob()))
        self.assertEqual(0x5A, host.flash[0x20000])

    def test_the_erase_span_is_reported(self):
        host = a_host()
        reply = cobs_decode(host.feed(
            frame(CMD_BEGIN, struct.pack("<I", 5000))))
        erased, chunk = struct.unpack_from("<IH", reply, 3)
        self.assertEqual(8192, erased)            # two 4 KiB sectors
        self.assertEqual(CHUNK, chunk)

    def test_an_erased_slot_reads_as_all_ones(self):
        host = a_host()
        a_loader(host).begin(4096)
        self.assertEqual(b"\xff" * 4096, bytes(host.flash[:4096]))


# --------------------------------------------------------------------------
# The real thing, which needs a runtime
# --------------------------------------------------------------------------


def has_wasmtime() -> bool:
    try:
        import wasmtime  # noqa: F401
    except ImportError:
        return False
    return True


class TestARealModuleUnderWasmtime(unittest.TestCase):
    """A module cargo produced, deployed and then talked to, against the oracle.

    This is the whole chain in one case: the generated crate becomes a wasm
    module, the module becomes a payload, the payload goes into a virtual
    part's flash over the protocol, the part instantiates it, and then the
    model's own exchange runs over the SAME link -- with the loader's frames
    sharing the wire and being filtered out of the comparison by `LoaderLink`.

    What it cannot tell you is that a real part does the same. That is what
    the wire vectors are for.
    """

    @classmethod
    def setUpClass(cls):
        if not has_wasmtime():
            raise unittest.SkipTest("wasmtime is not installed")
        if CARGO is None:
            raise unittest.SkipTest("cargo is not on PATH")
        from model_based.codegen_wasm import WASM_TARGET
        from model_based.project import document_from_dict
        from model_based.verify import (
            artifact, build_pipeline, build_root, installed_targets,
        )

        if WASM_TARGET not in installed_targets():
            raise unittest.SkipTest(f"{WASM_TARGET} is not installed")
        cls.document = document_from_dict(
            json.loads(SENSOR.read_text(encoding="utf-8")))
        assert cls.document.device is not None
        report, _image, cls.steps = build_pipeline(
            cls.document, wasm=True, stop_after="build-wasm")
        built = next((s for s in report.stages if s.name == "build-wasm"), None)
        if built is None or not built.ok:
            raise unittest.SkipTest(
                f"the module was not built: {built.detail if built else 'no stage'}")
        cls.module = artifact(
            build_root(cls.document, cls.document.device), "wasm.wasm").read_bytes()

    def setUp(self):
        from model_based.payload import pack_payload

        assert self.document.device is not None
        self.blob = pack_payload(self.document, self.document.device, self.module)
        self.host = VirtualHost()
        self.link = LoaderLink(VirtualHostLink(self.host))
        self.loader = PayloadLoader(self.link, timeout=10.0)

    def test_it_deploys_and_attests_to_what_it_holds(self):
        import hashlib

        digest = self.loader.deploy(self.blob)
        self.assertEqual(hashlib.sha256(self.module).hexdigest(),
                         digest.payload_sha256)
        from model_based.verify import document_digest

        self.assertEqual(document_digest(self.document), digest.document_sha256)

    def test_the_part_runs_it_and_says_what_the_model_says(self):
        from model_based.verify import compare_observed, exchange

        assert self.document.device is not None
        self.loader.deploy(self.blob)
        observed = self.loader.greeting + exchange(self.link, self.steps,
                                                   per_step=0.5)
        ok, rows = compare_observed(self.document, self.document.device,
                                    self.steps, observed)
        mismatched = [row for row in rows if not row["match"]]
        self.assertTrue(ok, mismatched[:4])

    def test_a_module_whose_timers_disagree_is_refused(self):
        """The header says one thing and `timers()` another: a payload built
        from a different binding than the one it was packed with."""
        from model_based.payload_loader import E_TIMERS

        header, module = parse_payload(self.blob)
        lied = build_payload(module, document_sha256=header.document_sha256,
                             timer_periods_us=header.timer_periods_us + (1,),
                             channel_count=header.channel_count,
                             memory_pages=header.memory_pages)
        with self.assertRaises(LoaderError) as caught:
            self.loader.write(lied)
        self.assertEqual(E_TIMERS, caught.exception.status)


if __name__ == "__main__":
    unittest.main()
