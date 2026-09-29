"""One document, several realisations, and the claim that they behave alike.

The project's premise is that a model can be realised more than one way. It is
realised six ways here -- as a native binary, as a WebAssembly module cargo
built, as a WebAssembly module Python emitted with no compiler at all, as
firmware on a part, as a pod in a mesh, and as whatever the browser drives --
and each of those is already compared against the model's own interpreter. So
pairwise agreement between them FOLLOWS: if every substrate matches the oracle,
they match each other. This module does not add a logical guarantee, and
pretending otherwise would be the kind of claim the rest of this project
exists to avoid.

What it adds is two things a stack of separate green ticks does not give you:

  PROVENANCE. One report, one document digest, and the telemetry digest each
  substrate produced from it. Four passing test files prove four things about
  four artefacts built at four times; this proves one thing about one document.
  Configuration drift -- a mesh still running last week's image -- shows up as
  a digest that does not match, which no per-substrate check can see.

  COVERAGE, stated rather than assumed. Every substrate here is optional: no
  board, no cluster, no browser, no compiler. A suite where all of them skip is
  green and vacuous. This reports which ones ran, and refuses to call a result
  agreement when fewer than two did.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from model_based.project import SystemDocument
from model_based.verify import (
    Report,
    cobs_encode,
    default_script,
    document_digest,
    Step,
)

#: Substrates, in the order a report lists them: cheapest and most abstract
#: first, most physical last.
SUBSTRATES = ("oracle", "host", "wasm", "wasm-direct", "virtual", "renode",
              "browser", "mesh", "mcu")


@dataclass
class Observation:
    """What one realisation of the model actually said."""

    substrate: str
    frames: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    seconds: float = 0.0
    skipped: str = ""
    error: str = ""

    @property
    def ran(self) -> bool:
        return not self.skipped and not self.error

    @property
    def digest(self) -> str:
        """A digest of the DECODED telemetry, not of the bytes.

        Transports frame differently and legitimately: the mesh's stream is
        reconstructed from a log, the browser's arrives over a socket, the
        part's over a USB endpoint. The claim being compared is behaviour, so
        the comparison is made after decoding -- each substrate's own byte-level
        check having already happened where it belongs.
        """
        return hashlib.sha256(
            json.dumps(self.frames, sort_keys=True).encode()
        ).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        return {
            "substrate": self.substrate, "ran": self.ran, "frames": len(self.frames),
            "digest": self.digest if self.ran else "", "detail": self.detail,
            "seconds": round(self.seconds, 2), "skipped": self.skipped,
            "error": self.error,
        }


def _timed(substrate: str, work: Callable[[], tuple[list[dict], str]]) -> Observation:
    start = time.monotonic()
    try:
        frames, detail = work()
        return Observation(substrate, frames, detail, time.monotonic() - start)
    except _Skip as skip:
        return Observation(substrate, skipped=str(skip), seconds=time.monotonic() - start)
    except Exception as exc:  # noqa: BLE001 - a substrate failing is a result
        return Observation(substrate, error=f"{type(exc).__name__}: {exc}",
                           seconds=time.monotonic() - start)


class _Skip(Exception):
    """This substrate is not available here, which is not a failure."""


def _rows_from(report: Report, substrate: str) -> tuple[list[dict], str]:
    """The observed telemetry out of a verification ledger."""
    failed = [s for s in report.stages if not s.ok]
    behaviour = next((s for s in report.stages if s.name == "behaviour"), None)
    if behaviour is None:
        behaviour = next((s for s in report.stages if s.name == "declared"), None)
    if behaviour is None:
        detail = failed[0].detail if failed else "no behaviour stage ran"
        raise _Skip(f"{substrate} stopped before it could answer: {detail[:120]}")
    rows = behaviour.evidence.get("rows", [])
    return [row["observed"] for row in rows if row["observed"] is not None], behaviour.detail


# --------------------------------------------------------------------------
# The substrates
# --------------------------------------------------------------------------


def observe_oracle(document: SystemDocument) -> Observation:
    """The model, interpreted. Every other row is compared against this."""
    def work():
        assert document.device is not None
        steps = default_script(document, document.device)
        frames = [frame for step in steps for frame in step.expected]
        return frames, f"{len(frames)} frames from {len(steps)} steps"
    return _timed("oracle", work)


def observe_host(document: SystemDocument) -> Observation:
    """The generated simulator, as a native process over a pipe."""
    def work():
        from model_based.verify import CARGO, artifact, build_pipeline, build_root, cobs_decode
        from model_based.verify import compare_observed

        if CARGO is None:
            raise _Skip("cargo is not on PATH")
        assert document.device is not None
        _report, _image, steps = build_pipeline(document)
        simulator = artifact(build_root(document, document.device), "sim")
        if not simulator.exists():
            raise _Skip(
                "the host simulator was not built; run `cargo build` in the "
                "generated crate to see why")
        stream = b"".join(step.frame for step in steps)
        # The deterministic clock, for the same reason `verify` asks for it:
        # on a wall clock the number of timer frames between two of the
        # script's is a fact about how fast this process happened to run, and
        # a digest over that compares nothing.
        proc = subprocess.run([str(simulator), "--clock=stream"], input=stream,
                              capture_output=True, timeout=120)
        _ok, rows = compare_observed(document, document.device, steps, proc.stdout)
        return ([row["observed"] for row in rows if row["observed"] is not None],
                f"{len(proc.stdout)} bytes from {simulator.name}")
    return _timed("host", work)


def drive_wasm(module: bytes, stream: bytes,
               imports: dict[str, Callable[..., float]] | None = None) -> bytes:
    """Runs a generated module over an input stream and returns what it said.

    The whole host side of the ABI, and it is this short on purpose: one byte
    in per call, one `static` buffer out, no allocator and no glue. The three
    lines of JavaScript in `editor.html` that do the same job are the reason
    `wasm-bindgen` is not a dependency of this project.

    `push_stream` rather than `push`, because the frame delimiter is the clock:
    the rule lives in the generated Rust, so this driver and the page's driver
    cannot implement it differently.

    `imports` supplies the `env` maths a directly emitted module may ask for --
    `wasm_emit.host_math()`, normally. The cargo-built module links `libm` and
    imports nothing, which is why this stays optional and defaults to none
    rather than becoming a second driver.
    """
    import wasmtime

    engine = wasmtime.Engine()
    store = wasmtime.Store(engine)
    compiled = wasmtime.Module(engine, module)
    bound = imports or {}
    missing = [item.name for item in compiled.imports if item.name not in bound]
    if missing:
        # Named here rather than left to wasmtime, which reports an arity
        # mismatch on slot 0 and nothing about which function is absent.
        raise RuntimeError(
            f"the module imports {', '.join(missing)} and no binding was given")
    instance = wasmtime.Instance(store, compiled, [
        wasmtime.Func(store, item.type, bound[item.name])
        for item in compiled.imports
    ])
    exports = instance.exports(store)
    memory = exports["memory"]
    out_ptr = exports["out_ptr"](store)

    said = bytearray()

    def drain(count: int) -> None:
        if count:
            said.extend(memory.read(store, out_ptr, out_ptr + count))

    drain(exports["start"](store))
    for byte in stream:
        drain(exports["push_stream"](store, byte))
    if exports["overflowed"](store):
        # Louder than a short answer that looks like a model which stopped.
        raise RuntimeError(
            "the module's output buffer overflowed; the capture is truncated")
    return bytes(said)


def observe_wasm(document: SystemDocument) -> Observation:
    """The generated crate as a WebAssembly module, in a runtime.

    Under `wasmtime` rather than under a browser, deliberately. The browser job
    in CI is `if: github.event_name != 'pull_request'`, so a substrate that
    needed Playwright would never gate a pull request -- which is most of what
    a substrate is for.

    The honest limit, said here rather than discovered later: this proves that
    THE MODULE matches the model. It does not prove that the editor's
    hand-written JavaScript drives it correctly. That claim belongs to a
    browser test, and one substrate covering both would be a pleasing sentence
    and a false one.
    """
    def work():
        from model_based.verify import (
            CARGO, WASM_TARGET, artifact, build_pipeline, build_root,
            compare_observed, installed_targets,
        )

        try:
            import wasmtime  # noqa: F401
        except ImportError:
            raise _Skip("wasmtime is not installed") from None
        if CARGO is None:
            raise _Skip("cargo is not on PATH")
        if WASM_TARGET not in installed_targets():
            raise _Skip(f"{WASM_TARGET} not installed")
        assert document.device is not None

        # Stopped at the module: the chip build is a minute of work this
        # substrate has no use for, and on a machine without the part's
        # toolchain it is a minute of failing at something unrelated.
        report, _image, steps = build_pipeline(
            document, wasm=True, stop_after="build-wasm")
        built = next((s for s in report.stages if s.name == "build-wasm"), None)
        if built is None or not built.ok:
            detail = built.detail if built is not None else "the build stopped earlier"
            raise _Skip(f"the module was not built: {detail[:120]}")
        module = artifact(build_root(document, document.device), "wasm.wasm")
        said = drive_wasm(module.read_bytes(),
                          b"".join(step.frame for step in steps))
        _ok, rows = compare_observed(document, document.device, steps, said)
        return ([row["observed"] for row in rows if row["observed"] is not None],
                f"{len(said)} bytes from a {module.stat().st_size:,}-byte module")
    return _timed("wasm", work)


def observe_wasm_direct(document: SystemDocument) -> Observation:
    """The document compiled to WebAssembly by Python, with no compiler at all.

    The point of this row is what it does NOT need. Every other substrate that
    executes the model needs cargo -- and on a machine without it the matrix
    has the oracle in it and nothing else, which is a report that agrees with
    itself and proves nothing. This one needs a WebAssembly runtime and the
    standard library, so a contributor with neither Rust nor a board still
    gets two rows and a real comparison.

    What it is NOT is a check on the cargo build. `wasm_emit` is a second
    implementation of the model's semantics, and this row says it agrees with
    the MODEL. That it also agrees with the compiled crate byte for byte is a
    separate and sharper claim, and it lives in `tests/test_wasm_direct.py`
    where the toolchain that can answer it is a stated precondition.
    """
    def work():
        from model_based.verify import compare_observed
        from model_based.wasm_emit import emit_module, host_math

        try:
            import wasmtime  # noqa: F401
        except ImportError:
            raise _Skip("wasmtime is not installed") from None
        assert document.device is not None

        module = emit_module(document)
        steps = default_script(document, document.device)
        said = drive_wasm(module, b"".join(step.frame for step in steps),
                          imports=host_math())
        _ok, rows = compare_observed(document, document.device, steps, said)
        return ([row["observed"] for row in rows if row["observed"] is not None],
                f"{len(said)} bytes from a {len(module):,}-byte module "
                f"emitted without a compiler")
    return _timed("wasm-direct", work)


def observe_virtual(document: SystemDocument) -> Observation:
    """The flashing path, end to end, against a device that is only bytes."""
    def work():
        from model_based.verify import CARGO, verify

        if CARGO is None:
            raise _Skip("cargo is not on PATH")
        return _rows_from(verify(document), "virtual")
    return _timed("virtual", work)


def observe_renode(document: SystemDocument, chip: str = "stm32f407vg") -> Observation:
    """The payload deployed into an emulated part, over the loader, and asked.

    The row that answers for the SECOND deployment shape. Everywhere else in
    this table the model IS the firmware: a crate is generated, compiled and
    written whole. Here a model-independent host firmware is already running,
    and the model arrives as a wasm payload written into a flash slot over the
    same link the telemetry comes back on.

    So what this row can catch that no other one can is the loader: a chunk
    written at the wrong offset, a CRC computed over the wrong extent, a
    module that instantiates and then disagrees. `wasm-direct` proves the
    module is right and says nothing about how it got there; `mcu` proves a
    part can be flashed and says nothing about doing it without a reset.

    Under an emulator rather than on a board, and the difference is not
    cosmetic. Renode executes real instructions, so the interpreter, the
    protocol and the arithmetic are genuinely exercised. Its flash is a
    `MappedMemory`: it accepts a write whatever the controller's lock bits say
    and never asserts BSY. A missing unlock or a missing erase therefore
    passes HERE and fails on a desk, which is why `HARDWARE.md` step 9 exists
    and why this row must never be read as "the part works".

    Determinism comes from the loader's stream clock, not from the emulator.
    """
    def work():
        from model_based.verify import compare_observed, exchange

        try:
            from model_based import renode as renode_module
            from model_based import wasm_host
            from model_based.payload import pack_payload
            from model_based.payload_loader import LoaderLink, PayloadLoader
            from model_based.wasm_emit import emit_module
        except ImportError as exc:
            raise _Skip(f"this build has no Renode path: {exc}") from None

        if renode_module.renode_binary() is None:
            raise _Skip("renode not on PATH")
        assert document.device is not None

        try:
            host = wasm_host.build_host(chip)
        except Exception as exc:
            # Reported rather than raised: a host firmware that will not build
            # is a fact about this machine's toolchain, and the phrase below is
            # the one CI greps for when the toolchain was supposed to be there.
            raise _Skip(f"the host firmware was not built: {exc}") from None

        module = emit_module(document)
        blob = pack_payload(document, document.device, module)
        steps = default_script(document, document.device)

        with renode_module.Renode.start(host.elf) as emulation:
            link = LoaderLink(emulation.link())
            loader = PayloadLoader(link)
            hello = loader.hello()
            attested = loader.deploy(blob, clock="stream")
            # The attestation, checked here rather than trusted: the part
            # hashed its own flash, and it must be this module.
            mine = hashlib.sha256(module).hexdigest()
            if attested.payload_sha256 != mine:
                raise RuntimeError(
                    f"the part holds {attested.payload_sha256}, this module "
                    f"is {mine}: the payload that landed is not the one sent")
            said = exchange(link, steps)

        _ok, rows = compare_observed(document, document.device, steps, said)
        return ([row["observed"] for row in rows if row["observed"] is not None],
                f"{len(said)} bytes from a {len(blob):,}-byte payload on "
                f"{hello.chip} under Renode, host firmware "
                f"{host.elf_sha256[:12]}")
    return _timed("renode", work)


def observe_mcu(document: SystemDocument, port: str) -> Observation:
    """A part, flashed and interrogated over its own serial link."""
    def work():
        from model_based.verify import CARGO, verify

        if CARGO is None:
            raise _Skip("cargo is not on PATH")
        if not Path(port).exists():
            raise _Skip(f"no device at {port}")
        return _rows_from(verify(document, port=port), "mcu")
    return _timed("mcu", work)


def observe_mesh(document: SystemDocument, namespace: str = "mbse") -> Observation:
    """Pods in a service mesh, over two authorised hops."""
    def work():
        import shutil

        from model_based.k8s import Kubectl, verify_mesh

        binary = shutil.which("kubectl")
        if binary is None:
            raise _Skip("kubectl is not on PATH")
        client = Kubectl(binary=binary, namespace=namespace)
        if not client.reachable():
            raise _Skip(f"no cluster with namespace {namespace!r}")
        return _rows_from(verify_mesh(document, namespace=namespace, kubectl=client),
                          "mesh")
    return _timed("mesh", work)


def observe_browser(document: SystemDocument, base_url: str | None = None) -> Observation:
    """The editor, driven as a person drives it, flashing over the bridge."""
    def work():
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise _Skip("playwright is not installed") from None

        import os
        import socket
        import sys

        started = None
        url = base_url
        if url is None:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            root = Path(__file__).resolve().parents[2]
            started = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "model_based.service:app",
                 "--port", str(port), "--log-level", "warning"],
                env=dict(os.environ, PYTHONPATH=str(root / "src")),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            url = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        break
                except OSError:
                    if started.poll() is not None:
                        raise _Skip("the service would not start") from None
                    time.sleep(0.2)
            else:
                started.terminate()
                raise _Skip("the service did not come up")

        try:
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch()
                except Exception as exc:  # noqa: BLE001
                    raise _Skip(f"no browser: {str(exc)[:60]}") from None
                page = browser.new_page()
                page.goto(f"{url}/editor", wait_until="networkidle")
                page.wait_for_timeout(800)
                # The document under test, not whatever the editor last held.
                page.evaluate(
                    "(doc) => { state.doc = doc; state.tab = 'device'; render(); }",
                    json.loads(json.dumps(_as_dict(document))),
                )
                page.wait_for_timeout(300)
                page.click("button:has-text('Verify (virtual device)')")
                page.wait_for_function("() => state.ledger && !state.ledger.running",
                                       timeout=600_000)
                rows = page.evaluate(
                    "() => (state.ledger.stages.find(s => s.name === 'behaviour')"
                    " || {evidence:{}}).evidence.rows || []"
                )
                browser.close()
        finally:
            if started is not None:
                started.terminate()
                started.wait(timeout=10)
        if not rows:
            raise _Skip("the editor produced no behaviour rows")
        return ([row["observed"] for row in rows if row["observed"] is not None],
                f"{len(rows)} frames through the editor")
    return _timed("browser", work)


def canonical_frames(
    document: SystemDocument, frames: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Coerces each field to the type the MODEL declares for it.

    Necessary because a substrate's transport can change how a value is
    spelled without changing what it is. JavaScript has a single number type,
    so a telemetry field of `0.0` arrives back from the browser as `0`, and a
    digest over the raw values then reports a difference that is not one.

    Comparing values directly hides it the other way: Python holds `0 == 0.0`,
    so the per-substrate check passes and the digests still differ. The way out
    is not to relax the digest but to say what the value IS -- and the model
    already does: `pos` is an `f32` everywhere, whatever carried it.
    """
    system, binding = document.channels, document.device
    if system is None or binding is None or binding.telemetry is None:
        return frames
    channel = system.channels_by_name().get(binding.telemetry.channel)
    if channel is None:
        return frames
    message = system.types_by_name()[channel.type]
    kinds = {f.name: f.ty for f in message.fields}

    def coerce(name: str, value: Any) -> Any:
        kind = kinds.get(name)
        if kind is None or value is None:
            return value
        if kind == "bool":
            return bool(value)
        if kind in ("f32", "f64"):
            return float(value)
        return int(value)

    return [{k: coerce(k, v) for k, v in frame.items()} for frame in frames]


