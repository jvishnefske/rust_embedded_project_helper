"""Inputs the fuzz targets in `fuzz/` found, kept as plain tests.

Each test is one input that used to escape as the wrong exception -- a
`RecursionError`, a `struct.error`, a `KeyError` -- or that quietly produced
something wrong: a frame rewritten by the frame before it, a 4 MiB virtual
part that grew to 4 GiB on request, a Rust literal rustc refuses. The fuzz
targets keep looking; these keep what they found found.
"""

import struct
import unittest

from test_esp_image import fake_elf

from model_based import expr
from model_based.esp_image import ImageError, parse_image, read_elf
from model_based.esp_rom import (
    CHANGE_BAUDRATE,
    FLASH_BEGIN,
    FLASH_DATA,
    FLASH_END,
    READ_REG,
    SPI_ATTACH,
    SPI_FLASH_MD5,
    SlipReader,
    VirtualDevice,
    checksum,
    pack_request,
    parse_response,
)
from model_based.io import loads
from model_based.render import to_c, to_python, to_rust


class TestExpressionsCannotRecurseForever(unittest.TestCase):
    def test_deep_parentheses_are_an_expression_error(self):
        with self.assertRaises(expr.ExprError):
            expr.parse("(" * 3000 + "1" + ")" * 3000)

    def test_a_long_run_of_unary_minus_is_an_expression_error(self):
        with self.assertRaises(expr.ExprError):
            expr.parse("-" * 5000 + "1")

    def test_a_long_flat_sum_is_an_expression_error(self):
        """Parsed in a loop, but the tree is as deep as the chain is long, and
        the type checker, the interpreter and the renderers all recurse."""
        with self.assertRaises(expr.ExprError):
            expr.parse("+".join(["x"] * 2000))

    def test_a_deep_but_reasonable_expression_still_works_everywhere(self):
        source = "(" * 60 + "x" + ")" * 60 + "+ 1" * 60
        node = expr.parse(source)
        self.assertEqual(expr.typecheck(node, ["x"]), "float")
        self.assertEqual(expr.evaluate(node, {"x": 1.0}), 61.0)
        for render in (to_c, to_python, to_rust):
            self.assertTrue(render(node))


class TestNamesAreNamesInEveryLanguage(unittest.TestCase):
    def test_a_superscript_is_not_part_of_a_name(self):
        """`x²` is alphanumeric, and a syntax error in Python, C and Rust."""
        with self.assertRaises(expr.ExprError) as caught:
            expr.parse("x² + 1")
        self.assertEqual(caught.exception.position, 1)

    def test_ordinary_names_are_unchanged(self):
        self.assertEqual(expr.variables(expr.parse("_a1 + b_2")), ["_a1", "b_2"])


class TestNumbersRenderAsNumbers(unittest.TestCase):
    def test_a_literal_past_double_range_is_refused(self):
        """It became `inf`, which C and Python read as a variable name."""
        with self.assertRaises(expr.ExprError):
            expr.parse("1e999")

    def test_a_literal_past_f32_range_renders_as_rusts_infinity(self):
        """rustc refuses `1e39` as an f32 literal (overflowing_literals)."""
        self.assertEqual(to_rust("1e39"), "f32::INFINITY")
        self.assertEqual(to_rust("-1e39"), "-f32::INFINITY")
        self.assertEqual(to_rust("3.4e38"), "3.4e+38")
        self.assertEqual(to_c("1e39"), "1e+39")


class TestRenderingsKeepTheTree(unittest.TestCase):
    def test_pythons_ldexp_gets_an_integer_exponent(self):
        """`math.ldexp(x, 3.0)` is a TypeError; C and Rust truncate."""
        self.assertEqual(to_python("ldexp(x, 3)"), "math.ldexp(x, int(3.0))")

    def test_a_conditional_inside_a_conditional_is_parenthesised(self):
        """Unparenthesised, Python read `a ? (b ? c : d) : f` as
        `c if b else (d if a else f)`, and C read `(a ? b : c) ? d : f` as
        `a ? b : (c ? d : f)`."""
        self.assertEqual(to_python("a ? (b ? c : d) : f"), "(c if b else d) if a else f")
        self.assertEqual(to_c("(a ? b : c) ? d : f"), "(a ? b : c) ? d : f")
        self.assertEqual(to_rust("a ? (b ? c : d) : f"),
                         "if a { if b { c } else { d } } else { f }")

    def test_a_comparison_of_comparisons_is_not_a_chain(self):
        """Python chains `a < b == (c < d)` into `a < b and b == (c < d)`, and
        rustc refuses a chain outright."""
        self.assertEqual(to_python("(a < b) == (c < d)"), "(a < b) == (c < d)")
        self.assertEqual(to_rust("(a < b) == (c < d)"), "(a < b) == (c < d)")
        self.assertEqual(to_c("(a < b) == (c < d)"), "a < b == c < d")


