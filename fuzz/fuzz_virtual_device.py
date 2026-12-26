"""Fuzz the virtual ESP32 ROM loader with request streams.

One device is reused across inputs, as a long-running editor session reuses
it, and reset between them. The input is a list of requests (command, value,
payload) sent as SLIP frames, cut into reads at fuzzer-chosen points.

Oracles:
  * `feed` never raises;
  * the flash stays exactly 4 MiB -- before the fix a FLASH_BEGIN or a
    FLASH_DATA past the end grew it, on request, to whatever was asked for;
  * every byte it sends back is a well-formed response to the command it
    answers;
  * after FLASH_BEGIN + FLASH_DATA inside the flash, SPI_FLASH_MD5 reports
    the MD5 of exactly what was written.
"""
import hashlib
import struct
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based.esp_rom import (
        FLASH_BEGIN,
        FLASH_DATA,
        FLASH_END,
        SPI_ATTACH,
        SPI_FLASH_MD5,
        SlipReader,
        VirtualDevice,
        checksum,
        flash_begin_payload,
        flash_md5_request,
        pack_request,
        parse_response,
    )

FLASH_BYTES = 0x400000
DEVICE = VirtualDevice()
COMMANDS = (0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0D,
            0x0F, 0x13, 0xD0, 0x42)


def _requests(data: bytes) -> list[bytes]:
    out = []
    at = 0
    while at + 3 <= len(data) and len(out) < 16:
        command = COMMANDS[data[at] % len(COMMANDS)]
        value = data[at + 1]
        length = data[at + 2] % 48
        payload = data[at + 3:at + 3 + length]
        at += 3 + length
        out.append(pack_request(command, payload, value))
    return out


def _talk(device: VirtualDevice, stream: bytes, cut: int) -> list:
    reader = SlipReader()
    replies = []
    step = 1 + cut % 31
    for at in range(0, len(stream), step):
        replies += reader.feed(device.feed(stream[at:at + step]))
    assert not reader.noise, reader.noise
    return [parse_response(packet) for packet in replies]


def TestOneInput(data: bytes) -> None:
    if not data:
        return
    DEVICE.reset()
    requests = _requests(data[1:])
    for response in _talk(DEVICE, b"".join(requests), data[0]):
        assert response.command in COMMANDS, response
    assert len(DEVICE.flash) == FLASH_BYTES, len(DEVICE.flash)

    # A write inside the flash must read back.
    DEVICE.reset()
    body = data[1:65] or b"\x00"
    offset = (int.from_bytes(data[1:4].ljust(3, b"\x00"), "little") * 4) % (
        FLASH_BYTES - len(body))
    script = [
        pack_request(SPI_ATTACH, bytes(8)),
        pack_request(FLASH_BEGIN, flash_begin_payload(len(body), 1, 0x400, offset)),
        pack_request(FLASH_DATA, struct.pack("<IIII", len(body), 0, 0, 0) + body,
                     checksum(body)),
        pack_request(FLASH_END, struct.pack("<I", 1)),
        flash_md5_request(offset, len(body)),
    ]
    responses = _talk(DEVICE, b"".join(script), data[0])
    assert [r.command for r in responses] == [
        SPI_ATTACH, FLASH_BEGIN, FLASH_DATA, FLASH_END, SPI_FLASH_MD5], responses
    assert all(r.ok for r in responses), responses
    # SPI_FLASH_MD5 is MD5 by the ROM protocol's definition: a transfer
    # checksum, not a security control.
    expected = hashlib.md5(body, usedforsecurity=False).hexdigest().encode()
    assert responses[-1].body == expected, responses[-1]
    assert len(DEVICE.flash) == FLASH_BYTES


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
