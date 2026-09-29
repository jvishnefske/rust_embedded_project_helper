"""The payload container: its layout, its refusals, and the magic-last rule.

The container exists so that a part can NAME the document it is running, and
so that a slot which was half-written reads as empty rather than as a payload
that traps. Both of those are properties of an ordering -- what is written
when -- rather than of a data structure, so most of what is below is about
what a reader sees at each stage rather than about round-tripping fields.

Nothing here needs a toolchain. The binary-format readers are checked against a
hand-assembled module so they run on a bare interpreter, and against a module
cargo actually produced when there is a cargo, because a reader that only ever
sees modules written by the same test is a reader that agrees with itself.
"""

import json
import os
import shutil
import struct
import unittest
from pathlib import Path

from model_based.channels import Channel, ChannelSystem, Field, MessageType
from model_based.codegen_wasm import WASM_TARGET, wasm_exports
from model_based.device import DeviceBinding, Timer
from model_based.expr import FUNCTIONS
from model_based.payload import (
    CLOCK_MODES,
    HEADER_CRC_OFFSET,
    HEADER_LEN,
    HOST_MATH_IMPORTS,
    MAGIC,
    MAX_CHANNELS,
    PayloadError,
    build_payload,
    crc32,
    header_crc32,
    pack_payload,
    parse_payload,
    wasm_imports,
    wasm_memory_pages,
    wasm_timer_count,
)
from model_based.project import SystemDocument, document_from_dict

ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "examples/sensor-node.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")


# --------------------------------------------------------------------------
# A module, assembled by hand
# --------------------------------------------------------------------------


def leb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def section(identifier: int, body: bytes) -> bytes:
    return bytes([identifier]) + leb(len(body)) + body


def vector(items) -> bytes:
    items = list(items)
    return leb(len(items)) + b"".join(items)


def name(text: str) -> bytes:
    encoded = text.encode("utf-8")
    return leb(len(encoded)) + encoded


def tiny_module(*, pages: int = 1, imports=(), timers: int | None = None) -> bytes:
    """A WebAssembly module with exactly the sections a reader here looks at.

    Assembled rather than compiled so that every case below -- an import the
    host does not provide, a module with no memory, a `timers()` that
    disagrees with the binding -- is reachable on a machine with no Rust at
    all. Producing them with cargo would mean four generated crates and a
    minute of build for checks that are about forty bytes of binary format.
    """
    imports = list(imports)
    out = bytearray(b"\0asm\x01\x00\x00\x00")
    #: type 0 is `() -> i32`, which `timers` has; type 1 is `(f32) -> f32`,
    #: which every libm import has.
    out += section(1, vector([b"\x60\x00\x01\x7f", b"\x60\x01\x7d\x01\x7d"]))
    if imports:
        out += section(2, vector([
            name(module) + name(field) + b"\x00" + leb(1)
            for module, field in imports
        ]))
    if timers is not None:
        out += section(3, vector([leb(0)]))
    if pages:
        out += section(5, vector([b"\x00" + leb(pages)]))
    exports = []
    if pages:
        exports.append(name("memory") + b"\x02" + leb(0))
    if timers is not None:
        exports.append(name("timers") + b"\x00" + leb(len(imports)))
    if exports:
        out += section(7, vector(exports))
    if timers is not None:
        body = leb(0) + b"\x41" + leb(timers) + b"\x0b"
        out += section(10, vector([leb(len(body)) + body]))
    return bytes(out)


def a_document(channels: int = 2) -> SystemDocument:
    """A document with `channels` channels and nothing else worth having."""
    message = MessageType("reading", [Field("value", "f32")])
    return SystemDocument(
        name="payload-under-test",
        channels=ChannelSystem(
            types=[message],
            channels=[Channel(f"topic{index}", "reading", "uart")
                      for index in range(channels)],
        ),
    )


def a_binding(timers=()) -> DeviceBinding:
    return DeviceBinding(chip="esp32c3", timers=[Timer(event, hz)
                                                 for event, hz in timers])


# --------------------------------------------------------------------------


