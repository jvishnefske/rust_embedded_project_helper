"""Fuzz the ELF reader and the ESP-IDF image reader and builder.

Two halves, chosen by the first byte:

  * raw bytes to `read_elf` and `parse_image`, which may refuse with
    ImageError and nothing else;
  * a well-formed ELF built from the input, through `build_image` and back
    through `parse_image`: the image must read back with a good checksum and
    digest, the same entry point, every loaded byte, and every flash-mapped
    segment at an offset that agrees with its address modulo the 64 KiB MMU
    page -- the rule that, broken, gives an image that checks out and does
    not boot.
"""
import struct
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based.device import CHIPS
    from model_based.esp_image import (
        APP_DESCRIPTOR_MAGIC,
        IMAGE_HEADER_LEN,
        MMU_PAGE,
        SEGMENT_HEADER_LEN,
        ImageError,
        build_image,
        parse_image,
        read_elf,
    )

_CHIPS = sorted(CHIPS)
SHF_ALLOC = 0x2
SHT_PROGBITS = 1
SHT_NOBITS = 8


def raw(data: bytes) -> None:
    try:
        _entry, segments = read_elf(data)
    except ImageError:
        pass
    else:
        assert segments and all(s.address and s.data for s in segments)
    try:
        image = parse_image(data)
    except ImageError:
        return
    assert sum(s.length for s in image["segments"]) <= len(data)


def _elf(entry: int, sections: list[tuple[int, bytes | None]]) -> bytes:
    """A 32-bit little-endian ELF holding `sections` (None payload: BSS)."""
    count = len(sections) + 1
    data_at = 52 + 40 * count
    table = bytearray(40)
    body = bytearray()
    for address, payload in sections:
        if payload is None:
            table += struct.pack("<10I", 0, SHT_NOBITS, SHF_ALLOC, address, 0, 64, 0, 0, 4, 0)
            continue
        table += struct.pack("<10I", 0, SHT_PROGBITS, SHF_ALLOC, address,
                             data_at + len(body), len(payload), 0, 0, 4, 0)
        body += payload
    header = bytearray(52)
    header[0:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HHI", header, 16, 2, 94, 1)
    struct.pack_into("<I", header, 24, entry)
    struct.pack_into("<I", header, 32, 52)
    struct.pack_into("<HHH", header, 46, 40, count, 0)
    return bytes(header + table + body)


def built(data: bytes) -> None:
    if len(data) < 6:
        return
    chip = CHIPS[_CHIPS[data[0] % len(_CHIPS)]]
    (entry,) = struct.unpack_from("<I", data, 1)
    rest = data[5:]
    # Mostly RAM: a flash-mapped segment costs a 64 KiB page of padding,
    # which the checksum then walks byte by byte.
    ram = [(0x3FC80000, 0x3FCE0000), (0x40380000, 0x403E0000)]
    regions = [chip.drom, chip.irom, *ram, *ram, *ram]
    sections: list[tuple[int, bytes | None]] = []
    # Each section: region selector, 16-bit page offset, length; then payload.
    while len(rest) >= 4 and len(sections) < 8:
        low, high = regions[rest[0] % len(regions)]
        address = low + (struct.unpack_from("<H", rest, 1)[0] * 4) % max(high - low, 4)
        length = rest[3] % 64
        payload = rest[4:4 + length]
        rest = rest[4 + length:]
        sections.append((address, None if rest[:1] == b"\x00" else payload))
    elf = _elf(entry, sections)
    try:
        image = build_image(elf, chip)
    except ImageError:
        assert not any(p for _a, p in sections if p), sections
        return
    back = parse_image(image.data)
    assert back["checksum_ok"] and back["digest_ok"], back
    assert back["entry"] == entry
    assert back["chip_id"] == chip.chip_id
    offset = IMAGE_HEADER_LEN
    loaded = bytearray()
    for segment in back["segments"]:
        data_at = offset + SEGMENT_HEADER_LEN
        if chip.is_flash_mapped(segment.address):
            assert data_at % MMU_PAGE == segment.address % MMU_PAGE, (
                hex(segment.address), data_at)
        if segment.address:
            loaded += segment.data
        offset = data_at + segment.length
    if loaded[:4] == struct.pack("<I", APP_DESCRIPTOR_MAGIC):
        return  # the builder stamped the ELF's hash into this one, by design
    for _address, payload in sections:
        if payload:
            assert payload in loaded, (payload, sections)


def TestOneInput(data: bytes) -> None:
    if not data:
        return
    if data[0] & 1:
        raw(data[1:])
    else:
        built(data[1:])


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
