"""The wasm deployment chain, end to end, on something executing instructions.

Every other test of this path checks a piece. `test_wasm_direct.py` proves the
emitted module is the model. `test_payload_loader.py` proves the protocol is
the protocol, against a host written in Python. `test_wasm_host.py` proves the
Rust compiles and that its loader sequences correctly against a `Vec`. None of
them runs the three together, and the interesting failures are exactly there:
a chunk written at the right offset by a host that erases the wrong sector, a
CRC over the wrong extent, a module that instantiates and then disagrees.

So this file deploys a real payload into an emulated STM32F407 running the
real host firmware, over the real loader, and then TALKS TO IT -- the same
last link `verify.py` exists to insist on. The comparison is byte-for-byte
against `sim --clock=stream`, not a digest of decoded telemetry, because two
implementations that framed the same values differently would pass the weaker
check and the whole point of a wire format is that they do not.

WHAT THIS CANNOT ANSWER, said here because a green run is otherwise easy to
over-read. Renode's flash is a `MappedMemory`. It accepts a write whatever the
flash controller's lock bits say, and it never asserts BSY. A host firmware
that forgot to unlock, forgot to erase, or wrote while the controller was busy
passes every case below and fails on a desk. Two things push back and neither
closes it: the Rust unit tests run the loader against a slot that refuses
writes to unerased bytes, and `HARDWARE.md` step 9c asks a person to do the
things an emulator structurally cannot. This file proves the protocol, the
container and the behaviour. It does not prove the programming sequence.

Determinism comes from the loader's stream clock, not from the emulator: the
frame delimiter fires every timer once, so the frames out are a function of
the bytes in. On a wall clock the number of timer frames between two of the
script's frames is a fact about how fast a machine happened to run, and a
comparison against that is not a test.
"""

import hashlib
import json
import os
import shutil
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODE = ROOT / "examples" / "sensor-node.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def _renode_missing() -> str:
    try:
        from model_based import renode
    except ImportError as exc:  # pragma: no cover - a partial checkout
        return f"this build has no Renode path: {exc}"
    return "" if renode.renode_binary() is not None else "renode not on PATH"


class WithAPartUnderRenode(unittest.TestCase):
    """One emulated part, booted once, shared by every case in the class.

    Booting Renode and building the host firmware are both slow and neither
    depends on the case, so they happen once. What must NOT be shared is the
    slot's contents: several cases below are about what a deploy does to a
    part that already holds a payload, so each one states the state it starts
    from rather than inheriting whatever ran before it.
    """

    @classmethod
    def setUpClass(cls):
        missing = _renode_missing()
        if missing:
            raise unittest.SkipTest(missing)
        if CARGO is None:
            raise unittest.SkipTest("cargo is not on PATH")

        from model_based import renode, wasm_host
        from model_based.project import document_from_dict

        try:
            cls.host = wasm_host.build_host("stm32f407vg")
        except Exception as exc:
            raise unittest.SkipTest(
                f"the host firmware was not built: {exc}") from None

        cls.document = document_from_dict(json.loads(NODE.read_text()))
        cls.binding = cls.document.device
        cls.emulation = renode.Renode.start(cls.host.elf)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "emulation", None) is not None:
            cls.emulation.stop()

    def loader(self):
        """A fresh loader over the running part's UART."""
        from model_based.payload_loader import LoaderLink, PayloadLoader

        link = LoaderLink(self.emulation.link())
        return link, PayloadLoader(link)

    def payload_for(self, document=None):
        """The module and the packed payload for a document."""
        from model_based.payload import pack_payload
        from model_based.wasm_emit import emit_module

        document = document if document is not None else self.document
        binding = document.device
        module = emit_module(document, binding)
        return module, pack_payload(document, binding, module)

    def retuned(self, factor: float):
        """The worked example with one parameter changed, so telemetry differs.

        A second deploy has to be a DIFFERENT model, or "the new payload took"
        is indistinguishable from "the old one is still running" -- which is
        the exact failure the case is written to catch.

        The parameter is found rather than named. Naming one couples this file
        to the example's block ids, and the first version of it looked for a
        parameter called `gain` when the example's `Gain` block calls its
        parameter `k` -- so the case skipped itself with a plausible-sounding
        reason and tested nothing. Taking the first non-zero scalar and moving
        it cannot miss in that way, and the assertion that the telemetry
        actually changed is what makes a bad choice fail loudly instead.
        """
        from model_based.project import document_from_dict

        raw = json.loads(NODE.read_text())
        for block in raw["blocks"]["blocks"]:
            for name, value in sorted(block.get("params", {}).items()):
                if isinstance(value, (int, float)) and value:
                    block["params"][name] = value * factor
                    return document_from_dict(raw)
        raise AssertionError(
            "no block in the worked example has a non-zero scalar parameter, "
            "so this case cannot build a second model that behaves "
            "differently; it would otherwise pass without testing anything")


