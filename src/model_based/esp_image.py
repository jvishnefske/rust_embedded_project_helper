"""ELF to ESP-IDF application image.

Flashing is the last step of the chain, and it is the one where a mistake is
invisible: a wrong image is bytes the bootloader rejects at 3am on a device
that no longer answers. So the format is implemented here rather than shelled
out to, and the implementation is checked against `espflash`'s output on a real
ELF -- structure, ordering, alignment, checksum and digest all byte-for-byte.

The one part that is not arithmetic is the SIXTY-FOUR KILOBYTE ALIGNMENT. A
segment that the MMU maps from flash (the code and constants that execute in
place) must sit at a flash offset congruent to its virtual address modulo
64 KiB, because the mapping is by page. The image format has no padding field,
so alignment is achieved by inserting a whole PADDING SEGMENT, addressed to
zero, whose only job is to take up the difference. That is why an image with
11 KiB of code is 75 KiB on flash, and why an implementation that forgets it
produces a file that looks right and does not boot.

Layout::

    header (24 bytes)
    for each segment: load address (4), length (4), data
    padding to a 16-byte boundary
    checksum (1 byte, XOR of all segment data, seeded 0xEF)
    sha256 of everything above (32 bytes)
"""

from __future__ import annotations

import functools
import hashlib
import operator
import struct
from dataclasses import dataclass

from model_based.device import CHIPS, Chip

ESP_MAGIC = 0xE9
#: Marks the ESP-IDF application descriptor, which the bootloader expects at
#: the very start of the first flash-mapped segment.
APP_DESCRIPTOR_MAGIC = 0xABCD5432
#: Where the descriptor carries the hash of the ELF it was built from.
APP_DESCRIPTOR_SHA256 = 144
CHECKSUM_SEED = 0xEF
SEGMENT_HEADER_LEN = 8
IMAGE_HEADER_LEN = 24
#: The MMU maps flash in 64 KiB pages, so a mapped segment's offset and its
#: address must agree modulo this.
MMU_PAGE = 0x10000
WP_PIN_DISABLED = 0xEE

FLASH_MODES = {"qio": 0, "qout": 1, "dio": 2, "dout": 3}
FLASH_SIZES = {"1MB": 0, "2MB": 1, "4MB": 2, "8MB": 3, "16MB": 4, "32MB": 5}
FLASH_FREQUENCIES = {"40m": 0, "26m": 1, "20m": 2, "80m": 0xF}


#: The fixed sizes of a 32-bit ELF's file header and of one section header.
ELF32_HEADER_LEN = 52
ELF32_SECTION_HEADER_LEN = 40


class ImageError(ValueError):
    """Raised for an ELF this cannot turn into an image."""


@dataclass(frozen=True, slots=True)
class Segment:
    address: int
    data: bytes

    @property
    def length(self) -> int:
        return len(self.data)


@dataclass(frozen=True, slots=True)
class Image:
    chip: str
    entry: int
    segments: tuple[Segment, ...]
    data: bytes

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def md5(self) -> str:
        """What the ROM loader reports back after a write, so it is the digest
        a flash is actually verified against.

        MD5 because the ROM's SPI_FLASH_MD5 command answers in MD5 and nothing
        else: this is a transfer checksum compared with the part's own, not a
        security control. The image's integrity digest is the SHA-256 above
        (and the one appended to the image itself)."""
        return hashlib.md5(self.data, usedforsecurity=False).hexdigest()

    def summary(self) -> dict:
        return {
            "chip": self.chip,
            "entry": f"0x{self.entry:08x}",
            "size": len(self.data),
            "sha256": self.sha256,
            "md5": self.md5,
            "segments": [
                {"address": f"0x{s.address:08x}", "length": s.length,
                 "padding": s.address == 0}
                for s in self.segments
            ],
        }


