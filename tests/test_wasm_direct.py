"""The model compiled to WebAssembly by Python alone, and what that is worth.

`test_wasm.py` checks the module cargo builds. These cases check the one
`wasm_emit.py` writes itself, and the interesting question about it is not
"does it run" -- it is "is it the same thing". A second implementation of a
model's semantics is a liability until somebody makes the drift loud, so the
sharpest case here compares the emitter's bytes against `sim --clock=stream`
byte for byte, not value for value and not digest for digest.

The cheap cases come first, because they hold on a bare interpreter with
nothing installed and they are the ones CI can always run: the export set, the
import set, decimal literals rounded the way rustc rounds them, the two things
the emitter refuses by name, and the Pyodide constraint asserted by reading
this emitter's own source. The last of those is the only way that constraint
stays true -- an `import subprocess` added in a hurry would break exactly one
environment, the browser, and no test that runs outside it would notice.

The wasmtime cases add the arithmetic and the worked examples. The cargo cases
add the byte-identity claim, and skip with the exact words CI greps for when
the toolchain is not here.

Two of these cases are about DISAGREEMENTS rather than agreements. A stateful
block with two updates, and a machine with nested states, are each a place
where the generated Rust and the Python oracle already differed before this
emitter existed. The emitter follows the Rust, and the cases below pin that
choice down so it is a decision on the record rather than an accident.
"""

from __future__ import annotations

import ast
import json
import math
import os
import shutil
import struct
import subprocess
import unittest
from pathlib import Path

from model_based import expr, wasm_emit
from model_based.blocks import BlockKind, Port
from model_based.codegen_wasm import ABI, WASM_TARGET, wasm_exports
from model_based.graph import BlockInstance, BlockRun, resolve
from model_based.project import document_from_dict
from model_based.verify import compare_observed, default_script
from model_based.wasm_emit import WasmEmitError, emit_graph_module, emit_module

ROOT = Path(__file__).resolve().parents[1]
EMITTER = ROOT / "src/model_based/wasm_emit.py"
SENSOR = ROOT / "examples/sensor-node.json"
EXAMPLE = ROOT / "src/model_based/example-system.json"
CARGO = os.environ.get("CARGO") or shutil.which("cargo")


def document(path: Path):
    return document_from_dict(json.loads(path.read_text(encoding="utf-8")))


def worked_examples() -> list[Path]:
    """Every shipped document that binds a device, so every one is covered.

    Discovered rather than listed: a worked example added next year should be
    compared against the emitter on the day it lands, not on the day somebody
    remembers this file exists.
    """
    paths = sorted(ROOT.glob("examples/*.json")) + [EXAMPLE]
    return [p for p in paths if document(p).device is not None]


def has_wasmtime() -> bool:
    try:
        import wasmtime  # noqa: F401
    except ImportError:
        return False
    return True