@unittest.skipIf(_renode_missing(), _renode_missing() or "renode")
class TestAFreshPartSaysItHasNothing(WithAPartUnderRenode):

    def test_a_host_with_an_empty_slot_reports_no_payload(self):
        """Before anything else can mean anything, "empty" must be sayable.

        A slot whose first word is not `MBWP` is empty, and the magic is
        written LAST -- after the host has CRC'd what actually landed. So the
        empty answer is not a flag somebody remembered to clear; it is the
        absence of a word that is only ever written once the rest is known
        good. A host that reported `valid` here would be reporting on a slot
        it had never checked.
        """
        _link, loader = self.loader()
        hello = loader.hello()
        self.assertEqual("empty", hello.payload_status, hello.as_dict())
        self.assertEqual(0, hello.payload_crc32)
        self.assertEqual("0" * 64, hello.document_sha256)

    def test_the_part_names_itself_and_its_slot(self):
        """A host that cannot say what it is cannot be deployed to safely."""
        _link, loader = self.loader()
        hello = loader.hello()
        self.assertEqual("stm32f407vg", hello.chip)
        self.assertIsNotNone(hello.slot)
        self.assertEqual(self.host.slot.offset, hello.slot.offset)
        self.assertEqual(self.host.slot.size, hello.slot.size)


@unittest.skipIf(_renode_missing(), _renode_missing() or "renode")
class TestADeployedPayloadIsTheModel(WithAPartUnderRenode):

    def test_the_part_attests_the_bytes_it_holds(self):
        """The link `verify.py` exists to insist on, one layer up.

        A flashing tool that says "wrote 2,007 bytes, verified" has proved a
        transfer. This asks the part to hash the bytes IN ITS OWN FLASH, and
        compares that against the module the host packed -- so what is being
        claimed is about the part rather than about the host's memory of what
        it sent.
        """
        module, blob = self.payload_for()
        _link, loader = self.loader()
        attested = loader.deploy(blob, clock="stream")
        self.assertEqual(hashlib.sha256(module).hexdigest(),
                         attested.payload_sha256)

        from model_based.verify import document_digest
        self.assertEqual(document_digest(self.document),
                         attested.document_sha256,
                         "the part cannot name the document it is running")

    def test_its_telemetry_is_byte_identical_to_the_simulator(self):
        """The sharp check, and the reason this file is not a digest compare.

        `mbsys equivalence` digests DECODED telemetry, so two substrates that
        framed the same values differently would still agree. This compares
        the bytes: the payload's own COBS framing, executing in an interpreter
        on an emulated Cortex-M4, against the framing a native binary produced
        from the same document.
        """
        from model_based.verify import (
            artifact, build_pipeline, build_root, default_script, exchange,
        )

        _report, _image, _steps = build_pipeline(
            self.document, stop_after="build-host")
        simulator = artifact(build_root(self.document, self.binding), "sim")
        if not simulator.exists():
            self.skipTest("the host simulator was not built")

        _module, blob = self.payload_for()
        link, loader = self.loader()
        loader.deploy(blob, clock="stream")
        steps = default_script(self.document, self.binding)
        said = exchange(link, steps)

        import subprocess
        stream = b"".join(step.frame for step in steps)
        native = subprocess.run([str(simulator), "--clock=stream"], input=stream,
                                capture_output=True, timeout=120).stdout
        self.assertEqual(native, said,
                         "the payload on the part and the native simulator "
                         "produced different bytes from the same document")