def read_elf(blob: bytes) -> tuple[int, list[Segment]]:
    """The entry point and every allocated section that has content.

    SECTIONS, not program headers -- which is what esptool does, and the
    difference is not academic. On an ESP32-S3 the same SRAM is addressable
    twice, once as DRAM at 0x3FC88000 and once as IRAM at 0x40378000, and the
    linker emits a single `PT_LOAD` covering both views. Reading program
    headers therefore writes those bytes to flash twice and puts the second
    copy at an address that is really the first one; reading sections gives
    each region once, at the address it is actually used from.

    A section with no content (`SHT_NOBITS`, which is BSS) is skipped: the
    startup code zeroes it, and flashing tens of kilobytes of zeroes for it
    would be pure waste.
    """
    if blob[:4] != b"\x7fELF":
        raise ImageError("not an ELF file")
    if len(blob) < ELF32_HEADER_LEN:
        raise ImageError("truncated: shorter than a 32-bit ELF header")
    if blob[4] != 1:
        raise ImageError("expected a 32-bit ELF; the ESP32 parts are 32-bit")
    if blob[5] != 1:
        raise ImageError("expected a little-endian ELF")

    (entry,) = struct.unpack_from("<I", blob, 24)
    (section_offset,) = struct.unpack_from("<I", blob, 32)
    entry_size, count = struct.unpack_from("<HH", blob, 46)

    SHF_ALLOC = 0x2
    SHT_NOBITS = 8

    if count and entry_size < ELF32_SECTION_HEADER_LEN:
        raise ImageError(
            f"section headers of {entry_size} bytes; a 32-bit ELF's are "
            f"{ELF32_SECTION_HEADER_LEN}"
        )
    if section_offset + count * entry_size > len(blob):
        raise ImageError("truncated: the section header table runs past the end")

    segments: list[Segment] = []
    for index in range(count):
        base = section_offset + index * entry_size
        (_name, sh_type, flags, address, offset, size) = struct.unpack_from(
            "<IIIIII", blob, base
        )
        if not (flags & SHF_ALLOC) or sh_type == SHT_NOBITS or size == 0:
            continue
        if address == 0:
            continue  # allocated but unplaced; nothing to load it to
        if offset + size > len(blob):
            # Slicing would quietly flash a short segment -- an image that
            # builds, checksums and boots into whatever follows it.
            raise ImageError(
                f"truncated: section {index} runs past the end of the file"
            )
        segments.append(Segment(address, blob[offset:offset + size]))
    if not segments:
        raise ImageError("the ELF has no allocated sections with content")
    return entry, segments


def merge_adjacent(segments: list[Segment]) -> list[Segment]:
    """Joins segments that are exactly contiguous in memory.

    A linker routinely emits `.rodata` and `.text` as separate program headers
    that abut, and an image that keeps them separate is not wrong so much as
    wasteful: every extra segment costs eight bytes of header and, worse, can
    push the next flash-mapped segment onto the far side of a 64 KiB boundary
    and cost a whole page of padding. That is not hypothetical -- it made an
    ESP32-S3 image 143 KiB where espflash produced 78 KiB, and it is invisible
    until you compare the two.

    Each segment is padded to a four-byte boundary BEFORE contiguity is
    tested, because the linker aligns sections and leaves gaps of one to three
    bytes between them. Testing raw lengths finds those neighbours "not quite
    adjacent" and emits them separately -- which on this ESP32-S3 image turned
    two three-byte sections into two extra segments and, through the alignment
    rule, two extra 64 KiB pages of padding.

    Assumes the input is sorted by address.
    """
    merged: list[Segment] = []
    for segment in segments:
        data = segment.data
        if len(data) % 4:
            data += b"\x00" * (4 - len(data) % 4)
        if merged and merged[-1].address + merged[-1].length == segment.address:
            previous = merged.pop()
            merged.append(Segment(previous.address, previous.data + data))
        else:
            merged.append(Segment(segment.address, data))
    return merged


def _stamp_elf_hash(segments: list[Segment], elf: bytes) -> list[Segment]:
    """Writes the ELF's own hash into the application descriptor.

    The descriptor reserves thirty-two bytes for it and the linker leaves them
    zero, because at link time the file being hashed does not exist yet. The
    image builder is the first thing that can fill them in, and esptool and
    espflash both do.

    The bootloader does not check it -- an image with zeroes there boots
    perfectly well. It is for afterwards: `esp_app_get_description()` reports
    it, so a part in the field can be asked which build it is running, and the
    answer ties back to an ELF rather than to a version string somebody
    remembered to bump.
    """
    if not segments:
        return segments
    first = segments[0]
    if len(first.data) < APP_DESCRIPTOR_SHA256 + 32:
        return segments
    (magic,) = struct.unpack_from("<I", first.data, 0)
    if magic != APP_DESCRIPTOR_MAGIC:
        return segments
    patched = bytearray(first.data)
    patched[APP_DESCRIPTOR_SHA256:APP_DESCRIPTOR_SHA256 + 32] = hashlib.sha256(elf).digest()
    return [Segment(first.address, bytes(patched)), *segments[1:]]


def _xor_bytes(data: bytes, seed: int) -> int:
    """`seed` XORed with every byte of `data` -- the image checksum's step.

    In C, through `reduce`, rather than a Python loop: a flash-mapped segment
    brings up to 64 KiB of padding with it, and the loop was most of the time
    it took to build or read an image.
    """
    return functools.reduce(operator.xor, data, seed)


def _padding_for(offset: int, address: int) -> int:
    """Bytes of padding SEGMENT needed before a flash-mapped segment.

    Follows esptool's rule exactly, including the case that makes it look
    strange: when the gap is smaller than a segment header, there is no way to
    express it, so a whole extra 64 KiB page is spent instead.
    """
    align_past = (address % MMU_PAGE) - SEGMENT_HEADER_LEN
    pad = (MMU_PAGE - (offset % MMU_PAGE)) + align_past
    if pad in (0, MMU_PAGE):
        return 0
    if pad > SEGMENT_HEADER_LEN:
        return pad - SEGMENT_HEADER_LEN
    return pad + MMU_PAGE - SEGMENT_HEADER_LEN