class TestTheHeaderRoundTrips(unittest.TestCase):
    """What was packed is what comes back out."""

    def blob(self, **kwargs) -> bytes:
        options = dict(document_sha256="ab" * 32, timer_periods_us=(1000, 500),
                       channel_count=3, clock_mode="stream")
        options.update(kwargs)
        return build_payload(tiny_module(), **options)

    def test_every_field_survives(self):
        header, module = parse_payload(self.blob())
        self.assertEqual(header.document_sha256, "ab" * 32)
        self.assertEqual(header.timer_periods_us, (1000, 500))
        self.assertEqual(header.timer_count, 2)
        self.assertEqual(header.channel_count, 3)
        self.assertEqual(header.clock_mode, "stream")
        self.assertEqual(header.memory_pages, 1)
        self.assertEqual(module, tiny_module())
        self.assertEqual(header.payload_crc32, crc32(tiny_module()))

    def test_the_header_is_sixty_four_bytes_and_the_table_follows_it(self):
        """An interpreter with no allocator reads it into a buffer it sized."""
        blob = self.blob()
        self.assertEqual(blob[:4], MAGIC)
        self.assertEqual(
            struct.unpack_from("<2I", blob, HEADER_LEN), (1000, 500))
        self.assertEqual(blob[HEADER_LEN + 8:], tiny_module())

    def test_as_dict_says_what_the_header_says(self):
        header, _module = parse_payload(self.blob())
        self.assertEqual(header.as_dict()["timer_periods_us"], [1000, 500])
        self.assertEqual(header.as_dict()["clock_mode"], "stream")

    def test_both_clock_modes_are_writable_and_readable(self):
        for mode in sorted(CLOCK_MODES):
            with self.subTest(mode):
                header, _ = parse_payload(self.blob(clock_mode=mode))
                self.assertEqual(header.clock_mode, mode)

    def test_a_model_with_no_timers_has_no_table(self):
        blob = self.blob(timer_periods_us=())
        header, module = parse_payload(blob)
        self.assertEqual(header.timer_periods_us, ())
        self.assertEqual(len(blob), HEADER_LEN + len(module))

    def test_a_truncated_slot_is_refused_rather_than_read_short(self):
        blob = self.blob()
        with self.assertRaises(PayloadError) as caught:
            parse_payload(blob[:-4])
        self.assertIn("holds", str(caught.exception))

    def test_a_payload_whose_bytes_changed_fails_its_crc(self):
        blob = bytearray(self.blob())
        blob[-1] ^= 0xFF
        with self.assertRaises(PayloadError) as caught:
            parse_payload(bytes(blob))
        self.assertIn("payload CRC", str(caught.exception))

    def test_reserved_bytes_somebody_set_are_refused(self):
        """Padding nobody checks is padding a later version cannot use."""
        blob = bytearray(self.blob())
        blob[56] = 0x01
        struct.pack_into("<I", blob, HEADER_CRC_OFFSET, header_crc32(blob[:64]))
        with self.assertRaises(PayloadError) as caught:
            parse_payload(bytes(blob))
        self.assertIn("reserved", str(caught.exception))


class TestTheMagicIsWrittenLast(unittest.TestCase):
    """The whole validity scheme, and the reason no second sector is needed.

    A slot is valid when its first word says MBWP, and that word is programmed
    only after the CRCs have been checked against what actually landed. For
    that to work the header CRC must be the same before and after -- so it is
    computed with the magic field masked to zero -- and a slot missing its
    magic must read as EMPTY rather than as CORRUPT, because those are
    different facts and only one of them is a reason to worry.
    """

    def setUp(self):
        self.blob = build_payload(tiny_module(), document_sha256="cd" * 32)

    def test_the_header_crc_does_not_depend_on_the_magic(self):
        without = bytearray(self.blob[:HEADER_LEN])
        without[0:4] = b"\x00\x00\x00\x00"
        erased = bytearray(self.blob[:HEADER_LEN])
        erased[0:4] = b"\xff\xff\xff\xff"
        stored = struct.unpack_from("<I", self.blob, HEADER_CRC_OFFSET)[0]
        self.assertEqual(stored, header_crc32(self.blob[:HEADER_LEN]))
        self.assertEqual(stored, header_crc32(bytes(without)))
        self.assertEqual(stored, header_crc32(bytes(erased)))

    def test_a_slot_without_its_magic_reads_as_empty_not_as_corrupt(self):
        for first_word, what in ((b"\x00\x00\x00\x00", "zeroed"),
                                 (b"\xff\xff\xff\xff", "erased")):
            partial = first_word + self.blob[4:]
            with self.subTest(what):
                with self.assertRaises(PayloadError) as caught:
                    parse_payload(partial)
                self.assertIn("empty slot", str(caught.exception))
                self.assertNotIn("corrupt", str(caught.exception))

    def test_writing_the_magic_last_completes_the_payload(self):
        """The exact sequence a loader performs, in three lines."""
        slot = bytearray(b"\xff" * len(self.blob))
        slot[4:] = self.blob[4:]                       # everything but the magic
        with self.assertRaises(PayloadError):
            parse_payload(bytes(slot))
        slot[0:4] = MAGIC                              # and now the marker
        header, module = parse_payload(bytes(slot))
        self.assertEqual(header.document_sha256, "cd" * 32)
        self.assertEqual(module, tiny_module())

    def test_a_magic_over_a_broken_header_is_corrupt_and_says_so(self):
        blob = bytearray(self.blob)
        blob[48] ^= 0xFF                               # the timer count
        with self.assertRaises(PayloadError) as caught:
            parse_payload(bytes(blob))
        self.assertIn("corrupt", str(caught.exception))


