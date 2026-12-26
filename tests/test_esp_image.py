"""The ESP-IDF image format.

The load-bearing test is the last one: the image this builds is compared
byte-for-byte against the one `espflash` builds from the same ELF. That is a
real oracle for a format where every field is plausible and only one
arrangement boots -- and it is skipped, not faked, when espflash is absent.

The alignment tests exist because the 64 KiB rule is the part that is easy to
get wrong and impossible to notice: an image with no padding segment is
well-formed, passes its own checksum, and does not run.
"""

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.device import CHIPS
from model_based.esp_image import (
    IMAGE_HEADER_LEN,
    MMU_PAGE,
    SEGMENT_HEADER_LEN,
    ImageError,
    Segment,
    build_image,
    merge_adjacent,
    parse_image,
    read_elf,
)

ESPFLASH = shutil.which("espflash") or os.environ.get("ESPFLASH")


SHT_PROGBITS, SHT_NOBITS = 1, 8
SHF_ALLOC = 0x2


def fake_elf(sections, entry=0x42010072):
    """A minimal 32-bit little-endian ELF with the given allocated sections.

    ``sections`` is a list of ``(address, payload)``; a payload of ``None``
    makes it SHT_NOBITS, which is how BSS appears and which must be skipped.
    """
    header = bytearray(52)
    header[0:4] = b"\x7fELF"
    header[4] = 1          # 32-bit
    header[5] = 1          # little-endian
    header[6] = 1
    struct.pack_into("<HHI", header, 16, 2, 94, 1)      # ET_EXEC, RISC-V

    count = len(sections) + 1                            # index 0 is reserved
    section_offset = 52
    data_offset = section_offset + 40 * count

    table = bytearray(40)                                # the null section
    body = bytearray()
    for address, payload in sections:
        if payload is None:
            table += struct.pack("<IIIIIIIIII", 0, SHT_NOBITS, SHF_ALLOC,
                                 address, 0, 64, 0, 0, 4, 0)
            continue
        table += struct.pack("<IIIIIIIIII", 0, SHT_PROGBITS, SHF_ALLOC, address,
                             data_offset + len(body), len(payload), 0, 0, 4, 0)
        body += payload

    struct.pack_into("<II", header, 24, entry, 0)        # e_entry, e_phoff
    struct.pack_into("<I", header, 32, section_offset)   # e_shoff
    struct.pack_into("<HHH", header, 46, 40, count, 0)   # shentsize, shnum, shstrndx
    return bytes(header) + bytes(table) + bytes(body)


class TestElf(unittest.TestCase):
    def test_sections_without_content_are_left_out(self):
        """BSS is zeroed by the startup code; flashing it wastes the flash."""
        elf = fake_elf([(0x3FC80000, None), (0x40380000, b"\x01\x02\x03\x04")])
        entry, segments = read_elf(elf)
        self.assertEqual(len(segments), 1)
        self.assertEqual(entry, 0x42010072)

    def test_contiguous_sections_merge_after_alignment(self):
        """A linker leaves one-to-three byte gaps between aligned sections.

        Treating those as separate segments costs a header each and, worse, can
        push the next flash-mapped segment over a 64 KiB boundary.
        """
        merged = merge_adjacent([Segment(0x42010020, b"a" * 9),
                                 Segment(0x4201002C, b"b" * 3)])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].length, 16)

    def test_something_that_is_not_an_elf_is_refused(self):
        with self.assertRaises(ImageError):
            read_elf(b"not an elf at all")


class TestImage(unittest.TestCase):
    def build(self):
        elf = fake_elf([
            (0x3C000020, b"\xaa" * 100),   # DROM: mapped from flash
            (0x40380000, b"\xbb" * 64),    # IRAM: copied by the loader
            (0x3FC80000, None),            # BSS: zeroed at startup, not flashed
            (0x42010020, b"\xcc" * 256),   # IROM: mapped from flash
        ])
        return build_image(elf, "esp32c3")

    def test_the_header_names_the_part(self):
        parsed = parse_image(self.build().data)
        self.assertEqual(parsed["chip_id"], 5)
        self.assertEqual(parsed["entry"], 0x42010072)

    def test_the_checksum_and_the_digest_both_verify(self):
        parsed = parse_image(self.build().data)
        self.assertTrue(parsed["checksum_ok"])
        self.assertTrue(parsed["digest_ok"])

    def test_flash_mapped_segments_land_on_a_page_boundary(self):
        """The MMU maps by 64 KiB page, so the offset and the address must agree.

        This is the rule that turns 400 bytes of code into a 75 KiB image, and
        the one whose absence produces a file that looks correct and does not
        boot.
        """
        image = self.build()
        offset = IMAGE_HEADER_LEN
        for segment in image.segments:
            data_at = offset + SEGMENT_HEADER_LEN
            if CHIPS["esp32c3"].is_flash_mapped(segment.address):
                self.assertEqual(
                    data_at % MMU_PAGE, segment.address % MMU_PAGE,
                    f"segment at 0x{segment.address:08x} is not page-aligned",
                )
            offset = data_at + segment.length

    def test_alignment_is_achieved_with_a_padding_segment(self):
        """The format has no padding field, so padding is a segment of its own."""
        image = self.build()
        self.assertTrue(any(s.address == 0 for s in image.segments))

    def test_the_checksum_byte_ends_a_sixteen_byte_block(self):
        image = self.build()
        self.assertEqual((len(image.data) - 32) % 16, 0)

    def test_the_digest_is_over_everything_before_it(self):
        image = self.build()
        self.assertEqual(
            hashlib.sha256(image.data[:-32]).digest(), image.data[-32:]
        )

    def test_the_digest_reported_is_the_one_a_device_would_compute(self):
        image = self.build()
        # MD5 because SPI_FLASH_MD5 answers in MD5: a checksum, not security.
        self.assertEqual(image.md5,
                         hashlib.md5(image.data, usedforsecurity=False).hexdigest())

    def test_output_is_deterministic(self):
        first, second = self.build(), self.build()
        self.assertEqual(first.data, second.data)

    def test_a_chip_this_cannot_build_for_is_refused(self):
        """esp32s2 is recognised by `identify_magic` and absent from `CHIPS`:
        nothing has been built or flashed for it here, so it is not offered."""
        with self.assertRaises(ImageError):
            build_image(fake_elf([(0x40380000, b"x" * 4)]), "esp32s2")


CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def example_firmware() -> tuple[Path, str]:
    """Builds the example document's firmware; returns its ELF and its chip.

    Built rather than committed: a 125 KiB binary in the repository would be a
    thing nobody can review, and it would go stale against the generator it is
    supposed to be checking.
    """
    import json

    from model_based.project import document_from_dict
    from model_based.verify import artifact, build_pipeline, build_root

    path = (Path(__file__).resolve().parents[1] / "src" / "model_based"
            / "example-system.json")
    document = document_from_dict(json.loads(path.read_text(encoding="utf-8")))
    report, image, _ = build_pipeline(document)
    if image is None:
        raise unittest.SkipTest(
            "the firmware did not build: "
            + "; ".join(s.detail for s in report.stages if not s.ok)[:200]
        )
    chip = document.device.chip_spec
    return artifact(build_root(document, document.device), "firmware"), chip.name


@unittest.skipIf(ESPFLASH is None, "espflash not on PATH")
@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestAgainstEspflash(unittest.TestCase):
    """The oracle: the same ELF through both implementations.

    Everything that decides the layout -- which sections are taken, how they
    are merged, their order, the 64 KiB alignment padding, the checksum and the
    digest -- is computed here independently and compared byte for byte. The
    three chip-revision bytes are the exception: espflash reads that policy out
    of the ELF's own metadata, which this does not parse, so they are read back
    from its output and fed in. That is not circular for the claim being made,
    which is about layout.

    Worth its runtime: it caught two layout bugs on a second chip that a single
    chip's comparison had passed over -- program headers instead of sections,
    and sections merged without aligning first.
    """

    @classmethod
    def setUpClass(cls):
        cls.elf_path, cls.chip = example_firmware()

    def espflash_image(self) -> bytes:
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "reference.bin"
            proc = subprocess.run(
                [ESPFLASH, "save-image", "--chip", self.chip,
                 str(self.elf_path), str(reference)],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return reference.read_bytes()

    def test_byte_for_byte(self):
        expected = self.espflash_image()
        # bytes 14, 15-16, 17-18 are min_rev, min_rev_full, max_rev_full
        min_rev = expected[14]
        min_full, max_full = struct.unpack_from("<HH", expected, 15)
        mine = build_image(
            self.elf_path.read_bytes(), self.chip,
            min_revision=min_rev, min_revision_full=min_full,
            max_revision_full=max_full,
        )
        self.assertEqual(len(mine.data), len(expected))
        self.assertEqual(mine.data, expected)

    def test_the_layout_is_ours_not_copied(self):
        """The segment table is computed, and must match without any hints."""
        expected = self.espflash_image()
        mine = build_image(self.elf_path.read_bytes(), self.chip)
        self.assertEqual(mine.data[1], expected[1], "segment count")
        offset = IMAGE_HEADER_LEN
        for index in range(expected[1]):
            mine_header = mine.data[offset:offset + SEGMENT_HEADER_LEN]
            their_header = expected[offset:offset + SEGMENT_HEADER_LEN]
            self.assertEqual(mine_header, their_header, f"segment {index} header")
            (length,) = struct.unpack_from("<I", their_header, 4)
            body = slice(offset + SEGMENT_HEADER_LEN,
                         offset + SEGMENT_HEADER_LEN + length)
            self.assertEqual(mine.data[body], expected[body], f"segment {index} data")
            offset = body.stop

    def test_the_defaults_differ_only_in_the_revision_policy(self):
        expected = self.espflash_image()
        permissive = build_image(self.elf_path.read_bytes(), self.chip).data
        differing = {i for i in range(len(permissive)) if permissive[i] != expected[i]}
        allowed = set(range(14, 19)) | set(range(len(expected) - 32, len(expected)))
        self.assertTrue(differing <= allowed, sorted(differing - allowed)[:8])


if __name__ == "__main__":
    unittest.main()