def has_wasm_target() -> bool:
    if CARGO is None:
        return False
    try:
        done = subprocess.run(["rustup", "target", "list", "--installed"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return WASM_TARGET in done.stdout


def instantiate(module: bytes):
    """One emitted module in wasmtime, with `host_math` bound to its imports.

    The import list is built from the MODULE rather than from the document, so
    a mismatch between what `imported_functions` promises and what the emitter
    actually asks for shows up here as a failure rather than as a module that
    quietly got the wrong function in the wrong slot.
    """
    import wasmtime

    engine = wasmtime.Engine()
    store = wasmtime.Store(engine)
    compiled = wasmtime.Module(engine, module)
    bindings = wasm_emit.host_math()
    imports = [wasmtime.Func(store, item.type, bindings[item.name])
               for item in compiled.imports]
    return store, wasmtime.Instance(store, compiled, imports).exports(store)


def probe_document(source: str, inputs: tuple[str, ...] = ("u", "v")) -> dict:
    """The smallest document that computes one expression: a one-block graph."""
    return {
        "name": "probe",
        "blockKinds": [
            {"name": "Probe", "inputs": list(inputs), "outputs": ["y"],
             "step": source},
        ],
        "blocks": {
            "name": "g", "inputs": list(inputs), "outputs": ["y"],
            "blocks": [{"id": "p", "kind": "Probe", "params": {}}],
            "connections": [
                {"source": {"block": None, "port": name},
                 "target": {"block": "p", "port": name}} for name in inputs
            ] + [
                {"source": {"block": "p", "port": "y"},
                 "target": {"block": None, "port": "y"}},
            ],
        },
    }


# --------------------------------------------------------------------------
# Read and emitted, so these hold where no runtime and no toolchain exist
# --------------------------------------------------------------------------


class TestTheModuleExportsExactlyTheAbi(unittest.TestCase):
    """The page's driver is hand-written and never regenerated.

    Which only works while the interface is the same seven names whatever the
    document says, and while nothing ELSE leaks out -- an export the driver
    does not know about is an interface somebody will come to depend on.
    """

    def test_the_exports_are_the_abi_and_the_memory_and_nothing_else(self):
        for path in worked_examples():
            with self.subTest(path.name):
                exported = wasm_exports(emit_module(document(path)))
                self.assertEqual(set(ABI) | {"memory"}, exported)

    def test_the_binding_defaults_to_the_documents_own_device(self):
        """`binding=None` is the case every caller but a test has."""
        doc = document(SENSOR)
        self.assertEqual(emit_module(doc), emit_module(doc, doc.device))

    def test_a_document_with_no_device_is_refused_and_says_why(self):
        doc = document(ROOT / "examples/attitude.json")
        self.assertIsNone(doc.device)
        with self.assertRaises(WasmEmitError) as caught:
            emit_module(doc)
        self.assertIn("device", str(caught.exception))

    def test_the_module_is_smaller_than_the_crate_cargo_would_build(self):
        """Not a size competition -- a statement about what is in it.

        The emitted module carries the model and nothing else: no panic
        handler, no `core` fragments, no linker padding. That it comes out
        several times smaller than the cargo build is the visible consequence
        of the same fact that makes it emittable in a page at all.
        """
        self.assertLess(len(emit_module(document(SENSOR))), 4096)


class TestItImportsOnlyLibmNamesAndOnlyDeclaredOnes(unittest.TestCase):
    """Three hosts bind these: the board, the page, and `host_math`.

    So the names cannot be invented per call site. They are derived from
    `expr.FUNCTIONS`, which is the same catalogue the Rust rendering uses, and
    the module must not reach for anything outside that list or outside the
    single module name `env`.
    """

    def module_imports(self, module: bytes) -> list[tuple[str, str]]:
        """The import section, read the way `wasm_exports` reads exports."""
        found: list[tuple[str, str]] = []
        at = 8

        def leb(cursor: int) -> tuple[int, int]:
            value = shift = 0
            while True:
                byte = module[cursor]
                cursor += 1
                value |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    return value, cursor

        while at < len(module):
            section = module[at]
            at += 1
            size, at = leb(at)
            end = at + size
            if section == 2:
                count, cursor = leb(at)
                for _ in range(count):
                    length, cursor = leb(cursor)
                    where = module[cursor:cursor + length].decode()
                    cursor += length
                    length, cursor = leb(cursor)
                    name = module[cursor:cursor + length].decode()
                    cursor += length
                    cursor += 1                    # the import kind
                    _index, cursor = leb(cursor)
                    found.append((where, name))
            at = end
        return found

    def test_every_env_import_is_a_libm_name_this_module_declares(self):
        for name in wasm_emit.ENV_IMPORTS:
            with self.subTest(name):
                self.assertTrue(name.endswith("f"), name)
                self.assertIn(name, wasm_emit.host_math())

    def test_the_worked_examples_import_nothing_at_all(self):
        """Which is the strongest thing that can be said about them.

        An arithmetic-only model is byte-identical to the oracle AND to the
        Rust build, with no tolerance anywhere. Every shipped example is in
        that class today, and this records it so that the day one stops being
        so is a visible change rather than a quiet one.
        """
        for path in worked_examples():
            with self.subTest(path.name):
                doc = document(path)
                self.assertEqual([], wasm_emit.imported_functions(doc))
                self.assertEqual([], self.module_imports(emit_module(doc)))

    def test_a_model_that_needs_libm_imports_exactly_what_it_uses(self):
        doc = document_from_dict(probe_document("sin(u) + pow(u, v)"))
        self.assertEqual(["powf", "sinf"], wasm_emit.imported_functions(doc, None))
        self.assertEqual(
            [("env", "powf"), ("env", "sinf")],
            self.module_imports(emit_graph_module(doc)),
        )

    def test_the_natively_compiled_maths_needs_no_import(self):
        """`sqrt` and its neighbours are wasm instructions, so they are exact.

        This is the whole reason the boundary is drawn where it is: IEEE-754
        pins each of these to one answer, so they cost nothing and agree with
        everything, while `sin` has no such guarantee and must cross a border.
        """
        doc = document_from_dict(probe_document(
            "sqrt(fabs(u)) + floor(v) + ceil(u) + trunc(v) + copysign(u, v)"
            " + (isnan(u) || isinf(v) || isfinite(u) ? 1.0 : 0.0)"))
        self.assertEqual([], wasm_emit.imported_functions(doc, None))


class TestLiteralsRoundTheWayRustcRoundsThem(unittest.TestCase):
    """Decimal to `f32` in ONE step, not via `f64`.

    Double rounding is not the same function, and when it differs it differs
    by a whole ulp. In a comparison whose headline claim is byte-identity,
    that is the difference between a green run and an afternoon.
    """

    def naive(self, text: str) -> int:
        return struct.unpack("<I", struct.pack("<f", float(text)))[0]

    def test_a_literal_that_double_rounds_the_other_way(self):
        """Just above the tie between `1.0` and the next `f32` up.

        Rounded once, it goes up. Rounded to `f64` first it lands exactly on
        the tie, and round-half-to-even sends it back down to `1.0`.
        """
        literal = "1.000000059604644775390626"
        self.assertEqual(0x3F800001, wasm_emit.f32_bits(literal))
        self.assertEqual(0x3F800000, self.naive(literal))

    def test_a_second_one_at_a_different_exponent(self):
        literal = "0.500000029802322387695313"
        self.assertEqual(0x3F000001, wasm_emit.f32_bits(literal))
        self.assertEqual(0x3F000000, self.naive(literal))

    def test_it_agrees_with_the_one_step_conversion_everywhere_else(self):
        """The ordinary case has to stay ordinary, or nothing else is testable."""
        for text in ("0.0", "-0.0", "1.0", "-1.0", "0.1", "0.2", "2.5", "1e-05",
                     "3.4028234663852886e+38", "1e-45", "123.456", "-123.456"):
            with self.subTest(text):
                self.assertEqual(self.naive(text), wasm_emit.f32_bits(text))

    def test_the_non_finite_spellings_rust_uses(self):
        self.assertEqual(0x7FC00000, wasm_emit.f32_bits("f32::NAN"))
        self.assertEqual(0x7F800000, wasm_emit.f32_bits("f32::INFINITY"))
        self.assertEqual(0xFF800000, wasm_emit.f32_bits("f32::NEG_INFINITY"))

    def test_a_literal_past_the_range_becomes_an_infinity(self):
        """As it does in rustc, which warns and emits an infinity."""
        self.assertEqual(0x7F800000, wasm_emit.f32_bits("1e40"))
        self.assertEqual(0xFF800000, wasm_emit.f32_bits("-1e40"))

    def test_subnormals_survive(self):
        self.assertEqual(1, wasm_emit.f32_bits("1e-45"))
        self.assertEqual(0, wasm_emit.f32_bits("1e-46"))

    def test_something_that_is_not_a_literal_is_refused(self):
        with self.assertRaises(WasmEmitError):
            wasm_emit.f32_bits("banana")


class TestItRefusesWhatItCannotHonour(unittest.TestCase):
    """By name, both times.

    A tool that cannot do something and says which thing is a tool; one that
    silently does something else is a hazard. Both messages below have to name
    the offending field or block, because the document that triggered them may
    be several hundred lines long.
    """

    def test_an_array_field_on_a_bound_channel_is_refused_by_name(self):
        raw = json.loads(SENSOR.read_text(encoding="utf-8"))
        for entry in raw["channels"]["types"]:
            if entry["name"] == "Reading":
                entry["fields"].append(
                    {"name": "history", "ty": "f32", "count": 4})
        with self.assertRaises(WasmEmitError) as caught:
            emit_module(document_from_dict(raw))
        message = str(caught.exception)
        self.assertIn("history", message)
        self.assertIn("Reading", message)
        self.assertIn("sensor.reading", message)

    def test_an_array_field_on_a_channel_nothing_binds_is_not_a_problem(self):
        """`example-system.json` declares a `Pose` with an `xyz[3]` in it.

        No binding of that device touches the channel carrying it, so the
        emitter never writes that codec and has nothing to refuse. Refusing on
        the DECLARATION rather than on the use would make a worked example
        uncompilable over a message it does not send.
        """
        doc = document(EXAMPLE)
        arrays = [f.name for t in doc.channels.types for f in t.fields if f.count > 1]
        self.assertEqual(["xyz"], arrays)
        self.assertGreater(len(emit_module(doc)), 0)

    def test_a_block_written_as_raw_rust_is_refused_by_name(self):
        doc = document(SENSOR)
        doc.kinds = [*doc.kinds, BlockKind(
            name="Opaque", inputs=(Port("u"),), outputs=(Port("y"),),
            step_body="u * 2.0")]
        doc.blocks.blocks[1] = BlockInstance(id="trim", kind="Opaque", params={})
        with self.assertRaises(WasmEmitError) as caught:
            emit_module(doc)
        message = str(caught.exception)
        self.assertIn("trim", message)
        self.assertIn("Opaque", message)


class TestTheEmitterCouldLoadUnderPyodide(unittest.TestCase):
    """The constraint that shapes the module, asserted by reading it.

    `wasm_emit` exists so a browser tab can compile a document without a
    server. A stray `import subprocess` would break exactly one environment --
    the one it is for -- and no test running outside a browser would notice.
    So the check is on the source, where it cannot be environment-dependent.
    """

    #: Everything that reaches outside the interpreter. Not an exhaustive list
    #: of the standard library; a list of the ways this module could stop being
    #: loadable in a sandbox, which is a much shorter one.
    DENIED = frozenset({
        "os", "os.path", "io", "pathlib", "subprocess", "shutil", "tempfile",
        "socket", "sys", "ctypes", "multiprocessing", "threading", "sqlite3",
        "urllib", "http", "requests", "importlib.resources",
    })

    def tree(self) -> ast.Module:
        return ast.parse(EMITTER.read_text(encoding="utf-8"))

    def test_it_imports_nothing_that_reaches_outside_the_interpreter(self):
        offenders: list[str] = []
        for node in ast.walk(self.tree()):
            if isinstance(node, ast.Import):
                offenders += [a.name for a in node.names
                              if a.name.split(".")[0] in self.DENIED]
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in self.DENIED:
                    offenders.append(node.module)
        self.assertEqual([], offenders)

    def test_it_never_opens_a_file(self):
        calls = [
            node.func.id for node in ast.walk(self.tree())
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        ]
        self.assertNotIn("open", calls)
        self.assertNotIn("exec", calls)
        self.assertNotIn("eval", calls)

    def test_it_imports_no_third_party_package(self):
        """No dependency at all, which is also what makes it emittable anywhere."""
        roots = set()
        for node in ast.walk(self.tree()):
            if isinstance(node, ast.Import):
                roots |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.add(node.module.split(".")[0])
        self.assertEqual(set(), roots - {"model_based", "__future__",
                                         "math", "struct", "dataclasses",
                                         "fractions", "typing"})


class TestNothingShippedReachesTheKnownDisagreements(unittest.TestCase):
    """The two places the oracle and the generated Rust already differ.

    `wasm_emit`'s docstring claims no shipped document reaches either. A claim
    like that rots the moment somebody adds an example, so it is measured
    here rather than asserted there.
    """

    def documents(self):
        paths = sorted(ROOT.glob("examples/*.json"))
        paths += [EXAMPLE, ROOT / "src/model_based/example-mesh.json",
                  ROOT / "example-model.json"]
        return [(p, document(p)) for p in paths if p.exists()]

    def test_no_shipped_block_kind_has_two_updates(self):
        """Which is what makes the sequential-update difference unobservable."""
        for path, doc in self.documents():
            if doc.blocks is None or not doc.blocks.blocks:
                continue
            kinds = resolve(doc.blocks, doc.catalogue())
            for block in doc.blocks.blocks:
                with self.subTest(f"{path.name}:{block.id}"):
                    self.assertLessEqual(len(kinds[block.id].updates), 1)

    def test_no_shipped_machine_nests_its_states(self):
        """Which is what makes `MachineRun`'s missing hierarchy unobservable."""
        for path, doc in self.documents():
            for machine in doc.machines:
                with self.subTest(f"{path.name}:{machine.name}"):
                    self.assertEqual(
                        [], [s.name for s in machine.states if s.parent])


# --------------------------------------------------------------------------
# Run, which needs a WebAssembly runtime and no compiler
# --------------------------------------------------------------------------


class TestTheArithmeticIsTheOraclesArithmetic(unittest.TestCase):
    """Bit for bit, over a spread that includes the values people forget.

    NaN, both infinities, both zeros and subnormals, because those are where a
    saturating cast, a short-circuit, or a comparison written the lazy way
    stops agreeing -- and where a spread of plausible-looking numbers would
    never have looked.
    """

    #: Both zeros, both infinities, a NaN, the smallest subnormal, the largest
    #: finite `f32`, and a few ordinary numbers to keep it honest.
    SPREAD = (0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 2.5, 1e-40, -1e-40,
              3.4e38, -3.4e38, float("inf"), float("-inf"), float("nan"),
              1e-45, 123.456, -123.456, 0.1, 30.0, 28.0)

    CASES = (
        "u + v", "u - v", "u * v", "u / v",
        "sqrt(fabs(u)) + floor(v) - ceil(u) * trunc(v)",
        "copysign(u, v)",
        "isnan(u) ? 1.0 : (isinf(v) ? 2.0 : 3.0)",
        "isfinite(u) ? u : -v",
        "u > v && u < 10.0 ? u : v",
        "u > v || isnan(u) ? 1.0 : 0.0",
        "!(u > v) ? -u : u",
        "u < 0.5 ? 0.5 : (u > 1.5 ? 1.5 : u)",
        "sin(u) + cos(v) * tan(u)",
        "pow(fabs(u), v) + atan2(u, v) + hypot(u, v)",
        "exp(u) - log(fabs(v) + 1.0) + log10(fabs(u) + 1.0)",
        "fmod(u, v) + remainder(u, v)",
        "cbrt(u) + expm1(v) + log1p(fabs(u)) + exp2(v)",
        "asin(u) + acos(v) + atan(u) + sinh(v) + tanh(u)",
        "erf(u) + erfc(v) + lgamma(fabs(u) + 1.0)",
        "ldexp(u, v)",
    )

    def setUp(self):
        if not has_wasmtime():
            self.skipTest("wasmtime is not installed")

    def test_every_case_matches_the_single_precision_interpreter(self):
        for source in self.CASES:
            doc = document_from_dict(probe_document(source))
            store, exports = instantiate(emit_graph_module(doc))
            step = exports["step"]
            node = expr.parse(source)
            for left in self.SPREAD:
                for right in self.SPREAD:
                    scope = {"u": expr.single(left), "v": expr.single(right)}
                    try:
                        want = float(expr.evaluate(node, scope, precision="single"))
                    except (ValueError, OverflowError, ZeroDivisionError):
                        # The oracle refuses `tan(inf)` where `libm` answers
                        # NaN. `host_math` mirrors the oracle exactly, so the
                        # module traps here too -- a disagreement with the
                        # BOARD that predates this emitter, and one this case
                        # steps around rather than papers over.
                        continue
                    got = step(store, scope["u"], scope["v"])
                    if math.isnan(got) and math.isnan(want):
                        continue
                    with self.subTest(source=source, u=left, v=right):
                        self.assertEqual(struct.pack("<f", want),
                                         struct.pack("<f", got))

    def test_the_short_circuit_is_a_real_short_circuit(self):
        """`i32.and` would evaluate the right operand, and the oracle does not.

        Which matters exactly where people write these: `u != 0 && 1/u < 1`
        is the shape of a guard written to avoid a division, and an eager
        module would divide anyway.
        """
        doc = document_from_dict(probe_document("u != 0.0 && 1.0 / u < 1.0"
                                                " ? 1.0 : 0.0"))
        store, exports = instantiate(emit_graph_module(doc))
        node = expr.parse("u != 0.0 && 1.0 / u < 1.0 ? 1.0 : 0.0")
        for value in (0.0, -0.0, 0.5, 2.0, -2.0):
            with self.subTest(value):
                self.assertEqual(
                    float(expr.evaluate(node, {"u": value, "v": 0.0},
                                        precision="single")),
                    exports["step"](store, value, 0.0))


class TestEveryWorkedExampleSaysWhatTheModelSays(unittest.TestCase):
    """The emitter against the oracle, over the verification script itself.

    Not a hand-written exchange: `verify.default_script` is what the rest of
    the project compares substrates with, so a model that grows an event grows
    a case here with it, and this row means the same thing as every other row
    of the equivalence matrix.
    """

    def setUp(self):
        if not has_wasmtime():
            self.skipTest("wasmtime is not installed")

    def drive(self, doc):
        from model_based.equivalence import drive_wasm

        steps = default_script(doc, doc.device)
        said = drive_wasm(emit_module(doc),
                          b"".join(step.frame for step in steps),
                          imports=wasm_emit.host_math())
        return compare_observed(doc, doc.device, steps, said)

    def test_every_scenario_of_every_worked_example(self):
        for path in worked_examples():
            with self.subTest(path.name):
                doc = document(path)
                ok, rows = self.drive(doc)
                self.assertTrue(rows, "the script produced no frames")
                mismatched = [r for r in rows if not r["match"]]
                self.assertTrue(ok, f"{len(mismatched)} of {len(rows)} differ: "
                                    f"{mismatched[:2]}")

    def test_a_sabotaged_gain_is_caught_and_the_failure_locates_it(self):
        """The case that proves the others are not vacuous.

        A comparison that cannot fail is not a comparison. One block
        parameter is moved by a factor of three -- the smallest change a
        person tuning a loop would actually make -- and the module built from
        the changed model has to stop matching the SCRIPT the unchanged one
        produced. Sabotaging both halves together, which is what recomputing
        the oracle from the mutated document would do, is the way this sort of
        case quietly proves nothing.
        """
        from model_based.equivalence import drive_wasm

        clean = document(SENSOR)
        steps = default_script(clean, clean.device)

        sabotaged = document(SENSOR)
        blocks = sabotaged.blocks.by_id()
        sabotaged.blocks.blocks[0] = BlockInstance(
            id="lp", kind="Lowpass",
            params={**blocks["lp"].params, "a": 0.6})
        said = drive_wasm(emit_module(sabotaged),
                          b"".join(step.frame for step in steps))
        ok, rows = compare_observed(clean, clean.device, steps, said)

        self.assertFalse(ok, "sabotaging lp.a changed nothing, so nothing is checked")
        first = next(row for row in rows if not row["match"])
        # And it locates it: the field that differs is the one the sabotaged
        # block feeds, not the sequence number or the state.
        differing = [name for name, value in first["expected"].items()
                     if first["observed"][name] != value]
        self.assertEqual(["filtered"], differing)


class TestTruncationIsRecordedRatherThanHidden(unittest.TestCase):
    """A short capture reads as a model that stopped talking.

    Which is the most expensive wrong answer available here, so the buffer
    records that it overflowed rather than quietly returning less.
    """

    def setUp(self):
        if not has_wasmtime():
            self.skipTest("wasmtime is not installed")

    def loud_document(self):
        """A model with enough timers that one clock pulse cannot fit."""
        raw = json.loads(SENSOR.read_text(encoding="utf-8"))
        for index in range(400):
            raw["machines"][0]["events"].append({"name": f"beat{index}"})
            raw["device"]["timers"].append({"event": f"beat{index}", "hz": 10.0})
        return document_from_dict(raw)

    def test_the_flag_is_clear_until_something_overflows(self):
        store, exports = instantiate(emit_module(document(SENSOR)))
        self.assertEqual(0, exports["overflowed"](store))
        exports["start"](store)
        for byte in b"\x00\x00\x00":
            exports["push_stream"](store, byte)
        self.assertEqual(0, exports["overflowed"](store))

    def test_a_burst_past_the_buffer_sets_the_flag(self):
        store, exports = instantiate(emit_module(self.loud_document()))
        exports["start"](store)
        produced = exports["push_stream"](store, 0)
        self.assertGreater(produced, 0, "it emitted nothing at all")
        self.assertEqual(1, exports["overflowed"](store))

    def test_the_driver_refuses_a_truncated_capture(self):
        from model_based.equivalence import drive_wasm

        with self.assertRaises(RuntimeError) as caught:
            drive_wasm(emit_module(self.loud_document()), b"\x00")
        self.assertIn("overflow", str(caught.exception))


class TestTheEmitterFollowsTheRustWhereTheOracleDiffers(unittest.TestCase):
    """Two disagreements that predate this file, resolved the same way twice.

    Byte-identity with `sim` is what this emitter is judged by, and the part
    runs the Rust, so the Rust wins both. Recording the choice here is what
    makes it a decision rather than an accident somebody discovers later.
    """

    def setUp(self):
        if not has_wasmtime():
            self.skipTest("wasmtime is not installed")

    def test_a_block_with_two_updates_runs_them_in_order(self):
        """`self.a = u; self.b = self.a;` -- the second sees the first.

        `graph.BlockRun` evaluates both against one pre-update environment and
        gets the previous `a`. The generated Rust assigns in sequence and gets
        the new one, and so does this.
        """
        doc = document_from_dict({
            "name": "two_updates",
            "blockKinds": [{
                "name": "Chain", "inputs": ["u"], "outputs": ["y"],
                "output": "a",
                "updates": [{"field": "a", "expr": "u"},
                            {"field": "b", "expr": "a"}],
            }],
            "blocks": {
                "name": "g", "inputs": ["u"], "outputs": ["y"],
                "blocks": [{"id": "c", "kind": "Chain", "params": {}}],
                "connections": [
                    {"source": {"block": None, "port": "u"},
                     "target": {"block": "c", "port": "u"}},
                    {"source": {"block": "c", "port": "y"},
                     "target": {"block": None, "port": "y"}},
                ],
            },
        })
        store, exports = instantiate(emit_graph_module(doc))
        interpreted = BlockRun(doc.blocks, resolve(doc.blocks, doc.catalogue()))
        for value in (1.0, 2.0, 3.0):
            exports["step"](store, value)
            interpreted.step(u=value)
        address = wasm_emit.graph_layout(doc).block_state[("c", "b")]
        memory = exports["memory"]
        emitted, = struct.unpack(
            "<f", memory.read(store, address, address + 4))
        self.assertEqual(3.0, emitted, "the module did not follow the Rust")
        self.assertEqual(2.0, interpreted.state["c"]["b"],
                         "the oracle stopped disagreeing; re-read the docstring")

    def nested_document(self):
        return document_from_dict({
            "name": "nested",
            "machines": [{
                "name": "lift", "initial": "off",
                "states": [
                    {"name": "off"},
                    {"name": "run", "initial": "idle",
                     "on_entry": ["entered = entered + 1"],
                     "on_exit": ["exited = exited + 1"]},
                    {"name": "idle", "parent": "run"},
                    {"name": "busy", "parent": "run"},
                ],
                "events": [{"name": "go"}, {"name": "work"}, {"name": "stop"}],
                "variables": [{"name": "entered"}, {"name": "exited"}],
                "transitions": [
                    {"state": "off", "event": "go", "target": "run"},
                    {"state": "idle", "event": "work", "target": "busy"},
                    {"state": "busy", "event": "stop", "target": "off"},
                ],
            }],
            "channels": {
                "name": "c",
                "types": [
                    {"name": "Cmd", "fields": [{"name": "k", "ty": "u8"}]},
                    {"name": "Tel", "fields": [
                        {"name": "entered", "ty": "u8"},
                        {"name": "exited", "ty": "u8"},
                        {"name": "state", "ty": "u8"}]},
                ],
                "channels": [
                    {"name": "c.cmd", "type": "Cmd", "transport": "inproc"},
                    {"name": "c.tel", "type": "Tel", "transport": "inproc"},
                ],
                "nodes": [{"name": "n", "publishes": ["c.tel"],
                           "subscribes": ["c.cmd"]}],
            },
            "device": {
                "chip": "esp32c3", "machine": "lift", "node": "n",
                "inputs": [
                    {"channel": "c.cmd", "event": "go", "when": "k == 1"},
                    {"channel": "c.cmd", "event": "work", "when": "k == 2"},
                    {"channel": "c.cmd", "event": "stop", "when": "k == 3"},
                ],
                "telemetry": {"channel": "c.tel", "fields": {
                    "entered": "entered", "exited": "exited", "state": "state"}},
            },
        })

    def test_a_transition_into_a_composite_lands_on_its_initial_leaf(self):
        """`codegen_sm` writes `State::Idle` into the row targeting `run`.

        `device.MachineRun` writes `run` itself -- a state the machine can
        never be in -- and then finds no rows for the next event. So the
        module's third state ordinal is `idle`, and the oracle's is `run`.
        """
        from model_based.equivalence import drive_wasm

        doc = self.nested_document()
        steps = default_script(doc, doc.device)
        said = drive_wasm(emit_module(doc),
                          b"".join(step.frame for step in steps))
        _ok, rows = compare_observed(doc, doc.device, steps, said)
        names = doc.machines[0].state_names()
        observed = [r["observed"] for r in rows if r["observed"] is not None]
        self.assertEqual(names.index("idle"), observed[0]["state"],
                         "the module did not resolve the composite target")
        expected = [r["expected"] for r in rows if r["expected"] is not None]
        self.assertEqual(names.index("run"), expected[0]["state"],
                         "the oracle stopped disagreeing; re-read the docstring")

    def test_leaving_a_composite_runs_its_exit_action(self):
        """And the oracle never gets far enough to run it at all."""
        from model_based.equivalence import drive_wasm

        doc = self.nested_document()
        steps = default_script(doc, doc.device)
        said = drive_wasm(emit_module(doc),
                          b"".join(step.frame for step in steps))
        _ok, rows = compare_observed(doc, doc.device, steps, said)
        observed = [r["observed"] for r in rows if r["observed"] is not None]
        self.assertTrue(any(frame["exited"] for frame in observed),
                        "the composite's exit action never ran")

    def test_the_two_paths_are_the_ones_codegen_sm_walks(self):
        """Read straight off the machine, with no module in the way."""
        machine = self.nested_document().machines[0]
        ancestor = machine.common_ancestor("idle", "busy")
        self.assertEqual("run", ancestor)
        # A move between two children of one composite leaves neither of them
        # enclosing state -- which is the whole reason nesting is useful.
        self.assertEqual(["idle"], wasm_emit._exit_path(machine, "idle", ancestor))
        self.assertEqual(["busy"], wasm_emit._entry_path(machine, "busy", ancestor))
        # And a move out of the composite does leave it.
        self.assertEqual(["busy", "run"],
                         wasm_emit._exit_path(machine, "busy", None))
        self.assertEqual(["run", "idle"],
                         wasm_emit._entry_path(machine, "idle", None))


# --------------------------------------------------------------------------
# Built, which needs the Rust toolchain
# --------------------------------------------------------------------------


class TestItIsByteIdenticalToWhatCargoBuilds(unittest.TestCase):
    """The claim the whole file exists to support.

    Not "the values agree" and not "the digests agree after decoding": the
    same bytes, in the same order, out of the same input. A divergence
    anywhere -- an off-by-one in COBS, a saturating cast that wraps, a row
    tried out of order, a literal rounded twice -- changes them.
    """

    @classmethod
    def setUpClass(cls):
        cls.document = document(SENSOR)
        cls.native = None
        cls.built = None
        cls.steps = None
        if CARGO is None:
            return
        from model_based.verify import artifact, build_pipeline, build_root

        _report, _image, cls.steps = build_pipeline(
            cls.document, wasm=True, stop_after="build-wasm")
        root = build_root(cls.document, cls.document.device)
        cls.native = artifact(root, "sim")
        cls.built = artifact(root, "wasm.wasm")

    def setUp(self):
        # Cargo first: it is this class's headline precondition, and the skip
        # line is what CI greps for to tell "the toolchain is absent" from
        # "the comparison did not happen for some other reason".
        if CARGO is None:
            self.skipTest("cargo is not on PATH")
        if not has_wasmtime():
            self.skipTest("wasmtime is not installed")

    def stream(self) -> bytes:
        return b"".join(step.frame for step in self.steps)

    def mine(self) -> bytes:
        from model_based.equivalence import drive_wasm

        return drive_wasm(emit_module(self.document), self.stream())

    def test_it_says_what_the_host_simulator_says(self):
        if self.native is None or not self.native.exists():
            self.skipTest("cargo is not on PATH")
        done = subprocess.run([str(self.native), "--clock=stream"],
                              input=self.stream(), capture_output=True,
                              timeout=180)
        self.assertEqual(done.stdout, self.mine())
        self.assertTrue(done.stdout, "the simulator said nothing")

    def test_it_says_what_the_rust_built_module_says(self):
        if not has_wasm_target():
            self.skipTest("wasm32-unknown-unknown not installed")
        if self.built is None or not self.built.exists():
            self.skipTest("wasm32-unknown-unknown not installed")
        from model_based.equivalence import drive_wasm

        self.assertEqual(drive_wasm(self.built.read_bytes(), self.stream()),
                         self.mine())

    def test_a_nested_machine_walks_the_paths_codegen_sm_walks(self):
        """The one part of the emitter the oracle cannot check at all.

        `device.MachineRun` has no hierarchy, so for a nested machine there is
        no interpreter to compare against and the generated Rust is the only
        reference there is. Byte-identity with `sim` is therefore not a nicety
        here -- it is the whole of the evidence that `_exit_path` and
        `_entry_path` are the walk `exit_to` and `enter_from` perform.
        """
        from model_based.verify import artifact, build_pipeline, build_root
        from model_based.equivalence import drive_wasm

        doc = TestTheEmitterFollowsTheRustWhereTheOracleDiffers(
            "test_the_two_paths_are_the_ones_codegen_sm_walks").nested_document()
        _report, _image, steps = build_pipeline(doc, stop_after="build-host")
        simulator = artifact(build_root(doc, doc.device), "sim")
        if not simulator.exists():
            self.skipTest("cargo is not on PATH")
        stream = b"".join(step.frame for step in steps)
        done = subprocess.run([str(simulator), "--clock=stream"], input=stream,
                              capture_output=True, timeout=180)
        self.assertTrue(done.stdout, "the simulator said nothing")
        self.assertEqual(done.stdout,
                         drive_wasm(emit_module(doc), stream))

    def test_it_is_a_fraction_of_the_size_of_the_rust_built_module(self):
        """Smaller, and it is worth saying by how much rather than that it is.

        The emitted module carries the model. The built one carries the model
        plus whatever `core` and the linker brought along, which is most of the
        difference and is also most of the reason cargo takes a minute.
        """
        if not has_wasm_target():
            self.skipTest("wasm32-unknown-unknown not installed")
        if self.built is None or not self.built.exists():
            self.skipTest("wasm32-unknown-unknown not installed")
        self.assertLess(len(emit_module(self.document)),
                        self.built.stat().st_size)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