class TestTheBinaryFormatReaders(unittest.TestCase):
    """Siblings of `codegen_wasm.wasm_exports`, checked the same way."""

    def test_they_refuse_something_that_is_not_a_module(self):
        for reader in (wasm_imports, wasm_memory_pages, wasm_timer_count):
            with self.subTest(reader.__name__):
                with self.assertRaises(ValueError):
                    reader(b"not a wasm module at all")

    def test_an_empty_module_declares_nothing(self):
        empty = b"\0asm\x01\x00\x00\x00"
        self.assertEqual([], wasm_imports(empty))
        self.assertEqual(0, wasm_memory_pages(empty))
        self.assertIsNone(wasm_timer_count(empty))

    def test_the_memory_section_gives_the_page_count(self):
        self.assertEqual(1, wasm_memory_pages(tiny_module(pages=1)))
        self.assertEqual(17, wasm_memory_pages(tiny_module(pages=17)))
        self.assertEqual(0, wasm_memory_pages(tiny_module(pages=0)))

    def test_the_import_section_gives_module_and_name_in_order(self):
        module = tiny_module(imports=[("env", "sqrtf"), ("env", "powf")])
        self.assertEqual([("env", "sqrtf"), ("env", "powf")], wasm_imports(module))

    def test_the_timer_count_is_read_out_of_the_function_body(self):
        """So a module built from another binding is caught before it ships."""
        self.assertEqual(0, wasm_timer_count(tiny_module(timers=0)))
        self.assertEqual(3, wasm_timer_count(tiny_module(timers=3)))

    def test_the_timer_count_survives_imported_functions_before_it(self):
        """The function index space puts every import first, and forgetting
        that reads the body of the wrong function."""
        module = tiny_module(imports=[("env", "sqrtf")], timers=2)
        self.assertEqual(2, wasm_timer_count(module))

    def test_a_module_without_the_export_answers_none_rather_than_guessing(self):
        self.assertIsNone(wasm_timer_count(tiny_module()))


class TestTheLibmNamesAreDerived(unittest.TestCase):
    """A hard-coded copy of `expr`'s catalogue would be right until it was not."""

    def test_every_libm_function_expr_can_emit_is_allowed(self):
        for fn in FUNCTIONS.values():
            if not fn.needs_libm:
                continue
            symbol = fn.rust.partition("libm::")[2].split("(", 1)[0]
            with self.subTest(fn.name):
                self.assertIn(symbol, HOST_MATH_IMPORTS)

    def test_nothing_that_is_not_a_libm_call_is_allowed(self):
        """`isnan` renders as a method, not a call into libm."""
        self.assertNotIn("is_nan", HOST_MATH_IMPORTS)
        self.assertNotIn("isnanf", HOST_MATH_IMPORTS)

    def test_the_names_are_the_single_precision_ones(self):
        """The generated code works in `f32`; `sqrt` would be the wrong symbol."""
        self.assertIn("sqrtf", HOST_MATH_IMPORTS)
        self.assertNotIn("sqrt", HOST_MATH_IMPORTS)