def _as_dict(document: SystemDocument) -> dict[str, Any]:
    from model_based.project import document_to_dict

    return document_to_dict(document)


# --------------------------------------------------------------------------
# The matrix
# --------------------------------------------------------------------------


@dataclass
class Equivalence:
    document_sha256: str
    observations: list[Observation]

    @property
    def ran(self) -> list[Observation]:
        return [o for o in self.observations if o.ran]

    @property
    def agree(self) -> bool:
        return len({o.digest for o in self.ran}) == 1

    @property
    def vacuous(self) -> bool:
        """Fewer than two realisations answered, so there is nothing to compare.

        Reported rather than passed. A matrix with one row in it agrees with
        itself, and calling that agreement is how a suite goes green while
        checking nothing.
        """
        return len(self.ran) < 2

    def disagreements(self) -> list[tuple[str, str]]:
        digests: dict[str, str] = {}
        for observation in self.ran:
            digests.setdefault(observation.digest, observation.substrate)
        if len(digests) < 2:
            return []
        baseline = self.ran[0].digest
        return [(o.substrate, o.digest[:12]) for o in self.ran if o.digest != baseline]

    def as_dict(self) -> dict[str, Any]:
        return {
            "document_sha256": self.document_sha256,
            "agree": self.agree and not self.vacuous,
            "vacuous": self.vacuous,
            "ran": [o.substrate for o in self.ran],
            "observations": [o.as_dict() for o in self.observations],
        }

    def table(self) -> str:
        width = max(len(o.substrate) for o in self.observations)
        lines = [f"{'substrate':<{width}}  frames  telemetry digest  status"]
        for observation in self.observations:
            if observation.skipped:
                status = f"skipped: {observation.skipped}"
                digest = "-" * 16
                frames = "-"
            elif observation.error:
                status = f"error: {observation.error[:60]}"
                digest = "-" * 16
                frames = "-"
            else:
                agrees = (not self.ran or observation.digest == self.ran[0].digest)
                status = "agrees" if agrees else "DIFFERS"
                digest = observation.digest[:16]
                frames = str(len(observation.frames))
            lines.append(
                f"{observation.substrate:<{width}}  {frames:>6}  {digest}  {status}"
            )
        return "\n".join(lines)


def equivalence(
    document: SystemDocument,
    *,
    substrates: tuple[str, ...] = SUBSTRATES,
    port: str | None = None,
    namespace: str = "mbse",
    base_url: str | None = None,
) -> Equivalence:
    """Runs the same exchange on every requested realisation of one document."""
    runners: dict[str, Callable[[], Observation]] = {
        "oracle": lambda: observe_oracle(document),
        "host": lambda: observe_host(document),
        "wasm": lambda: observe_wasm(document),
        "wasm-direct": lambda: observe_wasm_direct(document),
        "virtual": lambda: observe_virtual(document),
        "renode": lambda: observe_renode(document),
        "browser": lambda: observe_browser(document, base_url),
        "mesh": lambda: observe_mesh(document, namespace),
        "mcu": lambda: (
            observe_mcu(document, port) if port
            else Observation("mcu", skipped="no --port given")
        ),
    }
    observations = [runners[name]() for name in SUBSTRATES if name in substrates]
    # Normalised against the model's own field types before anything is
    # digested, so that a transport's idea of how to spell a number is not
    # mistaken for a difference in what the model did.
    for observation in observations:
        observation.frames = canonical_frames(document, observation.frames)
    return Equivalence(document_digest(document), observations)
