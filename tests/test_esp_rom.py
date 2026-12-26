"""The ROM loader protocol, and the virtual device that answers it.

These tests are the reason the browser's flasher can be trusted before anyone
points it at a board: the same conversation runs here, byte for byte, against
an independent implementation of the same documented wire format.

What they do NOT establish is that a physical ESP32 accepts it. There was no
board in the environment this was written in, and no test can invent one.
"""

import hashlib
import struct
import unittest

from model_based.esp_rom import (
    CHECKSUM_SEED,
    SPI_ATTACH,
    FLASH_DATA,
    READ_REG,
    SLIP_END,
    SLIP_ESC,
    SPI_FLASH_MD5,
    SYNC,
    SYNC_PAYLOAD,
    SlipReader,
    VirtualDevice,
    checksum,
    flash_md5_request,
    flash_program,
    pack_request,
    parse_response,
    slip_encode,
)


def responses(device: VirtualDevice, packets) -> list:
    reader = SlipReader()
    out = []
    for packet in packets:
        out += [parse_response(p) for p in reader.feed(device.feed(packet))]
    return out


class TestSlip(unittest.TestCase):
    def test_the_delimiter_and_the_escape_are_escaped(self):
        """The two bytes that cannot appear raw are the two that frame it."""
        encoded = slip_encode(bytes([SLIP_END, SLIP_ESC, 0x42]))
        self.assertEqual(encoded[0], SLIP_END)
        self.assertEqual(encoded[-1], SLIP_END)
        self.assertNotIn(SLIP_END, encoded[1:-1])

    def test_round_trip_over_arbitrary_bytes(self):
        payload = bytes(range(256))
        self.assertEqual(SlipReader().feed(slip_encode(payload)), [payload])

    def test_a_packet_split_across_reads_still_arrives(self):
        """A serial port hands over whatever happened to be in the buffer."""
        encoded = slip_encode(b"hello world")
        reader = SlipReader()
        packets = []
        for index in range(0, len(encoded), 3):
            packets += reader.feed(encoded[index:index + 3])
        self.assertEqual(packets, [b"hello world"])

    def test_bytes_outside_a_frame_are_kept_as_noise(self):
        """On a real part that noise is the boot banner, and it explains failures."""
        reader = SlipReader()
        reader.feed(b"rst:0x1 (POWERON)" + slip_encode(b"x"))
        self.assertIn(b"POWERON", bytes(reader.noise))


class TestFraming(unittest.TestCase):
    def test_the_checksum_covers_payload_data_only(self):
        self.assertEqual(checksum(b""), CHECKSUM_SEED)
        self.assertEqual(checksum(b"\x01\x02"), CHECKSUM_SEED ^ 1 ^ 2)

    def test_a_request_carries_direction_command_and_length(self):
        packet = SlipReader().feed(pack_request(SYNC, SYNC_PAYLOAD))[0]
        direction, command, size, _value = struct.unpack_from("<BBHI", packet, 0)
        self.assertEqual((direction, command, size), (0x00, SYNC, len(SYNC_PAYLOAD)))


class TestVirtualDevice(unittest.TestCase):
    def test_it_identifies_itself_by_the_register_esptool_reads(self):
        device = VirtualDevice("esp32c3")
        result = responses(device, [
            pack_request(SYNC, SYNC_PAYLOAD),
            pack_request(READ_REG, struct.pack("<I", 0x40001000)),
        ])
        self.assertEqual(result[-1].value, device.magic)

    def test_a_written_image_reads_back_with_the_same_digest(self):
        """The check that makes a flash more than a hopeful upload."""
        device = VirtualDevice()
        image = bytes(range(256)) * 40
        result = responses(device, flash_program(image, 0x10000))
        self.assertTrue(all(r.ok for r in result))
        digest = responses(device, [flash_md5_request(0x10000, len(image))])[-1]
        self.assertEqual(digest.body.decode(),
                         hashlib.md5(image, usedforsecurity=False).hexdigest())

    def test_a_block_whose_checksum_is_wrong_is_refused(self):
        device = VirtualDevice()
        for packet in flash_program(b"x", 0)[:2]:   # attach, then begin
            device.feed(packet)
        corrupt = pack_request(
            FLASH_DATA, struct.pack("<IIII", 4, 0, 0, 0) + b"abcd", value=0
        )
        self.assertFalse(responses(device, [corrupt])[-1].ok)

    def test_flashing_leaves_it_in_the_loader(self):
        """A part that boots on the last block cannot be asked about the last block."""
        device = VirtualDevice()
        responses(device, flash_program(b"hello", 0x10000))
        self.assertFalse(device.booted)

    def test_a_reset_out_of_the_loader_boots_it(self):
        device = VirtualDevice()
        device.reset(into_bootloader=False)
        self.assertTrue(device.booted)
        # Once booted, bytes are the application's, not the loader's.
        self.assertEqual(device.feed(pack_request(SYNC, SYNC_PAYLOAD)), b"")

    def test_the_digest_notices_a_flash_that_did_not_take(self):
        device = VirtualDevice()
        image = b"\x01" * 2048
        responses(device, flash_program(image, 0x10000))
        # the digest below needs the attach that flash_program already sent
        device.flash[0x10000 + 7] ^= 0xFF          # one bit of one byte
        digest = responses(device, [flash_md5_request(0x10000, len(image))])[-1]
        self.assertNotEqual(digest.body.decode(),
                            hashlib.md5(image, usedforsecurity=False).hexdigest())

    def test_an_unknown_command_is_refused_rather_than_ignored(self):
        device = VirtualDevice()
        self.assertFalse(responses(device, [pack_request(0x7E)])[-1].ok)

    def test_flash_commands_are_ignored_until_spi_is_attached(self):
        """Silence, exactly as an ESP32-S3 does -- found on hardware.

        This device used to answer regardless, which made it easier to talk to
        than a real part and blessed a flasher that hung on first contact.
        """
        device = VirtualDevice()
        self.assertEqual(device.feed(flash_md5_request(0, 16)), b"")
        self.assertIn("(ignored: no SPI_ATTACH yet)", device.log)

    def test_the_md5_command_answers_as_the_rom_does(self):
        """Thirty-two hex characters from the ROM; sixteen raw bytes from the stub."""
        device = VirtualDevice()
        device.feed(pack_request(SPI_ATTACH, struct.pack("<II", 0, 0)))
        body = responses(device, [flash_md5_request(0, 16)])[-1].body
        self.assertEqual(len(body), 32)
        int(body, 16)  # raises if it is not hex


if __name__ == "__main__":
    unittest.main()