class TestEveryRefusalNamesWhatItRefused(unittest.TestCase):
    """The audience is somebody holding a module they believe is fine."""

    def test_an_import_the_host_cannot_provide(self):
        module = tiny_module(imports=[("wasi_snapshot_preview1", "fd_write")])
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding(), module)
        self.assertIn("wasi_snapshot_preview1.fd_write", str(caught.exception))

    def test_a_libm_import_is_allowed_through(self):
        module = tiny_module(imports=[("env", "sqrtf")])
        header, _ = parse_payload(pack_payload(a_document(), a_binding(), module))
        self.assertEqual(header.channel_count, 2)

    def test_a_timer_count_that_disagrees_with_the_binding(self):
        module = tiny_module(timers=3)
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding([("sample", 100.0)]), module)
        message = str(caught.exception)
        self.assertIn("timers() returns 3", message)
        self.assertIn("sample", message)

    def test_a_timer_count_that_agrees_is_packed(self):
        module = tiny_module(timers=1)
        header, _ = parse_payload(pack_payload(
            a_document(), a_binding([("sample", 100.0)]), module))
        self.assertEqual(header.timer_periods_us, (10_000,))

    def test_a_model_with_255_channels(self):
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(MAX_CHANNELS), a_binding(), tiny_module())
        message = str(caught.exception)
        self.assertIn("payload-under-test", message)
        self.assertIn(str(MAX_CHANNELS), message)

    def test_a_model_with_254_channels_is_the_largest_that_fits(self):
        header, _ = parse_payload(pack_payload(
            a_document(MAX_CHANNELS - 1), a_binding(), tiny_module()))
        self.assertEqual(header.channel_count, MAX_CHANNELS - 1)

    def test_a_module_with_no_linear_memory(self):
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding(), tiny_module(pages=0))
        self.assertIn("no linear memory", str(caught.exception))

    def test_something_that_is_not_a_module_at_all(self):
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding(), b"\x7fELF and then some")
        self.assertIn("WebAssembly", str(caught.exception))

    def test_a_clock_mode_nobody_defined(self):
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding(), tiny_module(),
                         clock_mode="whenever")
        self.assertIn("whenever", str(caught.exception))

    def test_a_timer_whose_period_is_not_a_period(self):
        with self.assertRaises(PayloadError) as caught:
            pack_payload(a_document(), a_binding([("sample", 0.0)]),
                         tiny_module(timers=1))
        self.assertIn("sample", str(caught.exception))

    def test_a_document_digest_that_is_not_a_digest(self):
        with self.assertRaises(PayloadError) as caught:
            build_payload(tiny_module(), document_sha256="ab")
        self.assertIn("32 bytes", str(caught.exception))


class TestThePayloadNamesItsDocument(unittest.TestCase):
    """The reason the container exists at all.

    A deployed part can be asked what it is running and answer with the same
    digest that sits at the top of `verify.py`'s chain of evidence. If these
    two ever computed it differently the answer would still look like a
    sha256, which is the worst possible way for it to be wrong.
    """

    def test_it_is_exactly_verify_document_digest(self):
        from model_based.verify import document_digest

        document = a_document()
        header, _ = parse_payload(
            pack_payload(document, a_binding(), tiny_module()))
        self.assertEqual(header.document_sha256, document_digest(document))

    def test_two_different_documents_get_two_different_digests(self):
        first, _ = parse_payload(
            pack_payload(a_document(2), a_binding(), tiny_module()))
        second, _ = parse_payload(
            pack_payload(a_document(3), a_binding(), tiny_module()))
        self.assertNotEqual(first.document_sha256, second.document_sha256)


@unittest.skipUnless(CARGO, "cargo is not on PATH")
class TestTheReadersAgainstAModuleCargoProduced(unittest.TestCase):
    """A reader that only ever sees modules this test wrote agrees with itself."""

    @classmethod
    def setUpClass(cls):
        from model_based.verify import (
            artifact, build_pipeline, build_root, installed_targets,
        )

        if WASM_TARGET not in installed_targets():
            raise unittest.SkipTest(f"{WASM_TARGET} is not installed")
        cls.document = document_from_dict(
            json.loads(SENSOR.read_text(encoding="utf-8")))
        assert cls.document.device is not None
        report, _image, _steps = build_pipeline(
            cls.document, wasm=True, stop_after="build-wasm")
        built = next((s for s in report.stages if s.name == "build-wasm"), None)
        if built is None or not built.ok:
            raise unittest.SkipTest(
                f"the module was not built: {built.detail if built else 'no stage'}")
        cls.module = artifact(
            build_root(cls.document, cls.document.device), "wasm.wasm").read_bytes()

    def test_it_declares_linear_memory(self):
        self.assertGreater(wasm_memory_pages(self.module), 0)

    def test_every_import_is_one_the_host_firmware_provides(self):
        for module, field in wasm_imports(self.module):
            with self.subTest(f"{module}.{field}"):
                self.assertEqual("env", module)
                self.assertIn(field, HOST_MATH_IMPORTS)

    def test_its_timer_count_is_the_binding_s(self):
        assert self.document.device is not None
        self.assertEqual(
            len(self.document.device.timers), wasm_timer_count(self.module))

    def test_it_packs_and_parses(self):
        assert self.document.device is not None
        blob = pack_payload(self.document, self.document.device, self.module)
        header, module = parse_payload(blob)
        self.assertEqual(module, self.module)
        self.assertEqual(header.payload_len, len(self.module))
        self.assertIn("memory", wasm_exports(module))


if __name__ == "__main__":
    unittest.main()