class TestElfReading(unittest.TestCase):
    def test_four_bytes_of_magic_are_an_image_error(self):
        with self.assertRaises(ImageError):
            read_elf(b"\x7fELF")

    def test_a_truncated_header_is_an_image_error(self):
        with self.assertRaises(ImageError):
            read_elf(fake_elf([(0x40380000, b"abcd")])[:40])

    def test_a_truncated_section_table_is_an_image_error(self):
        with self.assertRaises(ImageError):
            read_elf(fake_elf([(0x40380000, b"abcd")])[:100])

    def test_section_data_past_the_end_is_an_image_error(self):
        """It used to be sliced short and flashed."""
        with self.assertRaises(ImageError):
            read_elf(fake_elf([(0x40380000, b"abcdefgh")])[:-4])

    def test_a_zero_section_header_size_is_an_image_error(self):
        elf = bytearray(fake_elf([(0x40380000, b"abcd")]))
        struct.pack_into("<H", elf, 46, 0)
        with self.assertRaises(ImageError):
            read_elf(bytes(elf))


class TestImageReading(unittest.TestCase):
    def test_a_lone_magic_byte_is_an_image_error(self):
        with self.assertRaises(ImageError):
            parse_image(b"\xe9")

    def test_a_missing_segment_header_is_an_image_error(self):
        header = bytes([0xE9, 1]) + bytes(22)
        with self.assertRaises(ImageError):
            parse_image(header)

    def test_an_image_with_no_room_for_its_checksum_is_an_image_error(self):
        """With the digest flag set, the 'checksum' came out of the header."""
        header = bytearray([0xE9, 0]) + bytearray(22)
        header[23] = 1
        with self.assertRaises(ImageError):
            parse_image(bytes(header) + bytes(8))


class TestSlipFraming(unittest.TestCase):
    def test_an_escape_cut_short_by_end_does_not_reach_the_next_frame(self):
        reader = SlipReader()
        self.assertEqual(reader.feed(b"\xc0a\xdb\xc0\xc0bc\xc0"), [b"a", b"bc"])

    def test_the_same_holds_when_the_bytes_arrive_one_at_a_time(self):
        reader = SlipReader()
        packets = []
        for byte in b"\xc0a\xdb\xc0\xc0bc\xc0":
            packets += reader.feed(bytes([byte]))
        self.assertEqual(packets, [b"a", b"bc"])


def _ask(device: VirtualDevice, command: int, payload: bytes = b"", value: int = 0):
    reader = SlipReader()
    packets = reader.feed(device.feed(pack_request(command, payload, value)))
    return [parse_response(p) for p in packets]


class TestVirtualDeviceRefusesMalformedRequests(unittest.TestCase):
    def setUp(self):
        self.device = VirtualDevice()
        _ask(self.device, SPI_ATTACH, bytes(8))

    def assertRefused(self, responses, error):
        self.assertEqual(len(responses), 1)
        self.assertFalse(responses[0].ok)
        self.assertEqual(responses[0].error, error)

    def test_short_payloads_are_refused_rather_than_raising(self):
        for command, payload in ((READ_REG, b"\x01"), (CHANGE_BAUDRATE, b""),
                                 (FLASH_DATA, bytes(8)), (FLASH_END, b"\x00\x00"),
                                 (SPI_FLASH_MD5, bytes(4))):
            with self.subTest(command=command):
                self.assertRefused(_ask(self.device, command, payload), 0x05)

    def test_a_flash_begin_past_the_end_of_flash_does_not_grow_it(self):
        size = len(self.device.flash)
        payload = struct.pack("<IIIII", 1 << 30, 1, 0x400, size, 0)
        self.assertRefused(_ask(self.device, FLASH_BEGIN, payload), 0x06)
        self.assertEqual(len(self.device.flash), size)

    def test_flash_data_past_the_end_of_flash_does_not_grow_it(self):
        size = len(self.device.flash)
        begin = struct.pack("<IIIII", 4, 1, 0x400, size - 4, 0)
        self.assertTrue(_ask(self.device, FLASH_BEGIN, begin)[0].ok)
        body = b"\x11" * 64
        data = struct.pack("<IIII", len(body), 0, 0, 0) + body
        self.assertRefused(_ask(self.device, FLASH_DATA, data, checksum(body)), 0x08)
        self.assertEqual(len(self.device.flash), size)

    def test_unattached_flash_commands_are_still_ignored_in_silence(self):
        device = VirtualDevice()
        self.assertEqual(_ask(device, FLASH_DATA, b"\x00"), [])


class TestModelDocumentsFailAsValueErrors(unittest.TestCase):
    def test_wrong_shapes_are_value_errors(self):
        for text in ('{"elements": [{"kind": "x"}]}',
                     '{"elements": 5}',
                     '{"elements": [7]}',
                     '{"elements": [{"id": [], "kind": "k"}]}',
                     '{"elements": [{"id": "a", "kind": "k", "attrs": []}]}',
                     '{"requirements": [{"id": "r", "text": "t", "parent": 3}]}',
                     '{"traces": [{"source": "a"}]}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                loads(text)

    def test_a_document_nested_past_the_recursion_limit_is_a_value_error(self):
        with self.assertRaises(ValueError):
            loads("[" * 200000 + "]" * 200000)


if __name__ == "__main__":
    unittest.main()
