"""One document, several realisations, compared to each other.

Two things are worth being careful about in a test like this, and both are
about not fooling yourself.

The first is that pairwise agreement is IMPLIED by the per-substrate checks: if
each realisation matches the oracle, they match each other. So these tests do
not claim to add a guarantee. They claim provenance -- one document digest,
several named realisations -- and they check the machinery that produces it.

The second is vacuity. Every substrate here is optional, so a matrix can go
green having run nothing. That case is asserted against explicitly, because a
suite that passes while checking nothing is worse than one that fails.
"""

import json
import os
import shutil
import unittest
import unittest.mock
from pathlib import Path

from model_based.equivalence import (
    SUBSTRATES,
    Equivalence,
    Observation,
    canonical_frames,
    equivalence,
    observe_oracle,
)
from model_based.project import document_from_dict

MESH = Path(__file__).resolve().parents[1] / "src" / "model_based" / "example-mesh.json"
#: The worked example: a block graph, a machine and a device binding, which
#: is what a host simulator is built from.
EXAMPLE = (Path(__file__).resolve().parents[1] / "src" / "model_based"
           / "example-system.json")
CARGO = os.environ.get("CARGO") or shutil.which("cargo")
#: The slow realisations run only when asked for: a board, a cluster and a
#: browser between them take minutes, and this suite runs on machines with none.
#:
#: `TestEverySubstrate` below asserts that EVERY name in `SUBSTRATES` actually
#: ran, so setting this demands one more thing each time a substrate is added.
#: The full list, as of `wasm`: cargo, the chip toolchain, a board on
#: `MBSE_PORT`, a cluster with namespace `MBSE_NAMESPACE`, Playwright with a
#: browser, `wasmtime` (`pip install -e '.[wasm]'`) and
#: `rustup target add wasm32-unknown-unknown`. Missing any one of them is a red
#: suite rather than a skip, which is the point -- and is only fair if the list
#: is written down somewhere.
FULL = os.environ.get("MBSE_SUBSTRATES") == "all"


def example():
    return document_from_dict(json.loads(MESH.read_text(encoding="utf-8")))


class TestCanonicalForm(unittest.TestCase):
    """A transport may change how a value is spelled, not what it is."""

    def test_a_float_that_came_back_as_an_integer_is_restored(self):
        """JavaScript has one number type, so `0.0` returns from a browser as
        `0`. The model says `pos` is an f32; the model is right."""
        document = example()
        raw = [{"pos": 0, "current_ma": 0, "state": 1, "seq": 0}]
        canonical = canonical_frames(document, raw)
        self.assertIsInstance(canonical[0]["pos"], float)
        self.assertIsInstance(canonical[0]["state"], int)

    def test_normalising_makes_the_digests_agree(self):
        """The failure this was written for: values that compare equal in
        Python (`0 == 0.0`) and produce different digests."""
        document = example()
        a = Observation("a", canonical_frames(document, [{"pos": 0, "state": 1}]))
        b = Observation("b", canonical_frames(document, [{"pos": 0.0, "state": 1}]))
        self.assertEqual(a.digest, b.digest)

    def test_an_unnormalised_pair_would_have_differed(self):
        """Guards the guard: if this ever stops being true, the test above is
        no longer testing anything."""
        a = Observation("a", [{"pos": 0}])
        b = Observation("b", [{"pos": 0.0}])
        self.assertNotEqual(a.digest, b.digest)


class TestVacuity(unittest.TestCase):
    def test_one_realisation_is_not_agreement(self):
        result = Equivalence("d", [Observation("oracle", [{"pos": 1.0}])])
        self.assertTrue(result.vacuous)

    def test_skipped_and_failed_realisations_do_not_count(self):
        result = Equivalence("d", [
            Observation("oracle", [{"pos": 1.0}]),
            Observation("mcu", skipped="no board"),
            Observation("mesh", error="RuntimeError: no cluster"),
        ])
        self.assertTrue(result.vacuous)
        self.assertEqual([o.substrate for o in result.ran], ["oracle"])

    def test_two_agreeing_realisations_are_agreement(self):
        frames = [{"pos": 1.0}]
        result = Equivalence("d", [Observation("oracle", frames),
                                   Observation("host", list(frames))])
        self.assertFalse(result.vacuous)
        self.assertTrue(result.agree)

    def test_a_disagreement_names_the_odd_one_out(self):
        result = Equivalence("d", [
            Observation("oracle", [{"pos": 1.0}]),
            Observation("host", [{"pos": 1.0}]),
            Observation("mcu", [{"pos": 2.0}]),
        ])
        self.assertFalse(result.agree)
        self.assertEqual([s for s, _ in result.disagreements()], ["mcu"])

    def test_the_table_says_why_a_row_is_absent(self):
        result = Equivalence("d", [
            Observation("oracle", [{"pos": 1.0}]),
            Observation("mcu", skipped="no device at /dev/ttyACM0"),
        ])
        self.assertIn("no device at /dev/ttyACM0", result.table())