def build_image(
    elf: bytes,
    chip: str | Chip = "esp32c3",
    *,
    flash_mode: str = "dio",
    flash_size: str = "4MB",
    flash_frequency: str = "40m",
    min_revision: int = 0,
    min_revision_full: int = 0,
    max_revision_full: int = 0xFFFF,
) -> Image:
    """Builds a flashable application image from a linked ELF."""
    spec = chip if isinstance(chip, Chip) else CHIPS.get(chip)
    if spec is None:
        raise ImageError(f"unknown chip {chip!r}; known: {', '.join(sorted(CHIPS))}")
    for name, table, value in (
        ("flash mode", FLASH_MODES, flash_mode),
        ("flash size", FLASH_SIZES, flash_size),
        ("flash frequency", FLASH_FREQUENCIES, flash_frequency),
    ):
        if value not in table:
            raise ImageError(
                f"unknown {name} {value!r}; known: {', '.join(table)}"
            )

    entry, loaded = read_elf(elf)
    # Ascending load address puts DROM, then RAM, then IROM -- which is the
    # order the bootloader expects and the order espflash emits.
    loaded.sort(key=lambda s: s.address)
    loaded = merge_adjacent(loaded)

    loaded = _stamp_elf_hash(loaded, elf)

    placed: list[Segment] = []
    offset = IMAGE_HEADER_LEN
    for segment in loaded:
        if spec.is_flash_mapped(segment.address):
            pad = _padding_for(offset, segment.address)
            if pad:
                placed.append(Segment(0, b"\x00" * pad))
                offset += SEGMENT_HEADER_LEN + pad
        # Segment data is padded to a four-byte boundary; the loader copies
        # words, not bytes.
        data = segment.data
        if len(data) % 4:
            data += b"\x00" * (4 - len(data) % 4)
        placed.append(Segment(segment.address, data))
        offset += SEGMENT_HEADER_LEN + len(data)

    header = struct.pack(
        "<BBBBIBBBBHBHH4sB",
        ESP_MAGIC,
        len(placed),
        FLASH_MODES[flash_mode],
        (FLASH_SIZES[flash_size] << 4) | FLASH_FREQUENCIES[flash_frequency],
        entry,
        WP_PIN_DISABLED,
        0, 0, 0,                      # SPI pin drive strengths: leave as reset
        spec.chip_id,
        min_revision,
        min_revision_full,
        max_revision_full,
        b"\x00\x00\x00\x00",
        1,                            # a digest follows the image
    )
    assert len(header) == IMAGE_HEADER_LEN

    out = bytearray(header)
    checksum = CHECKSUM_SEED
    for segment in placed:
        out += struct.pack("<II", segment.address, segment.length)
        out += segment.data
        checksum = _xor_bytes(segment.data, checksum)

    # The checksum byte is the last byte of a 16-byte block, so the image up to
    # and including it is a whole number of blocks.
    out += b"\x00" * (15 - (len(out) % 16))
    out.append(checksum)
    out += hashlib.sha256(bytes(out)).digest()

    return Image(spec.name, entry, tuple(placed), bytes(out))


def parse_image(blob: bytes) -> dict:
    """Reads an image back. Used to check what was built, and what was flashed."""
    if not blob or blob[0] != ESP_MAGIC:
        raise ImageError("not an ESP-IDF image: wrong magic byte")
    if len(blob) < IMAGE_HEADER_LEN:
        raise ImageError("truncated: shorter than an image header")
    (magic, count, flash_mode, flash_config, entry, wp, _d0, _d1, _d2,
     chip_id, min_rev, min_full, max_full, _reserved, digest) = struct.unpack_from(
        "<BBBBIBBBBHBHH4sB", blob, 0
    )
    offset = IMAGE_HEADER_LEN
    segments = []
    checksum = CHECKSUM_SEED
    for _ in range(count):
        if offset + SEGMENT_HEADER_LEN > len(blob):
            raise ImageError("truncated: a segment header runs past the end of the image")
        address, length = struct.unpack_from("<II", blob, offset)
        offset += SEGMENT_HEADER_LEN
        data = blob[offset:offset + length]
        if len(data) != length:
            raise ImageError("truncated: a segment runs past the end of the image")
        checksum = _xor_bytes(data, checksum)
        segments.append(Segment(address, data))
        offset += length

    tail = len(blob) - 32 if digest else len(blob)
    if tail <= offset:
        # The checksum byte follows the last segment and the digest follows
        # it. Without this, a short image read its "checksum" out of segment
        # data or, given a digest flag, out of the header.
        raise ImageError("truncated: no checksum after the last segment")
    stored_checksum = blob[tail - 1]
    result = {
        "magic": magic,
        "chip_id": chip_id,
        "entry": entry,
        "flash_mode": flash_mode,
        "flash_config": flash_config,
        "wp_pin": wp,
        "min_revision": min_rev,
        "min_revision_full": min_full,
        "max_revision_full": max_full,
        "segments": segments,
        "checksum": stored_checksum,
        "checksum_ok": stored_checksum == checksum,
        "has_digest": bool(digest),
    }
    if digest:
        result["digest_ok"] = hashlib.sha256(blob[:-32]).digest() == blob[-32:]
    return result
