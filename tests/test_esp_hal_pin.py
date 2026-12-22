"""The esp-hal requirement the firmware manifest asks for.

esp-hal 1.1 through 1.2.2 switch the ESP32-S3's `__pre_init` into `.rwtext`
in a `global_asm!` item of its own, and rustc does not emit separate
`global_asm!` items in source order. With the esp toolchain's rustc 1.100 the
reset path's literals then land in `.literal` -- flash, above IRAM -- and the
link fails: "dangerous relocation: l32r: literal placed after use". 1.2.3 is
the first release that keeps the section switch and the literals together.

Only the browser end-to-end job has the Xtensa toolchain to build that image,
and it runs on main, not on pull requests. These tests catch a manifest that
would admit a broken release, on every run, without a chip toolchain.
"""

import json
import re
import unittest
from pathlib import Path

from model_based.esp32 import firmware_sources
from model_based.project import document_from_dict

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"


def _crate(chip: str, interface: str) -> dict:
    raw = json.loads(NODE.read_text(encoding="utf-8"))
    raw["device"]["chip"] = chip
    raw["device"]["interface"] = interface
    raw["device"].setdefault("baud", 115200)
    document = document_from_dict(raw)
    return firmware_sources(document, document.device)


def _version(text: str) -> tuple[int, ...]:
    parts = [int(p) for p in text.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def _tilde_admits(requirement: str, candidate: str) -> bool:
    """Cargo's `~` requirement: `~X.Y.Z` is `>=X.Y.Z, <X.(Y+1).0`."""
    assert requirement.startswith("~"), requirement
    floor = _version(requirement[1:])
    have = _version(candidate)
    return have >= floor and have[:2] == floor[:2]


def _requirement(manifest: str, crate: str) -> str:
    match = re.search(rf'^{re.escape(crate)} = \{{ version = "([^"]+)"', manifest, re.M)
    assert match, f"{crate} is not in the manifest"
    return match.group(1)


class TestTheManifestAdmitsNoBrokenEspHal(unittest.TestCase):
    def setUp(self):
        self.manifest = _crate("esp32s3", "usb-serial-jtag")["Cargo.toml"]
        self.hal = _requirement(self.manifest, "esp-hal")

    def test_it_is_a_tilde_requirement(self):
        self.assertTrue(self.hal.startswith("~"), self.hal)

    def test_the_releases_that_cannot_link_an_esp32s3_image_are_excluded(self):
        for broken in ("1.1.0", "1.1.2", "1.2.0", "1.2.1", "1.2.2"):
            with self.subTest(broken=broken):
                self.assertFalse(_tilde_admits(self.hal, broken))

    def test_the_first_fixed_release_is_admitted(self):
        self.assertTrue(_tilde_admits(self.hal, "1.2.3"))

    def test_the_bootloader_crate_is_the_one_built_against_that_hal(self):
        """esp-bootloader-esp-idf 0.6 depends on esp-hal ~1.2; 0.5 pins ~1.1
        and cannot be resolved alongside the requirement above."""
        bootloader = _requirement(self.manifest, "esp-bootloader-esp-idf")
        self.assertTrue(_tilde_admits(bootloader, "0.6.0"), bootloader)


class TestTheFirmwareUsesThatHalsModuleLayout(unittest.TestCase):
    def test_usb_serial_jtag_comes_from_the_usb_module(self):
        """esp-hal 1.2 moved the driver under `esp_hal::usb`."""
        for chip in ("esp32s3", "esp32c3", "esp32c6", "esp32h2"):
            with self.subTest(chip=chip):
                firmware = _crate(chip, "usb-serial-jtag")["src/bin/firmware.rs"]
                self.assertIn("use esp_hal::usb::usb_serial_jtag::UsbSerialJtag;", firmware)
                self.assertNotIn("esp_hal::usb_serial_jtag", firmware)


if __name__ == "__main__":
    unittest.main()