class TestOracle(unittest.TestCase):
    def test_the_oracle_always_answers(self):
        """It needs nothing installed; it is the model being read."""
        observation = observe_oracle(example())
        self.assertTrue(observation.ran, observation.error or observation.skipped)
        self.assertTrue(observation.frames)


@unittest.skipIf(CARGO is None, "cargo not on PATH")
class TestCheapSubstrates(unittest.TestCase):
    """The two that need only a compiler."""

    @classmethod
    def setUpClass(cls):
        cls.result = equivalence(example(), substrates=("oracle", "host"))

    def test_they_ran(self):
        if any(o.skipped for o in self.result.observations):
            raise unittest.SkipTest(
                "; ".join(o.skipped for o in self.result.observations if o.skipped)
            )
        self.assertFalse(self.result.vacuous)

    def test_the_generated_binary_agrees_with_the_model(self):
        if self.result.vacuous:
            raise unittest.SkipTest("the host simulator did not run here")
        self.assertTrue(self.result.agree, self.result.table())

    def test_the_report_carries_the_document_it_was_built_from(self):
        from model_based.verify import document_digest

        self.assertEqual(self.result.document_sha256, document_digest(example()))


@unittest.skipIf(not FULL, "set MBSE_SUBSTRATES=all with a board, cluster and browser")
class TestEverySubstrate(unittest.TestCase):
    """The whole matrix. Minutes, and needs hardware; opt-in on purpose."""

    @classmethod
    def setUpClass(cls):
        cls.result = equivalence(
            example(), port=os.environ.get("MBSE_PORT", "/dev/ttyACM0"),
            namespace=os.environ.get("MBSE_NAMESPACE", "mbse"),
        )

    def test_more_than_one_realisation_answered(self):
        self.assertFalse(self.result.vacuous, self.result.table())

    def test_every_realisation_that_answered_agrees(self):
        self.assertTrue(self.result.agree, self.result.table())

    def test_the_substrates_asked_for_actually_ran(self):
        ran = {o.substrate for o in self.result.ran}
        self.assertEqual(ran, set(SUBSTRATES), self.result.table())


if __name__ == "__main__":
    unittest.main()


class TestTheHostDoesNotNeedTheChipToolchain(unittest.TestCase):
    """The first ninety seconds of somebody's evaluation.

    `mbsys demo` leads with the comparison across realisations -- the one
    thing the README says nobody else does. `observe_host` runs the HOST
    simulator, a native binary that builds in about three seconds on stock
    rustup, and it used to skip when the CHIP IMAGE was missing. Those are two
    different binaries and the host one needs nothing from the other.

    The effect: anybody without the target's toolchain -- for an Xtensa part,
    anybody who has not run `espup install`, which is the median evaluator --
    watched it build for half a minute and then print NOT COMPARED. The claim
    the project leads with failed on first contact, and the skip text did not
    even name the missing toolchain.

    This machine has the toolchain, so the bug is invisible here. The test
    takes it away.
    """

    def setUp(self):
        self.document = document_from_dict(
            json.loads(EXAMPLE.read_text(encoding="utf-8")))

    def test_the_host_answers_when_the_chip_image_did_not_build(self):
        from model_based import equivalence, verify

        real = verify.build_pipeline
        calls = []

        def no_chip_toolchain(document, binding=None, *, build=True):
            report, _image, steps = real(document, binding, build=build)
            calls.append(True)
            # What a machine without the cross-toolchain produces: sources and
            # a host binary, and no image.
            return report, None, steps

        with unittest.mock.patch.object(verify, "build_pipeline",
                                        no_chip_toolchain):
            seen = equivalence.observe_host(self.document)

        self.assertTrue(calls, "the pipeline was not exercised")
        self.assertEqual("", seen.skipped,
                         "the host substrate still depends on the chip image")
        self.assertEqual("", seen.error, seen.error)
        self.assertTrue(seen.frames, "it answered with nothing")

    def test_it_says_what_to_do_when_the_host_binary_is_missing(self):
        """The remaining skip has to name something actionable.

        "the firmware did not build" named the wrong binary and offered
        nothing to do about it.
        """
        from model_based import equivalence, verify

        # A parameter nothing has ever compiled, so its build root is empty.
        raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        raw["blocks"]["blocks"][1]["params"]["k"] = 2.43219
        never_built = document_from_dict(raw)

        real = verify.build_pipeline

        def without_compiling(document, binding=None, *, build=True):
            return real(document, binding, build=False)

        with unittest.mock.patch.object(verify, "build_pipeline",
                                        without_compiling):
            seen = equivalence.observe_host(never_built)

        self.assertIn("host simulator", seen.skipped, seen.skipped or seen.error)
        self.assertIn("cargo build", seen.skipped)
