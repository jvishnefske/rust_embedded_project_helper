"""End-to-end verification: from the document to bytes on a part, and back.

The point of this module is a CHAIN OF EVIDENCE. Each stage records a digest of
what it produced, and the next stage records a digest of what it consumed, so
"the firmware on the device is the model in the editor" stops being a hope and
becomes something you can read off a report:

    document  sha256  ->  sources sha256  ->  ELF sha256
              ->  image md5  ==  the digest the DEVICE computed of its own flash
              ->  telemetry bytes  ==  the bytes the model says it should send

The last link is the one that matters and the one usually missing. Flashing
tools stop at "wrote 76,880 bytes, verified" -- which proves the transfer, not
the program. Here the flashed device is then TALKED TO: the modelled events are
sent, and what comes back is compared against the same model interpreted in
Python. A codegen bug that a compiler cannot see shows up as a mismatch here.

The honest limit is stated in every report. Against the virtual device, what
runs is a HOST BUILD of the generated firmware -- the same app, machine and
wire format, with the UART replaced by a pipe. The image is still built and
still flashed and still verified by digest, but the bytes executed are not the
RISC-V ones. Only a real board closes that last gap, and the report says which
kind of device answered.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from model_based.channels import MessageType
from model_based.device import (
    architecture,
    DeviceBinding,
    DeviceRun,
    device_to_dict,
    identify_magic,
    validate_device,
)
from model_based.esp_image import Image, build_image
from model_based.esp_rom import (
    Application,
    FlashError,
    Flasher,
    Link,
    SerialLink,
    VirtualDevice,
    VirtualLink,
)
from model_based.codegen_wasm import (
    ABI as WASM_ABI,
    WASM_TARGET,
    wasm_exports,
)
from model_based.firmware import firmware_sources
from model_based.project import SystemDocument, document_to_dict, validate_document

CARGO = os.environ.get("CARGO") or shutil.which("cargo")


@dataclass
class Stage:
    """One link. ``evidence`` is what the next stage checks against."""

    name: str
    title: str
    ok: bool
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "title": self.title, "ok": self.ok,
            "detail": self.detail, "evidence": self.evidence,
            "seconds": round(self.seconds, 3),
        }


@dataclass
class Report:
    stages: list[Stage] = field(default_factory=list)
    device_kind: str = "none"

    @property
    def ok(self) -> bool:
        return all(stage.ok for stage in self.stages)

    @property
    def uncompared(self) -> list["Stage"]:
        """Stages that could not honestly be scored either way.

        Distinct from a failure and distinct from a pass. `checks.py` settled
        this argument for the model side -- a check nothing ran against is
        not a pass -- and a verification that compared nothing is the same
        claim one layer down, so it must not report VERIFIED and must not
        exit zero into somebody's CI.
        """
        return [s for s in self.stages if s.evidence.get("compared") is False]

    def add(self, stage: Stage) -> Stage:
        self.stages.append(stage)
        return stage

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "compared": not self.uncompared,
            "device_kind": self.device_kind,
            "stages": [s.as_dict() for s in self.stages],
        }


def digest(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def document_digest(document: SystemDocument) -> str:
    """A digest of the document itself, so the chain starts at what was edited."""
    return digest(json.dumps(document_to_dict(document), sort_keys=True))


def sources_digest(sources: dict[str, str]) -> str:
    joined = "".join(f"{name}\0{sources[name]}\0" for name in sorted(sources))
    return digest(joined)


def shared_target() -> Path:
    """One target directory for every model this deployment builds.

    Dependencies are the overwhelming majority of a build -- esp-hal and its
    graph -- and they do not vary with the model. Giving each document its own
    target directory made every new model recompile all of it: measured at 23
    seconds for a model this machine had never seen, on an already-warm cargo
    registry. In a hosted deployment that is what every user waits before their
    first flash, and it is the whole of the gap between this and an installer
    that ships prebuilt images.

    Two consequences worth being explicit about. Cargo locks a target
    directory, so concurrent builds SERIALISE rather than corrupt each other --
    fine for a small deployment, a queue for a large one. And two documents can
    share a crate name, so the leaf artefacts collide; they are copied out per
    document below rather than read from here.
    """
    override = os.environ.get("MBSE_TARGET_DIR")
    root = Path(override) if override else (
        Path(tempfile.gettempdir()) / "model-based-firmware" / "_shared-target"
    )
    root.mkdir(parents=True, exist_ok=True)
    return root


def installed_targets() -> set[str]:
    """The Rust targets rustup has here, or an empty set if it cannot say.

    Asked rather than assumed, so "wasm32-unknown-unknown not installed" is a
    sentence somebody can act on instead of four hundred lines of cargo
    complaining about a missing `core`.
    """
    try:
        done = subprocess.run(["rustup", "target", "list", "--installed"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return set()
    if done.returncode != 0:
        return set()
    return {line.strip() for line in done.stdout.splitlines() if line.strip()}


def artifact(root: Path, name: str) -> Path:
    """Where a built binary is kept for THIS document.

    Copied out of the shared target directory, because the next model to build
    may carry the same crate name and would otherwise overwrite it.
    """
    return root / "artifacts" / name


def _collect(root: Path, built: Path, name: str) -> Path:
    destination = artifact(root, name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(built, destination)
    return destination


def build_roots_dir() -> Path:
    return Path(tempfile.gettempdir()) / "model-based-firmware"


def prune_build_roots(keep: int = 24) -> list[Path]:
    """Drops the least recently used per-model directories.

    They accumulate one per distinct document, forever, and a hosted instance
    serving many models fills its disk with them -- which is not a hypothetical:
    it happened here, and cargo reported it as a compile error rather than as a
    full disk, which is the confusing way round.

    Only the per-model directories go. The shared target directory is the
    expensive one to rebuild and is never pruned by this.
    """
    parent = build_roots_dir()
    if not parent.exists():
        return []
    candidates = [
        path for path in parent.iterdir()
        if path.is_dir() and not path.name.startswith("_")
    ]
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    dropped = []
    for path in candidates[keep:]:
        shutil.rmtree(path, ignore_errors=True)
        dropped.append(path)
    return dropped


def build_root(document: SystemDocument, binding: DeviceBinding) -> Path:
    """A stable directory per (document, binding).

    Stable rather than temporary because the first build of an esp-hal project
    is a minute of compiling and the tenth should not be. Keyed by content, so
    a changed model never reuses another model's artefacts.
    """
    key = digest(document_digest(document) + json.dumps(device_to_dict(binding), sort_keys=True))
    root = build_roots_dir() / key[:16]
    root.mkdir(parents=True, exist_ok=True)
    # Touched on every use, so pruning below drops the least recently used
    # rather than the oldest-created.
    os.utime(root, None)
    return root


def write_firmware(document: SystemDocument, binding: DeviceBinding) -> tuple[Path, dict[str, str]]:
    sources = firmware_sources(document, binding)
    root = build_root(document, binding)
    for name, text in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Only write what changed: cargo decides what to rebuild from mtimes,
        # and rewriting an identical file rebuilds the world for nothing.
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
    return root, sources


def esp_environment() -> dict[str, str]:
    """The environment espup asks you to source, read rather than sourced.

    `~/export-esp.sh` sets a PATH entry for the Xtensa GCC and a LIBCLANG_PATH.
    Parsing it beats telling a person to remember a shell command before every
    build, and beats hard-coding paths that move with each toolchain release.
    """
    environment = dict(os.environ)
    # A build timestamp is the only thing that stops the same sources
    # producing the same binary. `esp-bootloader-esp-idf` stamps one into the
    # application descriptor and, like most build scripts that do, honours
    # SOURCE_DATE_EPOCH instead when it is set.
    #
    # Without this, two clean builds of an identical document differ by
    # exactly one byte -- the tens digit of the seconds -- and the evidence
    # chain below stops being CHECKABLE: you can still read the ELF digest off
    # the report, but you can no longer re-derive it from the document and
    # confirm that nothing else got in. A caller who wants a real timestamp
    # can still set the variable themselves.
    environment.setdefault("SOURCE_DATE_EPOCH", "0")
    export = Path.home() / "export-esp.sh"
    if not export.exists():
        return environment
    for line in export.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        name, _, value = line[len("export "):].partition("=")
        value = value.strip().strip('"')
        # The file writes PATH as "...new...:$PATH"; expand against ours.
        value = value.replace("$PATH", environment.get("PATH", ""))
        environment[name.strip()] = value
    return environment


def _cargo(
    root: Path, *args: str, timeout: int = 900, build_std: bool = False,
    toolchain: str | None = None,
) -> subprocess.CompletedProcess:
    """Runs cargo IN the project directory, not with `--manifest-path`.

    `.cargo/config.toml` is read from the working directory's ancestors and
    nowhere else, so `--manifest-path` silently drops the linker-script flag
    the firmware needs and the failure arrives as an undefined symbol.
    """
    environment = esp_environment()
    environment["CARGO_TARGET_DIR"] = str(shared_target())
    if build_std:
        # Only for the chip target. The Xtensa toolchain ships no precompiled
        # `core` for it, and setting this in `.cargo/config.toml` instead would
        # apply it to the host build too, where rebuilding `core` collides with
        # the copy `std` already contains.
        environment["CARGO_UNSTABLE_BUILD_STD"] = "core"
    if toolchain is not None:
        # Beats `rust-toolchain.toml`, which is the point. An Xtensa binding
        # pins `channel = "esp"` for the whole directory, and the forked
        # toolchain ships no `wasm32-unknown-unknown` std -- so a wasm build in
        # a crate generated for an ESP32-S3 fails on a missing `core` and says
        # nothing about wasm. Overriding it is also the honest default: a
        # browser artefact should not need a vendor's fork of Rust, which is
        # the same lesson `test_the_host_does_not_need_the_chip_toolchain`
        # already encodes about the host simulator.
        environment["RUSTUP_TOOLCHAIN"] = toolchain
    return subprocess.run(
        [CARGO, *args], cwd=root, capture_output=True, text=True, timeout=timeout,
        env=environment,
    )


# --------------------------------------------------------------------------
# The exchange script: what to say to the device, and what it should say back
# --------------------------------------------------------------------------


def cobs_encode(payload: bytes) -> bytes:
    out = bytearray([0])
    code_index, code = 0, 1
    for byte in payload:
        if byte == 0:
            out[code_index] = code
            code_index = len(out)
            out.append(0)
            code = 1
        else:
            out.append(byte)
            code += 1
            if code == 0xFF:
                out[code_index] = code
                code_index = len(out)
                out.append(0)
                code = 1
    out[code_index] = code
    out.append(0)
    return bytes(out)


def cobs_decode(payload: bytes) -> bytes:
    out = bytearray()
    index = 0
    while index < len(payload):
        code = payload[index]
        if code == 0:
            return bytes(out)
        index += 1
        run = code - 1
        out += payload[index:index + run]
        index += run
        if code != 0xFF and index < len(payload):
            out.append(0)
    return bytes(out)


_STRUCT = {
    "bool": "?", "u8": "B", "i8": "b", "u16": "H", "i16": "h",
    "u32": "I", "i32": "i", "u64": "Q", "i64": "q", "f32": "f", "f64": "d",
}


def encode_message(message: MessageType, values: dict[str, Any]) -> bytes:
    import struct

    out = bytearray()
    for f in message.fields:
        items = values.get(f.name, 0)
        items = items if isinstance(items, (list, tuple)) else [items] * f.count
        for item in items[:f.count]:
            out += struct.pack("<" + _STRUCT[f.ty], item if f.ty != "bool" else bool(item))
    return bytes(out)


def decode_message(message: MessageType, payload: bytes) -> dict[str, Any]:
    import struct

    values: dict[str, Any] = {}
    offset = 0
    for f in message.fields:
        items = []
        for _ in range(f.count):
            (item,) = struct.unpack_from("<" + _STRUCT[f.ty], payload, offset)
            offset += f.wire_size // f.count
            items.append(item)
        values[f.name] = items[0] if f.count == 1 else items
    return values


@dataclass
class Step:
    """One thing to say to the device, and what the model says comes back."""

    label: str
    channel: str
    message: dict[str, Any]
    frame: bytes
    expected: list[dict[str, Any]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "channel": self.channel,
            "message": self.message,
            "frame_hex": self.frame.hex(),
            "expected": self.expected,
        }


def default_script(
    document: SystemDocument, binding: DeviceBinding, repeats: int = 8
) -> list[Step]:
    """An exchange that exercises every input binding at least once.

    Generated from the bindings rather than written by hand, so a model that
    grows an event grows a verification step with it. A binding's condition is
    solved crudely -- the field is nudged either side of the constant it is
    compared against -- which is enough to reach each event and honest about
    being no more than that.
    """
    assert document.channels is not None
    types = document.channels.types_by_name()
    topics = document.channels.channels_by_name()
    order = {c.name: i for i, c in enumerate(document.channels.channels)}

    steps: list[Step] = []
    oracle = DeviceRun(binding, document.machines, document.channels,
                       document.blocks, document.catalogue())
    for item in binding.inputs:
        channel = topics.get(item.channel)
        if channel is None:
            continue
        message = types[channel.type]
        values = _satisfy(item.when, message)
        for repeat in range(repeats if _is_repeatable(item) else 1):
            label = item.event if repeat == 0 else f"{item.event} ×{repeat + 1}"
            expected = oracle.deliver(item.channel, {
                name: float(value) for name, value in values.items()
            })
            # And then the clock. The device fires each timer once per frame
            # boundary, so a frame arriving is also a tick -- and a tick
            # publishes whether or not anything moved. `DeviceRun.tick` has
            # existed since timers did and nothing here had ever called it,
            # so every frame the timer produced was a frame the model had not
            # predicted and the comparison was hopeless by construction.
            for timer in binding.timers:
                expected += oracle.tick(timer.event)
            payload = bytes([order[item.channel]]) + encode_message(message, values)
            steps.append(Step(label, item.channel, values, cobs_encode(payload), expected))

    # A model may have timers and no inbound bindings at all -- a sensor that
    # only reports is the ordinary shape of one -- and such a document had no
    # steps, so `verify` compared an empty list and called it a failure. A
    # lone delimiter is an empty frame the decoder ignores and the clock
    # counts, which is exactly a tick with nothing else in it.
    if binding.timers and not steps:
        for index in range(repeats):
            expected = []
            for timer in binding.timers:
                expected += oracle.tick(timer.event)
            steps.append(Step(f"tick ×{index + 1}", "", {}, b"\x00", expected))
    return steps


def _is_repeatable(item) -> bool:
    """An event worth sending more than once is one that guards on a variable.

    A machine that ratchets (`pos < 1`) only shows its interesting behaviour
    after several of the same event, and the single-shot version of the script
    would never leave the first state.
    """
    return True


def _satisfy(condition: str, message: MessageType) -> dict[str, Any]:
    """Field values that make ``condition`` true. Crude on purpose."""
    from model_based import expr

    values: dict[str, Any] = {f.name: 1 for f in message.fields}
    if not condition:
        return values
    node = expr.parse(condition)
    for sub in expr.walk(node):
        if not isinstance(sub, expr.Binary) or sub.op not in ("<", ">", "<=", ">=", "=="):
            continue
        if isinstance(sub.left, expr.Var) and isinstance(sub.right, expr.Num):
            bound = sub.right.value
            values[sub.left.name] = {
                "<": bound - 1, "<=": bound, ">": bound + 1, ">=": bound, "==": bound,
            }[sub.op]
    for f in message.fields:
        if f.ty == "bool":
            # NOT `bool(value)`: the solver answers `-0.5` for `open < 0.5`,
            # and `bool(-0.5)` is True, which makes the step it generated
            # unable to reach the event it was generated for.
            values[f.name] = float(values[f.name]) > 0.5
        elif not f.ty.startswith("f"):
            values[f.name] = int(values[f.name])
    return values


def compare_observed(
    document: SystemDocument,
    binding: DeviceBinding,
    steps: list[Step],
    observed: bytes,
) -> tuple[bool, list[dict[str, Any]]]:
    """Lines the device's telemetry up against the model's, frame by frame."""
    assert document.channels is not None and binding.telemetry is not None
    topics = document.channels.channels_by_name()
    types = document.channels.types_by_name()
    telemetry = types[topics[binding.telemetry.channel].type]

    frames = [cobs_decode(f) for f in observed.split(b"\x00") if f]
    decoded = [decode_message(telemetry, f[1:]) for f in frames if len(f) > 1]
    expected = [e for step in steps for e in step.expected]

    rows: list[dict[str, Any]] = []
    for index in range(max(len(expected), len(decoded))):
        want = expected[index] if index < len(expected) else None
        got = decoded[index] if index < len(decoded) else None
        rows.append({
            "index": index,
            "expected": want,
            "observed": got,
            "match": want == got,
        })
    return all(row["match"] for row in rows) and bool(rows), rows


# --------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------


def _timed(report: Report, name: str, title: str):
    start = time.monotonic()

    def finish(ok: bool, detail: str, **evidence) -> Stage:
        stage = Stage(name, title, ok, detail, evidence, time.monotonic() - start)
        return report.add(stage)

    return finish


#: Below this, an image is almost certainly the empty one a missing linker
#: script produces. Chosen as "smaller than any vector table plus a reset
#: handler plus anything at all", not as a budget.
MINIMUM_IMAGE = 512


def build_pipeline(
    document: SystemDocument, binding: DeviceBinding | None = None, *,
    build: bool = True, wasm: bool = False, stop_after: str | None = None,
) -> tuple[Report, Image | None, list[Step]]:
    """Stages one to five: the model, the sources, the binaries, the image.

    Returned without touching a serial port, because these stages are the same
    whether the device that follows is silicon, a bridge, or nothing at all.

    ``stop_after`` names the last stage a caller needs, and exists for exactly
    one reason: a caller that wants the WebAssembly module has no use for the
    chip build, and on the median evaluator's machine -- anybody who has not
    run `espup install` -- the chip build is a minute of failing at something
    the caller did not ask about. Passing `"build-wasm"` gets the module and
    stops. `"build-host"` is the same bargain one stage earlier, for a caller
    -- `renode.py`, and anything else that only wants to compare against the
    host simulator -- that needs neither the browser's artefact nor the chip's.

    ``wasm`` adds the browser's artefact, BETWEEN the host build and the chip
    build and not after it. `build-firmware` returns early when the chip's
    toolchain is missing -- which is the median evaluator's machine for an
    Xtensa part -- so a stage placed after it would be skipped by the absence
    of something it does not need. That exact bug already cost this project the
    host row of its own headline comparison; see
    `test_the_host_does_not_need_the_chip_toolchain`.
    """
    report = Report()
    steps: list[Step] = []
    binding = binding if binding is not None else document.device
    if binding is None:
        report.add(Stage("model", "The model validates", False,
                         "the document has no `device` section"))
        return report, None, steps

    finish = _timed(report, "model", "The model validates")
    # `validate_document` already validates the device when the document
    # carries one; the extra call is only for a binding passed in explicitly,
    # and it needs the graph or it reports a missing one that is right there.
    findings = list(validate_document(document))
    if binding is not document.device:
        findings += validate_device(
            binding, document.machines, document.channels, document.blocks
        )
    errors = [f for f in findings if f.severity == "ERROR"]
    finish(
        not errors,
        f"{len(errors)} error(s), {len(findings) - len(errors)} warning(s)",
        document_sha256=document_digest(document),
        findings=[f.as_dict() for f in findings],
    )
    if errors:
        return report, None, steps

    finish = _timed(report, "generate", "Firmware sources generated")
    try:
        root, sources = write_firmware(document, binding)
    except Exception as exc:
        finish(False, str(exc))
        return report, None, steps
    finish(
        True, f"{len(sources)} files",
        sources_sha256=sources_digest(sources),
        files=sorted(sources),
        path=str(root),
    )

    if not build:
        return report, None, steps
    if CARGO is None:
        report.add(Stage("build-host", "Host build", False, "cargo is not on PATH"))
        return report, None, steps

    finish = _timed(report, "build-host", "Host simulator built")
    proc = _cargo(root, "build", "--release", "--bin", "sim")
    if proc.returncode != 0:
        finish(False, proc.stderr[-4000:])
        return report, None, steps
    simulator = _collect(root, shared_target() / "release" / "sim", "sim")
    finish(True, str(simulator), sha256=digest(simulator.read_bytes()))

    if stop_after == "build-host":
        # A caller that only wants the host simulator and the exchange script
        # has no use for the wasm module or the chip binary, and both are
        # minutes of building -- or, on a machine without the chip's
        # toolchain, minutes of failing at something nobody asked for. Same
        # return shape as every other exit, and the same `default_script` the
        # wasm branch hands back, so a caller cannot tell where it stopped
        # except by looking at the stages, which is exactly where it should.
        return report, None, default_script(document, binding)

    if wasm:
        finish = _timed(report, "build-wasm", "WebAssembly module built")
        if WASM_TARGET not in installed_targets():
            finish(False, f"{WASM_TARGET} not installed "
                          f"(`rustup target add {WASM_TARGET}`)")
            return report, None, steps
        proc = _cargo(root, "build", "--release", "--bin", "wasm",
                      "--target", WASM_TARGET, toolchain="stable")
        if proc.returncode != 0:
            finish(False, proc.stderr[-4000:])
            return report, None, steps
        module = _collect(
            root, shared_target() / WASM_TARGET / "release" / "wasm.wasm", "wasm.wasm")
        exported = wasm_exports(module.read_bytes())
        missing = [name for name in WASM_ABI if name not in exported]
        if missing or "memory" not in exported:
            # A wasm module that links but exports nothing is a real failure
            # mode, not a hypothetical: `--no-entry` plus dead-code elimination
            # will happily produce one. The driver in the page would then fail
            # on `instance.exports.start is not a function`, which names
            # neither the model nor the build.
            finish(False, "the module exports "
                          f"{sorted(exported) or 'nothing'}; missing "
                          f"{missing or ['memory']}")
            return report, None, steps
        finish(
            True,
            f"{module.stat().st_size:,} bytes for {WASM_TARGET}, "
            f"exporting {len(WASM_ABI)} functions and its memory",
            wasm_sha256=digest(module.read_bytes()),
            target=WASM_TARGET,
            toolchain="stable",
            exports=sorted(exported),
        )
        if stop_after == "build-wasm":
            return report, None, default_script(document, binding)

    chip = binding.chip_spec
    finish = _timed(report, "build-firmware", f"{binding.chip} firmware built")
    proc = _cargo(
        root, "build", "--release", "--bin", "firmware", "--target", chip.target,
        build_std=chip.toolchain != "stable",
    )
    if proc.returncode != 0:
        finish(False, proc.stderr[-4000:])
        return report, None, steps
    elf = _collect(
        root, shared_target() / chip.target / "release" / "firmware", "firmware")
    finish(
        True, f"{elf.stat().st_size:,} byte ELF for {chip.target}",
        elf_sha256=digest(elf.read_bytes()),
        target=chip.target,
    )

    if chip.family != "esp":
        # No ESP image container to build, and nothing here writes the flash.
        # What can honestly be said is what the artefact IS, so that is the
        # stage: the flat image, where it is linked, and whether it fits. The
        # missing attestation is stated by `verify`, in a `provenance` stage
        # that carries `compared: false`.
        from model_based.stm32 import flat_image

        finish = _timed(report, "artifact", "Flashable artefact measured")
        try:
            flat, base = flat_image(elf.read_bytes())
        except ValueError as exc:
            finish(False, str(exc))
            return report, None, steps
        # The minimum-size assertion, and it is not paranoia. Without
        # `-Tlink.x` the linker keeps no `.vector_table`, garbage-collects the
        # program as unreachable, and STILL PRODUCES A VALID ELF: the build
        # succeeds, the flash succeeds, and the board does nothing. Every step
        # reports success, which is what makes it expensive.
        too_small = len(flat) < MINIMUM_IMAGE
        too_big = bool(chip.flash_bytes) and len(flat) > chip.flash_bytes
        finish(
            not (too_small or too_big),
            f"{len(flat):,} bytes at 0x{base:08x}" + (
                f", which is under {MINIMUM_IMAGE:,} and almost certainly means "
                "the link dropped the vector table and garbage-collected the "
                "program -- check for `-Tlink.x`" if too_small else
                f", which is more than the part's {chip.flash_bytes:,} bytes "
                "of flash" if too_big else
                (f" of {chip.flash_bytes:,}" if chip.flash_bytes else "")),
            image_sha256=digest(flat),
            image_bytes=len(flat),
            base=f"0x{base:08x}",
            flash_bytes=chip.flash_bytes,
            flash_method=chip.flash_method,
        )
        steps = default_script(document, binding)
        return report, None, steps

    finish = _timed(report, "image", "Flashable image built")
    try:
        image = build_image(elf.read_bytes(), chip)
    except Exception as exc:
        finish(False, str(exc))
        return report, None, steps
    finish(
        True,
        f"{len(image.data):,} bytes, {len(image.segments)} segments, "
        f"entry 0x{image.entry:08x}",
        **image.summary(),
        flash_offset=chip.flash_offset,
    )

    steps = default_script(document, binding)
    return report, image, steps


def verify(
    document: SystemDocument,
    binding: DeviceBinding | None = None,
    *,
    build: bool = True,
    port: str | None = None,
) -> Report:
    """The whole chain: build it, flash it, boot it, and interrogate it.

    ``port`` names a real serial port. Without one the device is virtual and
    the conversation happens in this process -- same protocol, same flasher,
    same ledger. The only stage whose MEANING changes is the boot: a board
    runs the image that was written, and the virtual device runs a host build
    of the same sources. The report says which, every time, because that
    difference is the whole distance between "it compiles" and "it works".
    """
    binding = binding if binding is not None else document.device
    report, image, steps = build_pipeline(document, binding, build=build)
    if binding is None:
        return report
    if binding.chip_spec.family != "esp":
        # A different chain, not a shortened one: `identify`, `flash` and
        # `verify-flash` have no honest analogue here. Dispatched BEFORE the
        # `image is None` guard, because for this family there is no ESP image
        # and its absence is the normal case rather than a failed build.
        return _verify_observed(document, binding, report, steps, port=port)
    if image is None:
        return report

    chip = binding.chip_spec
    root = build_root(document, binding)

    finish = _timed(report, "connect", "Port open")
    device: VirtualDevice | None = None
    try:
        if port is not None:
            strategy = "usb-jtag" if binding.interface == "usb-serial-jtag" else "classic"
            link = SerialLink(port, binding.baud, strategy=strategy)
            report.device_kind = "hardware"
            finish(
                True,
                f"{port}, {binding.interface}"
                + (f" at {binding.baud} baud" if strategy == "classic" else
                   " (a USB CDC endpoint, so the baud rate is decoration)"),
                port=port, interface=binding.interface, reset=strategy,
            )
        else:
            device = VirtualDevice(
                chip=binding.chip,
                # The deterministic clock: see `uncomparable` and
                # `_ticking_sim_bin`. Harmless for a model with no timers.
                application=Application(artifact(root, "sim"),
                                        ("--clock=stream",)),
            )
            link = VirtualLink(device)
            report.device_kind = "virtual"
            finish(True, "virtual device, in this process", port="(virtual)")
    except Exception as exc:
        finish(False, str(exc))
        return report

    try:
        flasher = Flasher(link)

        finish = _timed(report, "identify", "Chip identified")
        try:
            link.reset(into_bootloader=True)
            flasher.sync()
            magic = flasher.chip_magic()
        except (FlashError, OSError) as exc:
            finish(False, str(exc))
            return report
        known = magic in chip.magic
        actual, note = identify_magic(magic)
        finish(
            known,
            f"{binding.chip}, magic 0x{magic:08x}" if known else
            (f"this is an {actual}, not an {binding.chip} -- {note}. "
             "Refusing to write an image built for the wrong part."
             if actual else
             f"magic 0x{magic:08x}: {note}. Refusing to write to it."),
            magic=f"0x{magic:08x}", expected=binding.chip, detected=actual or "unknown",
        )
        if not known:
            return report

        finish = _timed(report, "flash", "Image written")
        try:
            # Before anything touches flash. A part that has not been told
            # where its flash is does not refuse -- it goes quiet.
            flasher.attach_spi()
            blocks = flasher.write_image(image.data, chip.flash_offset)
        except (FlashError, OSError) as exc:
            finish(False, str(exc))
            return report
        finish(
            True,
            f"{len(image.data):,} bytes in {blocks} blocks at "
            f"0x{chip.flash_offset:05x}",
            blocks=blocks,
        )

        finish = _timed(report, "verify-flash", "Device digest matches the image")
        try:
            # Back into the loader before asking. A part still in flash-download
            # mode does not refuse SPI_FLASH_MD5, it never answers it -- and
            # reading the digest from a freshly reset chip is the stronger
            # check anyway: it is what the flash holds, not what the write
            # thought it wrote.
            link.reset(into_bootloader=True)
            flasher = Flasher(link)
            flasher.sync()
            flasher.attach_spi()
            reported = flasher.flash_md5(chip.flash_offset, len(image.data))
        except (FlashError, OSError) as exc:
            finish(False, str(exc))
            return report
        matched = reported == image.md5
        finish(
            matched,
            "the device computed the digest of its own flash and it matches"
            if matched else f"the device holds {reported}, the image is {image.md5}",
            device_md5=reported, image_md5=image.md5,
        )
        if not matched:
            return report

        finish = _timed(report, "boot", "Device booted")
        link.reset(into_bootloader=False)
        time.sleep(0.3)
        link.read_available()
        finish(
            True,
            "running the image that was just written"
            if port is not None else
            "running a HOST BUILD of the generated firmware: same app, same "
            "state machine, same wire format, with the UART replaced by a pipe"
            + (" and the clock by the input stream" if binding.timers else ""),
            note=(
                f"this is the flashed {architecture(chip)} image, on the part"
                if port is not None else
                f"the flashed {architecture(chip)} image is verified by digest, "
                "not executed here"
                # Timers are the one thing a host run cannot ask about
                # honestly. Their frames are compared exactly, because the
                # harness owns the clock -- which is also why nothing here is
                # evidence that the chip's timer keeps its period.
                + ("; the timers fire on the input stream, so their frames are "
                   "exact and their PERIOD is not tested" if binding.timers else "")
            ),
        )

        # `equivalence` already refuses a comparison it cannot make honestly.
        # So does this one.
        why = uncomparable(binding, port)
        if why is not None:
            finish = _timed(report, "behaviour", "Device agrees with the model")
            finish(
                True, f"NOT COMPARED: {why}",
                note="run without --port to compare frames exactly; that run "
                     "drives the timer from the input stream",
                compared=False,
            )
            return report
        finish = _timed(report, "behaviour", "Device agrees with the model")
        observed = exchange(link, steps)
        ok, rows = compare_observed(document, binding, steps, observed)
        matched_rows = sum(1 for row in rows if row["match"])
        # Agreement is not enough. Both halves clamp a value that will not fit
        # its field, on purpose and identically, so they agree on a number the
        # model never computed and the frames match. Only the oracle knows
        # what was meant, so only the oracle can raise this.
        clamped = clamped_in(document, binding, steps)
        detail = f"{matched_rows}/{len(rows)} telemetry frames match the model"
        if clamped:
            first = clamped[0]
            detail += (f"; but {first['field']} was {first['computed']:g} and "
                       f"only {first['published']} fits an {first['ty']}"
                       + (f", and {len(clamped) - 1} more" if len(clamped) > 1 else ""))
        finish(
            ok and not clamped,
            detail,
            rows=rows,
            clamped=clamped,
            steps=[s.as_dict() for s in steps],
        )
        return report
    finally:
        link.close()


class HostLink:
    """A host build of the generated firmware, behind the link interface.

    The counterpart of `VirtualLink` for a family with no ROM-loader emulation
    to run. It writes to the simulator's stdin and reads its stdout, and it
    says so: this is NOT the flashed image, it is the same generated
    application compiled for the host, and the report's boot stage repeats
    that in words rather than letting "it answered" imply more.
    """

    def __init__(self, application) -> None:
        self.application = application

    def write(self, data: bytes) -> None:
        self.application.write(data)

    def read_available(self) -> bytes:
        return self.application.read_available()

    def reset(self, into_bootloader: bool = False) -> None:
        # There is no bootloader to enter. Restarting the process is the whole
        # of what a reset means to a host build, and it is the honest analogue
        # of power-cycling the part.
        self.application.start()

    def close(self) -> None:
        self.application.stop()


def _verify_observed(
    document: SystemDocument,
    binding: DeviceBinding,
    report: Report,
    steps: list[Step],
    *,
    port: str | None,
) -> Report:
    """The chain for a part this project builds for but does not flash.

    STM32F4 has no equivalent of the ESP parts' `SPI_FLASH_MD5`, where the
    DEVICE digests its own flash and the host compares that digest against the
    image it built. Without it there is no way, from here, to know that the
    part in front of you is running the image above -- and the difference
    between "this behaves like the model" and "the image I built behaves like
    the model" is exactly the difference this project exists to keep visible.

    So the missing link is a STAGE, not an omission. `provenance` carries
    `compared: false`, which `Report.uncompared` already recognises and which
    already prevents a VERIFIED claim -- the mechanism `checks.py` settled for
    the model layer, reused rather than reinvented one layer down.
    """
    if any(not stage.ok for stage in report.stages):
        return report

    chip = binding.chip_spec
    root = build_root(document, binding)

    finish = _timed(report, "provenance", "What was flashed, and by whom")
    finish(
        True,
        "NOT ATTESTED: this run did not write the flash and cannot attest "
        f"that the running image is the one built above. {chip.name} has no "
        "equivalent of the ESP parts' SPI_FLASH_MD5, where the device digests "
        "its own flash, so nothing here can compare what is executing against "
        f"what was produced. Write it yourself with {chip.flash_method}; the "
        "stages below then describe a part that behaves like the model, which "
        "is a real result and a different one.",
        compared=False,
        flash_method=chip.flash_method,
        architecture=architecture(chip),
    )

    finish = _timed(report, "connect", "Port open")
    link: Any
    application = None
    try:
        if port is not None:
            # `control_lines=False`: this is not a flasher. There is no reset
            # to perform, and toggling DTR/RTS on somebody's board is a way to
            # reset a part that was mid-experiment.
            link = SerialLink(port, binding.baud, control_lines=False)
            report.device_kind = "hardware"
            finish(True, f"{port} at {binding.baud} baud, control lines left alone",
                   port=port, interface=binding.interface, reset="none")
        else:
            simulator = artifact(root, "sim")
            if not simulator.exists():
                finish(False, "the host simulator was not built")
                return report
            application = Application(
                simulator,
                # The deterministic clock, for the same reason the ESP path
                # asks for it: on a wall clock the number of timer frames
                # between two of the script's is a fact about how fast this
                # process happened to run.
                ("--clock=stream",),
            )
            link = HostLink(application)
            report.device_kind = "virtual"
            finish(True, "a host build of the same firmware, in this process",
                   port="(virtual)")
    except Exception as exc:                                  # noqa: BLE001
        finish(False, str(exc))
        return report

    try:
        finish = _timed(report, "boot", "Device booted")
        link.reset(False)
        time.sleep(0.3)
        link.read_available()
        finish(
            True,
            "running whatever is in its flash, which this run did not write"
            if port is not None else
            "running a HOST BUILD of the generated firmware: same app, same "
            "state machine, same wire format, with the UART replaced by a pipe"
            + (" and the clock by the input stream" if binding.timers else ""),
            note=(
                f"the {architecture(chip)} image was built above and is NOT "
                "known to be what is executing"
                if port is not None else
                f"the {architecture(chip)} image is not executed here at all"
                + ("; the timers fire on the input stream, so their frames are "
                   "exact and their PERIOD is not tested" if binding.timers else "")
            ),
        )

        why = uncomparable(binding, port)
        finish = _timed(report, "behaviour", "Device agrees with the model")
        if why is not None:
            finish(True, f"NOT COMPARED: {why}",
                   note="run without --port to compare frames exactly; that run "
                        "drives the timer from the input stream",
                   compared=False)
            return report
        observed = exchange(link, steps)
        ok, rows = compare_observed(document, binding, steps, observed)
        matched_rows = sum(1 for row in rows if row["match"])
        finish(
            ok,
            f"{matched_rows}/{len(rows)} telemetry frames match the model",
            rows=rows,
        )
        return report
    finally:
        try:
            link.close()
        except Exception:                                     # noqa: BLE001
            pass


def watched(document: SystemDocument, binding: DeviceBinding,
            observed: bytes) -> dict[str, Any]:
    """Whatever a running device has said, decoded, with the model put back.

    `compare_observed` answers "did the part do what the model said".  This
    answers "what is the part doing", which is the question somebody with a
    board on the desk actually has -- and there is no script behind it,
    because a node running on its own timer is not answering anything.

    The `states` map is the part a terminal emulator can never give you. A
    telemetry field carrying the runtime variable `state` is an INDEX, and
    `state = 1` on a screen is a number somebody has to go and look up; the
    document knows it is called `alarm`. That is the whole argument for
    watching a device through the model instead of through `screen`.

    Lifted out of the service's `/device/live` so the command line and the
    browser share one decoder. A second implementation would be a second
    thing to keep right, and the two would disagree in exactly the cases
    worth watching.
    """
    assert document.channels is not None and binding.telemetry is not None
    topics = document.channels.channels_by_name()
    types = document.channels.types_by_name()
    telemetry = types[topics[binding.telemetry.channel].type]

    samples: list[dict[str, Any]] = []
    for frame in observed.split(b"\x00"):
        if not frame:
            continue
        try:
            decoded = cobs_decode(frame)
        except Exception:  # noqa: BLE001 - a partial frame is not an error
            continue
        if len(decoded) > 1:
            try:
                samples.append(decode_message(telemetry, decoded[1:]))
            except Exception:  # noqa: BLE001 - ditto, mid-frame
                continue

    machine = next((m for m in document.machines
                    if m.name == binding.machine), None)
    states: dict[str, list[str]] = {}
    if machine is not None:
        names = list(machine.state_names())
        for field, expression in binding.telemetry.fields.items():
            if expression.strip() == "state":
                states[field] = names
    return {
        "samples": samples,
        "fields": [f.name for f in telemetry.fields],
        "channel": binding.telemetry.channel,
        "node": binding.node,
        "states": states,
    }


def uncomparable(binding: DeviceBinding, port: str | None) -> str | None:
    """Why a frame-for-frame comparison cannot be made here, if it cannot.

    A real board runs its own clock. How many timer frames it volunteers
    between two of the harness's is a fact about the board, not about the
    model, so the sequence is not ours to predict and scoring it either way
    would be a confident statement about arithmetic nobody got wrong.

    The host simulator has no such problem: its clock IS the input stream, so
    the comparison there is exact -- which is the whole reason that trade was
    made.
    """
    if port is not None and binding.timers:
        return ("this model declares a timer and the part is running its own "
                "clock, so the frames it volunteers between the ones we asked "
                "for are not ours to predict")
    return None


def clamped_in(
    document: SystemDocument, binding: DeviceBinding, steps: list[Step]
) -> list[dict[str, Any]]:
    """Telemetry the model had to bend to fit the wire.

    A published value that did not fit its field is a number the model did not
    compute. The part cannot report it -- it only ever had the clamped one --
    and comparing frames will not find it, because both halves clamp the same
    way by design. Replaying the exchange through the oracle is what surfaces
    it, and it costs nothing: no build, no port, no board.
    """
    assert document.channels is not None
    oracle = DeviceRun(binding, document.machines, document.channels,
                       document.blocks, document.catalogue())
    for step in steps:
        oracle.deliver(step.channel, {name: float(value)
                                      for name, value in step.message.items()})
    return oracle.clamped


def exchange(link: Link, steps: list[Step], per_step: float = 1.5) -> bytes:
    """Sends each step and collects what comes back.

    Waits for the frames the step should produce and then a short grace, so
    that a device saying MORE than the model predicted is caught too. A device
    that volunteers an extra frame is as wrong as one that stays silent, and
    only the grace period notices.
    """
    observed = bytearray()
    for step in steps:
        before = observed.count(0)
        link.write(step.frame)
        deadline = time.monotonic() + per_step
        satisfied = None
        while time.monotonic() < deadline:
            chunk = link.read_available()
            if chunk:
                observed += chunk
            if observed.count(0) - before >= len(step.expected):
                if satisfied is None:
                    satisfied = time.monotonic() + 0.06
                if time.monotonic() >= satisfied:
                    break
            time.sleep(0.004)
        observed += link.read_available()
    return bytes(observed)