@unittest.skipIf(_renode_missing(), _renode_missing() or "renode")
class TestRedeployingAndSurvivingIt(WithAPartUnderRenode):

    def test_a_second_payload_replaces_the_first_with_no_reboot(self):
        """The whole reason this deployment shape exists.

        The original path reflashes a whole image through a reset into the ROM
        loader. If a second deploy needed a reboot, this would be the same
        thing with extra steps.
        """
        from model_based.verify import default_script, exchange

        _first_module, first = self.payload_for()
        link, loader = self.loader()
        loader.deploy(first, clock="stream")
        before = exchange(link, default_script(self.document, self.binding))

        second_document = self.retuned(3.0)
        second_module, second = self.payload_for(second_document)
        attested = loader.deploy(second, clock="stream")
        self.assertEqual(hashlib.sha256(second_module).hexdigest(),
                         attested.payload_sha256)

        after = exchange(link, default_script(second_document,
                                              second_document.device))
        self.assertNotEqual(
            before, after,
            "the part said the same thing after a different model was "
            "deployed, so either the write did not take or the old instance "
            "is still the one running")

    def test_a_corrupt_payload_is_refused_and_never_runs(self):
        """Refused on the CRC, and the slot then reads EMPTY rather than bad.

        The plan this was written from said the previous payload would keep
        running. It does not, on this part, and the reason is architectural
        rather than a defect: the F407's slot is MEMORY-MAPPED, so the
        interpreter parses the module in place out of flash. BEGIN must erase
        sector 11 before it can write, and erasing it destroys the code the
        running instance is executing. There is one slot and no staging area,
        so "keep the old one" is not something the host can choose.

        `wasm_host`'s BEGIN says exactly this in one line -- `keep =
        !slot.memory_mapped()` -- and on the ESP32-C3, whose slot is outside
        the mapped window and is therefore read into RAM, `keep` is true and
        the old instance genuinely does survive a refused deploy. That half is
        covered against `VirtualHost` in `tests/test_payload_loader.py`; this
        file can only answer for the part it has.

        What must hold on BOTH is the safety property, and it is the one
        asserted here: a payload that failed its CRC is NEVER RUN. The magic
        word is written last, after the host has checked what actually landed,
        so a slot that failed mid-deploy is one whose first word was never
        written -- and it reads as `empty`, which is a true statement, rather
        than as `valid` over bytes nobody verified.
        """
        from model_based.payload_loader import LoaderError
        from model_based.verify import default_script, exchange

        _module, good = self.payload_for()
        link, loader = self.loader()
        loader.deploy(good, clock="stream")
        working = exchange(link, default_script(self.document, self.binding))
        self.assertTrue(working, "the baseline deploy said nothing")

        # Corrupt the module, not the header: a header the part refuses is a
        # different and easier case, and the interesting one is bytes that
        # arrive looking plausible and hash wrong.
        broken = bytearray(good)
        broken[-1] ^= 0xFF
        with self.assertRaises(LoaderError) as caught:
            loader.deploy(bytes(broken), clock="stream")
        self.assertIn("CRC", str(caught.exception).upper(),
                      f"refused for the wrong reason: {caught.exception}")

        hello = loader.hello()
        self.assertEqual(
            "empty", hello.payload_status,
            "after a refused deploy the slot must read as empty -- the magic "
            "is written last precisely so a half-written slot cannot claim to "
            "be valid")

        # And the part is genuinely not running it: the one thing that would
        # be unforgivable is a corrupt module executing.
        self.assertEqual(b"", exchange(link, default_script(
            self.document, self.binding)))

        # Recoverable, which is what stops the above being a brick.
        loader.deploy(good, clock="stream")
        self.assertEqual(
            working, exchange(link, default_script(self.document, self.binding)),
            "a part that refused a bad payload could not then be given a good "
            "one, which would make a failed deploy unrecoverable over the wire")

    def test_a_power_cycle_reloads_the_stored_payload(self):
        """`machine Reset` keeps flash, which is what makes this the real test.

        A payload that only survives while the host firmware is up is a
        payload that lives in RAM. This asserts the part comes back by itself,
        with nothing connected and no host involved.
        """
        from model_based.verify import default_script, exchange

        module, blob = self.payload_for()
        link, loader = self.loader()
        loader.deploy(blob, clock="stream")
        before = exchange(link, default_script(self.document, self.binding))

        self.emulation.reset()

        link, loader = self.loader()
        # `wait_until_ready`, not `hello(timeout=...)`, and the difference is
        # the point rather than a detail. This protocol has no retransmission,
        # so a HELLO written while the part is still booting is gone and no
        # amount of waiting will produce an answer to it. Measured here: one
        # HELLO with a 30 s timeout fails after a reset, and a re-sent HELLO
        # answers immediately.
        hello = loader.wait_until_ready()
        self.assertEqual("valid", hello.payload_status,
                         "the stored payload did not survive a reset")
        attested = loader.digest()
        self.assertEqual(hashlib.sha256(module).hexdigest(),
                         attested.payload_sha256)

        loader.set_clock("stream")
        after = exchange(link, default_script(self.document, self.binding))
        self.assertEqual(before, after,
                         "the part said something different after a power "
                         "cycle, from the same payload")


if __name__ == "__main__":
    unittest.main()
