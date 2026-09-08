"""Drives the COMPILED crate with the document's own scenarios, and compares.

The README's claim is that "the code generated from it is checked against the
model rather than trusted". For the state machine and the channel codecs that
was true. For the block diagram -- the control law, the half a control
engineer came here for -- it was not, and the gap was invisible because
something that looked exactly like the check existed.

`mbsys verify` builds the firmware and compares its telemetry against the
interpreter frame by frame, which is the right shape. But it synthesises its
own stimulus, and for the worked example that stimulus left the graph's output
telemetry field at zero in all ten compared frames. Setting every `Gain::new`
in the generated `blocks.rs` to `999.0` and reversing a subtraction still gave
10/10 frames matching, PASS. A comparison against a signal that never moves is
not a comparison, and the document's OWN scenarios -- the ones `mbsys check`
judges requirements over, the ones written to make the control law do
something -- were never fed to the generated code at all.

So this module feeds them. Every scenario is run twice: once through
`BlockRun`, the interpreter that is already the oracle everywhere else, and
once through `Model::step` in the compiled crate. The two are compared on
`f32` BIT PATTERNS, not printed decimals, because a nearly-right prediction is
worse than none and a rounding difference hidden by `%.6f` is exactly how "the
model and the code disagree" starts.

That equality is achievable rather than aspirational because `expr.py`
emulates single-precision rounding per operation, and because the interpreter
walks the schedule in the same order the generated `step` does. The proof that
the comparison can fail is `tests/test_differential.py`, which sabotages a
gain constant in the generated Rust and requires this to name the signal and
the step.

What this does NOT compare: signals inside the graph, because `Model::step`
returns only the ports the model declares as outputs. A block whose value
reaches no output is unchecked here, and `report` says so by naming the
signals that never moved.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

from model_based.project import SystemDocument, write_project
from model_based.simulate import Scenario, run_scenario

#: Honoured for the same reason the tests honour it: a machine with no cargo
#: on PATH but a known one elsewhere should be able to say where.
CARGO = os.environ.get("CARGO") or shutil.which("cargo")

#: The name of the generated integration test, and so of the `--test` argument.
#: Not `tests/trace.rs`: a document could plausibly grow a hand-written one,
#: and this file is overwritten without asking.
HARNESS = "model_differential"


class DifferentialError(Exception):
    """The comparison could not be MADE. Not the same thing as a divergence.

    A build failure, a missing toolchain or a graph that cannot be
    interpreted all leave the question unanswered, and an unanswered question
    must not read like a pass. The caller decides whether that is a skip or a
    failure; this only refuses to guess.
    """


def bits(value: float) -> str:
    """One `f32` as the eight hex digits the Rust side prints with `{:08x}`."""
    return f"{struct.unpack('<I', struct.pack('<f', value))[0]:08x}"


@dataclass(frozen=True)
class Divergence:
    """One step of one scenario where the crate and the model disagree."""

    scenario: str
    step: int
    signal: str
    expected: str
    actual: str

    def __str__(self) -> str:
        return (f"{self.scenario} step {self.step}: {self.signal} "
                f"expected {self.expected}, got {self.actual}")


@dataclass(frozen=True)
class ScenarioComparison:
    """What both sides did, under one scenario, for every declared output."""

    id: str
    steps: int
    signals: tuple[str, ...]
    #: signal -> the interpreter's bit pattern at each step.
    expected: dict[str, list[str]]
    #: signal -> the compiled crate's, same length.
    actual: dict[str, list[str]]
    divergences: tuple[Divergence, ...]

    @property
    def ok(self) -> bool:
        return not self.divergences

    @property
    def first(self) -> Divergence | None:
        return self.divergences[0] if self.divergences else None

    @property
    def constant(self) -> tuple[str, ...]:
        """Outputs that held one value for the whole run.

        Named rather than merely tolerated. A scenario can legitimately leave
        an output alone -- a roll step says nothing about yaw -- but a
        comparison over a flat line agrees with a crate that computes nothing,
        and that is the precise defect this module exists to close. Printing
        the list is what stops it growing back unnoticed.
        """
        return tuple(name for name in self.signals
                     if len(set(self.expected[name])) <= 1)


@dataclass(frozen=True)
class DifferentialResult:
    comparisons: tuple[ScenarioComparison, ...]
    #: Where the crate was built. Kept so a failure can be reproduced by hand.
    root: Path

    @property
    def ok(self) -> bool:
        return not self.divergences and self.moved

    @property
    def divergences(self) -> tuple[Divergence, ...]:
        return tuple(d for c in self.comparisons for d in c.divergences)

    @property
    def steps(self) -> int:
        return sum(c.steps for c in self.comparisons)

    @property
    def moved(self) -> bool:
        """Did any compared signal ever change value, anywhere?

        If not, every frame agreeing proves nothing -- which is not a
        hypothetical failure mode but the one that was shipped. `ok` is false
        in that case, because "a build that verifies nothing should say so
        rather than pass" is already the rule `mbsys check` follows for a
        document with no checks in it.
        """
        return any(len(c.constant) < len(c.signals) for c in self.comparisons)


def _harness(document: SystemDocument, frames: list[tuple[Scenario, list[list[float]]]]) -> str:
    """The Rust that replays the interpreter's own inputs through `Model`.

    Inputs are emitted as `f32::from_bits(<u32>)` rather than as decimals for
    the reason the whole module exists: a decimal literal is rounded by rustc,
    and a stimulus that arrives at the crate one ulp away from the one the
    interpreter used produces a divergence that is real, reported, and about
    the harness rather than about the model.

    They are emitted as literals rather than loaded from a data file because
    that is what `test_every_step_of_the_trace_matches_the_compiled_crate`
    already proved out, and because it costs little: the 46,200 literals the
    attitude example needs compile in about two seconds.
    """
    graph = document.blocks
    inputs, outputs = list(graph.inputs), list(graph.outputs)
    if not outputs:
        raise DifferentialError(
            "this graph declares no outputs, so the generated `step` returns "
            "nothing there is anything to compare")

    body: list[str] = []
    for index, (scenario, drive) in enumerate(frames):
        rows = ", ".join(
            "[" + ", ".join(f"f32::from_bits({int(bits(v), 16)}u32)" for v in row) + "]"
            for row in drive)
        args = ", ".join(f"row[{i}]" for i in range(len(inputs)))
        if len(outputs) == 1:
            bind, printed = "let o0", "o0.to_bits()"
        else:
            bind = "let (" + ", ".join(f"o{i}" for i in range(len(outputs))) + ")"
            printed = ", ".join(f"o{i}.to_bits()" for i in range(len(outputs)))
        fmt = " ".join("{:08x}" for _ in outputs)
        body += [
            f"fn scenario_{index}() {{",
            f"    // {scenario.id}",
            f"    let drive: [[f32; {len(inputs)}]; {len(drive)}] = [{rows}];",
            "    let mut model = Model::new();",
            f'    println!("SCENARIO {scenario.id}");',
            "    for row in drive {",
            f"        {bind} = model.step({args});",
            f'        println!("BITS {fmt}", {printed});',
            "    }",
            "}",
            "",
        ]

    calls = "\n".join(f"    scenario_{i}();" for i in range(len(frames)))
    return (
        "// @generated by model-based. Do not edit; regenerate from the model.\n"
        "// Replays each scenario's stimulus, exactly as the interpreter saw it,\n"
        "// through the compiled schedule and prints every output as an f32 bit\n"
        "// pattern. `mbsys check --against-generated` reads this back.\n\n"
        f"use {document.crate_name}::blocks::Model;\n\n"
        "#[test]\n"
        "fn print_every_scenario() {\n"
        f"{calls}\n"
        "}\n\n"
        + "\n".join(body)
    )


def default_root(document: SystemDocument) -> Path:
    """Where `mbsys check --against-generated` writes the crate it drives.

    Stable and keyed by the document's content, beside the firmware build
    roots, for the reason `verify.build_root` gives: the first build of a
    crate is compiling, and the second should not be. A changed document gets
    a different directory rather than a dirty one, so a stale `blocks.rs` can
    never be the thing that passed.
    """
    from model_based.verify import build_roots_dir, document_digest

    root = build_roots_dir() / f"differential-{document_digest(document)[:16]}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _parse(stdout: str) -> dict[str, list[list[str]]]:
    """cargo's output, back into per-scenario rows of bit patterns.

    Keyed by the `SCENARIO` line rather than by position, so a future harness
    that reorders or filters scenarios cannot silently compare one scenario's
    output against another's expectations.
    """
    traces: dict[str, list[list[str]]] = {}
    current: list[list[str]] | None = None
    for line in stdout.splitlines():
        if line.startswith("SCENARIO "):
            current = traces.setdefault(line.split(maxsplit=1)[1].strip(), [])
        elif line.startswith("BITS ") and current is not None:
            current.append(line.split()[1:])
    return traces


def compare(
    document: SystemDocument,
    root: str | Path,
    *,
    generate: bool = True,
    scenarios: list[Scenario] | None = None,
    timeout: int = 900,
) -> DifferentialResult:
    """Runs every scenario through the interpreter and through the crate.

    `generate=False` leaves whatever Rust is already at `root` alone and only
    builds and compares it. That exists so a test can SABOTAGE the generated
    code and require this to notice -- a check that has never been seen to
    fail is a check nobody has any reason to believe, and this one replaces
    exactly such a check.

    Raises `DifferentialError` when the comparison cannot be made at all, and
    `GraphError` when the graph cannot be interpreted (a block written as raw
    Rust has no arithmetic this can predict, so there is nothing to compare
    against).
    """
    # What the document is missing is asked before what the machine is
    # missing, so "there is nothing here to check" reads as itself rather than
    # as "install a toolchain and find out".
    graph = document.blocks
    if graph is None or not graph.blocks:
        raise DifferentialError(
            "this document has no block diagram, so there is no generated "
            "control law to compare against")
    chosen = document.scenarios if scenarios is None else scenarios
    if not chosen:
        raise DifferentialError(
            "this document has no scenarios, so there is nothing to drive the "
            "generated code with -- which is the defect this check exists to "
            "close, not a reason to pass")
    if CARGO is None:
        raise DifferentialError("cargo not on PATH")

    from model_based.project import _verified_machine

    kinds = document.catalogue()
    machine = _verified_machine(document)
    period = document.control_period()

    # Both sides are driven from the SAME numbers: the inputs are read back
    # out of the interpreter's own trace (`in:<port>`) rather than
    # re-evaluated here. Re-evaluating them would be a second implementation
    # of "round the stimulus to f32 at each step", and the first divergence it
    # produced would be about this file rather than about the model.
    frames: list[tuple[Scenario, list[list[float]]]] = []
    expected: dict[str, dict[str, list[str]]] = {}
    for scenario in chosen:
        trace = run_scenario(graph, scenario, period=period, kinds=kinds,
                             machine=machine)
        frames.append((scenario, [
            [trace.series[f"in:{name}"][step] for name in graph.inputs]
            for step in range(len(trace.t))
        ]))
        # An output port nothing drives never appears in the trace, and
        # reading it raises `KeyError: 'command'` -- which is a true statement
        # about a dict and tells nobody what is wrong with their model.
        undriven = [name for name in graph.outputs if name not in trace.series]
        if undriven:
            raise DifferentialError(
                f"nothing is connected to output port(s) "
                f"{', '.join(undriven)}, so the model produces no value there "
                f"to compare the generated code against")
        expected[scenario.id] = {
            name: [bits(v) for v in trace.series[name]] for name in graph.outputs
        }

    root = Path(root)
    if generate:
        write_project(document, root)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / f"{HARNESS}.rs").write_text(
        _harness(document, frames), encoding="utf-8")

    done = _cargo(root, "test", "--offline", "--test", HARNESS, "--", "--nocapture",
                  timeout=timeout)
    if done.returncode != 0:
        raise DifferentialError(
            "the generated crate did not build or run:\n"
            + (done.stdout[-4000:] + done.stderr[-4000:]).strip())
    traces = _parse(done.stdout)

    comparisons = []
    for scenario in chosen:
        rows = traces.get(scenario.id)
        if rows is None:
            raise DifferentialError(
                f"the crate printed nothing for scenario {scenario.id!r}; "
                f"cargo said:\n{done.stdout[-2000:]}")
        want = expected[scenario.id]
        steps = len(want[graph.outputs[0]])
        if len(rows) != steps:
            raise DifferentialError(
                f"scenario {scenario.id!r}: the model ran {steps} step(s) and "
                f"the crate printed {len(rows)}; the two are not comparing the "
                f"same run")
        got = {name: [row[i] for row in rows] for i, name in enumerate(graph.outputs)}
        divergences = tuple(
            Divergence(scenario.id, step, name, want[name][step], got[name][step])
            for step in range(steps)
            for name in graph.outputs
            if want[name][step] != got[name][step]
        )
        comparisons.append(ScenarioComparison(
            id=scenario.id, steps=steps, signals=tuple(graph.outputs),
            expected=want, actual=got, divergences=divergences))
    return DifferentialResult(comparisons=tuple(comparisons), root=root)


def _cargo(root: Path, *args: str, timeout: int) -> subprocess.CompletedProcess:
    """Cargo, run IN the crate directory and into the shared target directory.

    The working directory matters for the same reason it does in `verify.py`:
    `.cargo/config.toml` is read from the working directory's ancestors and
    nowhere else. The shared target directory matters because otherwise every
    document recompiles `libm` and the block-diagram check costs more than the
    firmware build it sits beside.
    """
    from model_based.verify import shared_target

    # `compare` refuses before it reaches here, but that is an invariant
    # spanning two functions and a type checker cannot see it. Stating it
    # locally costs a line and turns "None is not a program" into a sentence.
    if CARGO is None:
        raise DifferentialError("cargo not on PATH")

    environment = dict(os.environ)
    environment["CARGO_TARGET_DIR"] = str(shared_target())
    return subprocess.run(
        [CARGO, *args], cwd=root, capture_output=True, text=True,
        timeout=timeout, env=environment,
    )


def report(result: DifferentialResult) -> str:
    """The comparison as text, with the first divergence in each scenario named.

    Only the first per scenario, in full: a wrong gain diverges at every step
    after the first and printing six hundred lines of it buries the one number
    that says where it started.
    """
    lines: list[str] = []
    for comparison in result.comparisons:
        mark = "OK  " if comparison.ok else "FAIL"
        lines.append(f"  {mark}  {comparison.id}  "
                     f"{comparison.steps} step(s) x {len(comparison.signals)} signal(s)")
        if comparison.first is not None:
            lines.append(f"        {comparison.first}")
            rest = len(comparison.divergences) - 1
            if rest:
                lines.append(f"        and {rest} further divergence(s)")
        elif comparison.constant:
            lines.append(f"        note: never moved, so agreement here proves "
                         f"nothing: {', '.join(comparison.constant)}")
    total = len(result.comparisons)
    passed = sum(1 for c in result.comparisons if c.ok)
    lines.append(f"\n{passed}/{total} scenario(s) match the compiled crate "
                 f"bit-for-bit, over {result.steps} step(s)")
    if not result.divergences and not result.moved:
        lines.append(
            "\nerror: not one compared signal changed value in any scenario, "
            "so every frame agreeing says only that both sides computed a "
            "constant. Give a scenario a stimulus that makes an output move.")
    return "\n".join(lines) + "\n"

