"""The real-serial code path, exercised over a pseudo-terminal.

`SerialLink` is what will talk to an actual board, so it must not be the one
piece nothing runs before the board is plugged in. A pty is a real OS serial
device -- pyserial opens it, reads and writes it, and blocks on it -- so
everything except the physical layer and the DTR/RTS lines is exercised here.

What a pty cannot stand in for: modem control (it has no DTR or RTS), baud
rate, and the timing of a part that is still booting. Those are the parts the
report refuses to claim until a board answers.
"""

import hashlib
import os
import pty
import threading
import unittest

try:
    import serial  # noqa: F401

    HAS_PYSERIAL = True
except ImportError:  # pragma: no cover
    HAS_PYSERIAL = False

from model_based.esp_rom import FlashError, Flasher, VirtualDevice


class PtyDevice:
    """A virtual ESP32 on the far end of a pseudo-terminal."""

    def __init__(self, chip: str = "esp32c3", respond: bool = True) -> None:
        self.device = VirtualDevice(chip)
        #: A part that is running the application rather than its ROM loader
        #: reads the bytes and answers nothing. That is what a failed reset
        #: looks like from here, so it is worth being able to reproduce.
        self.respond = respond
        self.master, self.slave = pty.openpty()
        self.name = os.ttyname(self.slave)
        self.running = True
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        while self.running:
            try:
                data = os.read(self.master, 4096)
            except OSError:
                return
            if not data:
                return
            reply = self.device.feed(data) if self.respond else b""
            if reply:
                try:
                    os.write(self.master, reply)
                except OSError:
                    return

    def close(self) -> None:
        self.running = False
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


@unittest.skipIf(not HAS_PYSERIAL, "pyserial not installed")
class TestSerialLink(unittest.TestCase):
    def setUp(self):
        from model_based.esp_rom import SerialLink

        self.fake = PtyDevice()
        self.addCleanup(self.fake.close)
        self.link = SerialLink(self.fake.name, 115200)
        self.addCleanup(self.link.close)

    def test_the_flasher_talks_to_an_os_serial_device(self):
        flasher = Flasher(self.link)
        flasher.sync()
        self.assertEqual(flasher.chip_magic(), self.fake.device.magic)

    def test_an_image_written_over_a_port_reads_back_with_the_same_digest(self):
        flasher = Flasher(self.link)
        flasher.sync()
        flasher.attach_spi()
        image = bytes(range(256)) * 24
        flasher.write_image(image, 0x10000)
        self.assertEqual(
            flasher.flash_md5(0x10000, len(image)),
            hashlib.md5(image, usedforsecurity=False).hexdigest(),
        )

    def test_progress_is_reported_while_writing(self):
        flasher = Flasher(self.link)
        flasher.sync()
        flasher.attach_spi()
        seen: list[float] = []
        flasher.write_image(b"\x5a" * 40000, 0x10000, on_progress=seen.append)
        self.assertTrue(seen)
        self.assertEqual(seen[-1], 1.0)

    def test_a_port_with_no_modem_lines_is_recorded_rather_than_fatal(self):
        """A pty has no DTR or RTS, and neither does a bare UART header."""
        self.link.reset(into_bootloader=True)
        self.assertFalse(self.link.reset_supported)
        Flasher(self.link).sync()  # a part already in its loader answers anyway

    def test_a_device_that_says_nothing_is_reported_as_such(self):
        """The failure a board gives when it is not in its ROM loader."""
        quiet = PtyDevice(respond=False)   # the port is open and says nothing
        self.addCleanup(quiet.close)
        from model_based.esp_rom import SerialLink

        link = SerialLink(quiet.name, 115200)
        self.addCleanup(link.close)
        with self.assertRaises(FlashError) as caught:
            Flasher(link).sync(attempts=2)
        self.assertIn("never answered", str(caught.exception))

    def test_a_port_that_disappears_says_so_in_words(self):
        """An unplugged board should not surface as errno 5."""
        self.fake.close()
        with self.assertRaises(FlashError) as caught:
            Flasher(self.link).sync(attempts=1)
        self.assertIn("stopped responding", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
