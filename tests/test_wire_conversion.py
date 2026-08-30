"""What a modelled number becomes on the wire, checked against the compiler.

A model holds `f32`. A channel field is a `u8`, an `i16`, a `bool`. Something
has to convert, and both halves of this project do it: the generated Rust with
an `as` cast, the oracle in Python. They disagreed.

Rust's float-to-integer `as` **saturates** and sends NaN to zero. The oracle
wrapped, which is C's rule. So a value that left its field's range was
reported as one number by the model and a different one by the part -- two
wrong answers to the same question, inside the machinery that exists to prove
the two agree. Nothing caught it because the worked example's command is
limited to plus or minus one and never leaves an `i16`.

These cases run the real compiler and compare, rather than trusting anybody's
memory of the reference.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from model_based.device import DeviceRun, _coerce, field_range
from model_based.project import document_from_dict, generate_sources

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "src/model_based/example-system.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: Values chosen to straddle every rule: in range, out of both ends, NaN, the
#: infinities, and a fraction that must truncate toward zero.
CASES = [-1_000_000.0, 1_000_000.0, 300.0, -1.0, 254.7, -254.7, 0.0,
         32767.0, 32768.0, -32768.0, -32769.0, 255.0, 256.0]
TYPES = ["u8", "i8", "u16", "i16", "u32", "i32"]


class TestTheOracleConvertsLikeTheCompiler(unittest.TestCase):
    @unittest.skipIf(CARGO is None, "cargo not on PATH")
    def test_every_case_agrees_with_rustc(self):
        arms = "\n".join(
            f'        println!("{ty} {i} {{}}", V[{i}] as {ty});'
            for ty in TYPES for i in range(len(CASES))
        )
        values = ", ".join(
            "f32::NAN" if v != v else f"{v!r}f32" for v in CASES)
        main = f'''
const V: [f32; {len(CASES)}] = [{values}];
fn main() {{
{arms}
}}
'''
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "Cargo.toml").write_text(
                '[package]\nname = "conv"\nversion = "0.1.0"\nedition = "2021"\n')
            (root / "src" / "main.rs").write_text(main)
            proc = subprocess.run([CARGO, "run", "--offline", "--quiet"], cwd=root,
                                  capture_output=True, text=True, timeout=600)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])

        mismatches = []
        for line in proc.stdout.splitlines():
            ty, index, rust = line.split()
            got = _coerce(CASES[int(index)], ty)
            if got != int(rust):
                mismatches.append(f"{CASES[int(index)]!r} as {ty}: "
                                  f"oracle {got}, rustc {rust}")
        self.assertEqual(mismatches, [])

    def test_nan_becomes_zero_rather_than_anything_else(self):
        self.assertEqual(_coerce(float("nan"), "i16"), 0)

    def test_out_of_range_saturates_rather_than_wrapping(self):
        """Wrapping turned -1,000,000 into -16960: a plausible reading of a
        current sensor, and completely invented."""
        self.assertEqual(_coerce(-1_000_000.0, "i16"), -32768)
        self.assertEqual(_coerce(1_000_000.0, "i16"), 32767)

    def test_the_infinities_go_to_the_ends(self):
        self.assertEqual(_coerce(float("inf"), "u8"), 255)
        self.assertEqual(_coerce(float("-inf"), "i8"), -128)

    def test_a_fraction_truncates_toward_zero(self):
        self.assertEqual(_coerce(254.7, "u8"), 254)
        self.assertEqual(_coerce(-254.7, "i16"), -254)

    def test_field_range_matches_the_types(self):
        self.assertEqual(field_range("u8"), (0, 255))
        self.assertEqual(field_range("i16"), (-32768, 32767))


class TestTheSequenceNumberKeepsCounting(unittest.TestCase):
    """A sequence field exists to show that a frame went missing.

    The counter was a `u32` squeezed into its `u8` field by a saturating float
    cast, so after 255 frames the device reported 255 for ever. The worked
    example's end-to-end run exchanges ten frames, which is why nothing saw
    it. It now lives at the width of the field that carries it, and wraps.
    """

    def document(self):
        return document_from_dict(json.loads(EXAMPLE.read_text()))

    def test_the_counter_is_declared_at_the_fields_width(self):
        app = generate_sources(self.document())["src/app.rs"]
        self.assertIn("    seq: u8,", app)
        self.assertNotIn("    seq: u32,", app)
        self.assertIn("self.seq = self.seq.wrapping_add(1);", app)

    def test_the_oracle_wraps_at_the_same_width(self):
        document = self.document()
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        self.assertEqual(run._seq_ty, "u8")

    def toggling(self):
        """A model that publishes on every tick.

        The hatch settles after twenty or so frames, which is why its
        end-to-end run never approached the wrap. This one flips between two
        states for ever, so the counter is actually exercised.
        """
        return document_from_dict({
            "name": "ticker",
            "machines": [{
                "name": "ticker", "initial": "a",
                "states": [{"name": "a"}, {"name": "b"}],
                "events": [{"name": "tick"}],
                "transitions": [
                    {"state": "a", "event": "tick", "target": "b"},
                    {"state": "b", "event": "tick", "target": "a"},
                ],
            }],
            "channels": {
                "name": "bus",
                "types": [
                    {"name": "In", "fields": [{"name": "go", "ty": "u8"}]},
                    {"name": "Out", "fields": [{"name": "seq", "ty": "u8"},
                                               {"name": "state", "ty": "u8"}]},
                ],
                "channels": [
                    {"name": "t.in", "type": "In", "transport": "uart",
                     "config": {"baud": 115200}},
                    {"name": "t.out", "type": "Out", "transport": "uart",
                     "config": {"baud": 115200}},
                ],
                "nodes": [{"name": "board", "publishes": ["t.out"],
                           "subscribes": ["t.in"]}],
            },
            "device": {
                "chip": "esp32c3", "machine": "ticker",
                "inputs": [{"channel": "t.in", "event": "tick", "when": "go > 0"}],
                "telemetry": {"channel": "t.out",
                              "fields": {"seq": "seq", "state": "state"}},
            },
        })

    def test_it_wraps_rather_than_sticking_after_two_hundred_and_fifty_five(self):
        document = self.toggling()
        run = DeviceRun(document.device, document.machines, document.channels,
                        document.blocks)
        seen = []
        for _ in range(300):
            seen.extend(f["seq"] for f in run.deliver("t.in", {"go": 1.0}))
        self.assertGreater(len(seen), 260, "not enough frames to pass the wrap")
        self.assertEqual(seen[:3], [0, 1, 2])
        self.assertEqual(max(seen), 255)
        self.assertEqual(seen[256], 0, "it did not come back round")
        self.assertLess(seen[-1], 255, "the counter stuck at its maximum")

    def test_the_generated_counter_for_that_model_is_also_a_byte(self):
        app = generate_sources(self.toggling())["src/app.rs"]
        self.assertIn("    seq: u8,", app)
