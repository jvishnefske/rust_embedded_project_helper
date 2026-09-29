"""A FastAPI service that generates AND COMPILES a Rust project from a model.

The compile is the point. A generator that only emits text has no oracle: a
malformed block body, a wrong arity or a bad literal all look like success
until someone tries to build the output. Running `cargo build` inside the
request turns every one of those into a real rustc diagnostic attached to the
model that caused it.

`POST /compile` returns the generated sources either way, so a failure is
diagnosable without re-running anything.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from model_based import expr as expr_mod
from model_based.blocks import BlockError, BlockKind, catalogue, kind_from_dict
from model_based.channels import transports as transport_catalogue
from model_based.codegen import generate_cargo_toml, generate_lib_rs, write_project
from model_based.checks import applicable, check_from_dict, run_checks
from model_based.expr import ExprError
from model_based.findings import group_findings
from model_based.statemachine import machine_from_dict
from model_based.simulate import run as run_trace
from model_based.graph import (
    BlockGraph,
    BlockInstance,
    Connection,
    Endpoint,
    GraphError,
    decimation,
    resolve,
    schedule,
    step_order,
)
from model_based.schema import unknown_keys as find_unknown_keys
from model_based.project import (
    document_from_dict,
    document_to_dict,
    generate_sources,
    validate_document,
    write_project as write_system_project,
)
from model_based.render import all_renderings

app = FastAPI(
    title="model-based",
    description="Generate and compile a Rust project from a block model.",
    version="0.1.0",
)


class EndpointIn(BaseModel):
    block: str | None = Field(None, description="null means the model boundary")
    port: str


class ConnectionIn(BaseModel):
    source: EndpointIn
    target: EndpointIn


class BlockIn(BaseModel):
    id: str
    kind: str
    params: dict[str, float] = Field(default_factory=dict)
    rate_hz: float | None = Field(
        None, description="how often this block runs; null inherits the base clock"
    )


class GraphIn(BaseModel):
    name: str = "generated_model"
    stimulus: dict[str, str] = Field(default_factory=dict)
    blocks: list[BlockIn] = Field(default_factory=list)
    connections: list[ConnectionIn] = Field(default_factory=list)
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    kinds: list[dict[str, Any]] = Field(
        default_factory=list,
        description="block kinds this document defines, on top of the stock "
                    "catalogue; each has a name, ports, and arithmetic in the "
                    "model's expression language",
    )

    def catalogue(self) -> dict[str, BlockKind]:
        """The stock catalogue extended with whatever the caller defines.

        Every endpoint here goes through this rather than the stock catalogue
        directly, because a kind that simulated but did not generate -- or
        scheduled but did not simulate -- would be worse than not having the
        feature at all.
        """
        try:
            extra = {k["name"]: kind_from_dict(k) for k in self.kinds}
        except (BlockError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=422,
                                detail=f"bad block kind: {exc}") from None
        return catalogue(extra)

    def to_graph(self) -> BlockGraph:
        return BlockGraph(
            name=self.name,
            blocks=[
                BlockInstance(b.id, b.kind, dict(b.params), b.rate_hz)
                for b in self.blocks
            ],
            connections=[
                Connection(
                    Endpoint(c.source.block, c.source.port),
                    Endpoint(c.target.block, c.target.port),
                )
                for c in self.connections
            ],
            inputs=list(self.inputs),
            outputs=list(self.outputs),
            stimulus=dict(self.stimulus),
        )


def _cargo() -> str | None:
    """The cargo to build with.

    `$CARGO` wins so a caller can point at a specific toolchain (a nix devshell
    cargo, a cross toolchain) without the service guessing.
    """
    override = os.environ.get("CARGO")
    if override:
        return override
    return shutil.which("cargo")


@app.get("/blocks")
def list_blocks() -> dict[str, Any]:
    """The catalogue. Adding a block is a data change, not a recompile."""
    return {
        name: {
            "doc": k.doc,
            "inputs": [p.name for p in k.inputs],
            "outputs": [p.name for p in k.outputs],
            "params": [p.name for p in k.params],
            "stateful": k.stateful,
            "direct_feedthrough": not k.stateful,
        }
        for name, k in sorted(catalogue().items())
    }


@app.post("/schedule")
def compute_schedule(graph_in: GraphIn) -> dict[str, Any]:
    """The order the generated `step` will run in, and how often each block runs.

    Answered here rather than in the browser so that what a diagram shows and
    what the code does cannot drift apart: this calls the same `schedule` and
    `decimation` the generator calls.
    """
    graph = graph_in.to_graph()
    try:
        kinds = resolve(graph, graph_in.catalogue())
        order = schedule(graph, kinds)
        emitted = step_order(graph, kinds)
        factors, base_rate, findings = decimation(graph, kinds)
    except (BlockError, GraphError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {
        "order": order,
        # What `step` actually does, line by line. A stateful block is here
        # twice: read at the top, written at the bottom.
        "emitted": [{"block": b, "phase": phase} for b, phase in emitted],
        "base_rate": base_rate,
        "every": {bid: factors[bid] for bid in order},
        "stateful": {bid: kinds[bid].stateful for bid in order},
        "findings": [
            {"severity": f.severity, "code": f.code, "subject": f.subject,
             "message": f.message}
            for f in findings
        ],
    }


class SimulateIn(BaseModel):
    graph: GraphIn
    stimulus: dict[str, str] | None = Field(
        None,
        description="per input, an expression in the model's language with `t` "
                    "in scope; an input with none is held at zero",
    )
    steps: int = 200
    dt: float | None = Field(
        None, description="seconds per step; defaults to the model's base clock"
    )
    machine: dict[str, Any] | None = Field(
        None, description="the supervisor to run alongside the graph, so a "
                          "trace can carry what mode the system is in")
    event: str | None = Field(
        None, description="the event raised on the machine each step")
    period: float | None = Field(
        None, description="seconds per step as the deployment states it; used "
                          "when the scenario does not state its own")
    scenario: str | None = Field(
        None, description="which scenario this run is, so that checks scoped "
                          "to particular scenarios are applied correctly")
    checks: list[dict[str, Any]] = Field(
        default_factory=list,
        description="conditions over the trace; each is verified at every "
                    "sample in its window",
    )


@app.post("/simulate")
def simulate(request: SimulateIn) -> dict[str, Any]:
    """Run the model and return what every signal did.

    The interpreter is the one used as the oracle that hardware output is
    checked against, so this is the arithmetic the part will execute rather
    than an approximation of it -- which is the only reason a plot is worth
    looking at before flashing anything.
    """
    try:
        graph = request.graph.to_graph()
        machine = (machine_from_dict(request.machine)
                   if request.machine and request.event else None)
        trace = run_trace(
            graph,
            dict(request.stimulus) if request.stimulus is not None
            else dict(graph.stimulus),
            steps=request.steps,
            dt=request.dt if request.dt is not None else request.period,
            kinds=request.graph.catalogue(), machine=machine,
            event=request.event,
        )
    except (BlockError, GraphError, ExprError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    body = trace.to_dict()
    try:
        checks = [check_from_dict(raw) for raw in request.checks]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422,
                            detail=f"malformed check: {exc}") from None
    # A failing check is an answer, not a bad request: the caller asked a
    # well-formed question and "no" is the reply.
    if request.scenario is not None:
        checks = [c for c in checks if applicable(c, request.scenario)]
    body["checks"] = [result.to_dict() for result in run_checks(trace, checks)]
    return body


@app.post("/generate")
def generate(graph_in: GraphIn) -> dict[str, Any]:
    """The sources, without compiling."""
    graph = graph_in.to_graph()
    try:
        return {
            "Cargo.toml": generate_cargo_toml(graph),
            "src/lib.rs": generate_lib_rs(graph, graph_in.catalogue()),
        }
    except (BlockError, GraphError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/compile")
def compile_project(graph_in: GraphIn) -> dict[str, Any]:
    """Generates a full cargo project and builds it.

    A model that does not schedule is a 422 -- the client sent something with no
    evaluation order, and that is a request error. A model that schedules but
    does not COMPILE returns 200 with ``ok: false`` and rustc's own stderr: the
    request was well-formed, the answer is that the catalogue or the graph is
    wrong, and the diagnostic is the useful part of the answer.
    """
    graph = graph_in.to_graph()
    try:
        sources = {
            "Cargo.toml": generate_cargo_toml(graph),
            "src/lib.rs": generate_lib_rs(graph, graph_in.catalogue()),
        }
    except (BlockError, GraphError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    cargo = _cargo()
    if cargo is None:
        return {
            "ok": False,
            "compiled": False,
            "reason": "cargo not found on PATH; returning sources only",
            "sources": sources,
        }

    with tempfile.TemporaryDirectory() as tmp:
        root = write_project(graph, graph_in.catalogue(), tmp)
        proc = subprocess.run(
            [cargo, "build", "--release", "--offline",
             "--manifest-path", str(root / "Cargo.toml")],
            capture_output=True,
            text=True,
            timeout=300,
        )
    return {
        "ok": proc.returncode == 0,
        "compiled": True,
        "returncode": proc.returncode,
        "stderr": proc.stderr,
        "sources": sources,
    }


# ==========================================================================
# The editor: equations, state machines and pubsub channels.
#
# These endpoints all take the SAME document the editor saves, rather than a
# per-pane schema. One document is what makes a cross-section check possible,
# and it means Save/Load in the editor is the same bytes the CLI reads.
# ==========================================================================

_EDITOR_HTML = Path(__file__).with_name("editor.html")


@app.get("/", include_in_schema=False)
def index() -> HTMLResponse:
    """The editor is the front page: this service exists to serve it."""
    return HTMLResponse(_EDITOR_HTML.read_text(encoding="utf-8"))


@app.get("/editor", include_in_schema=False)
def editor() -> HTMLResponse:
    return HTMLResponse(_EDITOR_HTML.read_text(encoding="utf-8"))


@app.get("/language")
def language() -> dict[str, Any]:
    """The equation language: what it has, and what it deliberately does not.

    The exclusions are served alongside the functions because "why can I not
    write `x % 3`" is the question the palette has to answer, and answering it
    in a tooltip is cheaper than answering it in a support thread.
    """
    return expr_mod.catalogue_json()


@app.get("/transports")
def list_transports() -> dict[str, Any]:
    """Transport capabilities. A channel is checked against these, not a name."""
    return {
        name: {"doc": t.doc, **t.capability_summary()}
        for name, t in sorted(transport_catalogue().items())
    }


class ExpressionIn(BaseModel):
    expression: str
    variables: dict[str, float] = Field(
        default_factory=dict,
        description="bindings for a live evaluation; unbound variables are fine",
    )
    known: list[str] | None = Field(
        None, description="restrict the variables allowed, e.g. a machine's own"
    )


@app.post("/expression")
def check_expression(body: ExpressionIn) -> dict[str, Any]:
    """Parses one expression and renders it three ways.

    A parse failure is 200 with ``ok: false`` and a character offset, not a
    422: the editor calls this on every keystroke, and half-typed input is the
    normal case rather than a client error.
    """
    try:
        node = expr_mod.parse(body.expression)
    except expr_mod.ExprError as exc:
        return {"ok": False, "error": str(exc), "position": exc.position}

    free = expr_mod.variables(node)
    try:
        kind = expr_mod.typecheck(node, body.known if body.known is not None else free)
    except expr_mod.ExprError as exc:
        return {"ok": False, "error": str(exc), "position": None,
                "variables": free}

    result: dict[str, Any] = {
        "ok": True,
        "type": kind,
        "variables": free,
        "functions": expr_mod.functions_used(node),
        "needs_libm": expr_mod.needs_libm(node),
        "ast": expr_mod.node_to_dict(node),
        **all_renderings(node),
    }
    if free and all(name in body.variables for name in free):
        try:
            value = expr_mod.evaluate(node, body.variables)
            result["value"] = value if isinstance(value, bool) else float(value)
        except (expr_mod.ExprError, ValueError, ZeroDivisionError, OverflowError) as exc:
            result["value_error"] = str(exc)
    elif not free:
        value = expr_mod.evaluate(node, {})
        result["value"] = value if isinstance(value, bool) else float(value)
    return result


def _document(body: dict[str, Any]):
    try:
        return document_from_dict(body)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"malformed document: {exc}") from None


@app.post("/system/validate")
def validate_system(body: dict[str, Any]) -> dict[str, Any]:
    """Every finding from every section, in one deterministically sorted list."""
    findings = validate_document(_document(body))
    return {
        "findings": [f.as_dict() for f in findings],
        # Grouped by the same code the CLI groups by, so a reader of one
        # report recognises the other. Presentation only; `findings` above is
        # unchanged and is what anything machine-readable should use.
        "groups": [g.as_dict() for g in group_findings(findings)],
        "errors": sum(1 for f in findings if f.severity == "ERROR"),
        "warnings": sum(1 for f in findings if f.severity == "WARNING"),
    }


@app.post("/system/canonical")
def canonical_document(body: dict[str, Any]) -> dict[str, Any]:
    """The document as this project writes it, byte for byte.

    A browser has one number type, so a model that left Python holding `0.0`
    comes back holding `0`. Opening a document in the editor and saving it
    unchanged then rewrites eight lines of it, and a team using the editor and
    `mbsys` in turn gets churn on every alternation -- in a tool whose whole
    claim is that the model is text you review in a diff.

    So the editor does not serialise: it asks for the same bytes `mbsys`
    would write. One implementation, and nothing to drift.

    A model too broken to parse is still a model somebody needs to save, so
    the failure is reported rather than raised and the caller keeps its own
    text.

    The same answer, for the same reason, when the document carries a key
    nothing reads. These bytes are `document_to_dict(document_from_dict(...))`,
    so returning them would delete that key -- and the deletion would arrive
    in `git diff` as a clean removal attributable to whoever pressed Save,
    with nothing having said a word. Refusing hands the caller back its own
    text, which still has the key in it, and the finding says what is wrong.
    """
    unknown = find_unknown_keys(body)
    if unknown:
        where, key, _expected = unknown[0]
        more = f" (and {len(unknown) - 1} more)" if len(unknown) > 1 else ""
        return {
            "canonical": False, "text": None,
            "reason": f"{key!r} in {where} is not a key this reads{more}, and "
                      f"writing the canonical form would drop it",
        }
    try:
        text = json.dumps(document_to_dict(_document(body)), indent=2) + "\n"
    except Exception as exc:  # noqa: BLE001 - reported; the caller falls back
        return {"canonical": False, "text": None,
                "reason": f"{type(exc).__name__}: {exc}"}
    return {"canonical": True, "text": text, "reason": None}


@app.post("/system/generate")
def generate_system(body: dict[str, Any]) -> dict[str, Any]:
    """The crate's sources, uncompiled. 422 when the document has ERRORs.

    Warnings do not block: a model under design normally has them, and an
    editor that refuses to generate until every warning is gone is an editor
    people stop running.
    """
    document = _document(body)
    try:
        return {"sources": generate_sources(document)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/system/compile")
def compile_system(body: dict[str, Any]) -> dict[str, Any]:
    """Generates the crate and builds it, so rustc has the last word.

    Same split as ``/compile`` for block models: a document that will not
    GENERATE is a 422, and one that generates but will not BUILD is a 200 with
    ``ok: false`` and cargo's own diagnostics, because that answer is the
    useful part of the response.
    """
    document = _document(body)
    try:
        sources = generate_sources(document)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    cargo = _cargo()
    if cargo is None:
        return {
            "ok": False, "compiled": False,
            "reason": "cargo not found on PATH; returning sources only",
            "sources": sources,
        }

    with tempfile.TemporaryDirectory() as tmp:
        root = write_system_project(document, tmp)
        command = [cargo, "build", "--release", "--manifest-path", str(root / "Cargo.toml")]
        proc = subprocess.run([*command, "--offline"], capture_output=True, text=True, timeout=300)
        # A no_std crate that calls sqrt needs libm, and an --offline build of a
        # machine that has never fetched it fails on resolution rather than on
        # the model. Retrying online distinguishes the two; a machine with no
        # network simply fails again, with the same honest diagnostic.
        if proc.returncode != 0 and "no matching package" in proc.stderr:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=300)

    return {
        "ok": proc.returncode == 0,
        "compiled": True,
        "returncode": proc.returncode,
        "stderr": proc.stderr,
        "sources": sources,
    }


@app.get("/example")
def example_document() -> dict[str, Any]:
    """The worked example the editor opens with.

    Served rather than embedded in the page so the editor, the CLI and the
    tests all read the same document, and it cannot rot in one of the three.
    """
    return json.loads(
        (Path(__file__).with_name("example-system.json")).read_text(encoding="utf-8")
    )


# ==========================================================================
# Pyodide: this package, on the page's own `sys.path`.
#
# The page can already ask the server to build things. What it cannot do is
# build them when the server is not there -- and "open the editor, deploy to
# the part in front of you" should not require a Python process on the other
# side of a network. So the deployment path is written once, in Python, and
# runs either here or in the tab, depending on who is available.
# ==========================================================================

#: The Pyodide release the page loads, pinned rather than floating.
#:
#: `.../pyodide/v0.26.4/full/` and not `.../pyodide/latest/full/`. A floating
#: version is an untested runtime arriving in somebody's browser without a
#: commit: the day it moves, the page's Python changes underneath a deployment
#: nobody touched, and the resulting bug report is about a model. Moving it is
#: a diff, reviewed like any other.
#:
#: 0.26.4 is the last of the 0.26 line and ships CPython 3.12, which satisfies
#: this project's `requires-python = ">=3.11"`.
PYODIDE_VERSION = "0.26.4"

#: The default `indexURL`: the directory `loadPyodide` fetches its own wasm and
#: stdlib from. A trailing slash, because that is what `indexURL` wants.
PYODIDE_URL = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE_VERSION}/full/"

#: Every member of the archive carries this timestamp instead of its mtime.
#:
#: The zip has to be byte-identical across restarts or the ETag is noise: a
#: checkout has whatever mtimes `git` happened to write, a container rebuild
#: has different ones, and a browser that had the archive cached would fetch
#: 300 KB again for a package that did not change. 1980-01-01 is the zero of
#: the DOS timestamp the format stores, so it is the one date that cannot be
#: mistaken for information.
ARCHIVE_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


def pyodide_archive() -> bytes:
    """This package's `.py` files as a zip, deterministically.

    A ZIP AND NOT A WHEEL. There is no build backend in the tab: installing a
    wheel means `micropip`, which means a package index, a resolver and a
    network round trip per dependency, to install a package that has no
    dependencies. `pyodide.unpackArchive` takes these bytes and puts the
    directory straight on `sys.path`, which is the whole of what is needed.
    The archive is around 200 KB, which is smaller than the editor page that
    asks for it.

    WHAT IS DELIBERATELY LEFT OUT. Anything that is not a `.py` file in this
    package: `editor.html` (the page asking for the archive already is it), the
    example documents (the page has the document it is editing), the tests, and
    everything outside the package directory. Nothing here needs a compiler --
    that is the property that makes a zip enough, and it is worth keeping: a
    single C extension in this package would turn this endpoint into a build
    system.

    Rebuilt per request rather than cached, because the cost is a few
    milliseconds of deflate against a source tree an editor reloads once per
    page, and because a cache would mean a developer's edit needs a restart
    rather than a refresh to reach the tab.
    """
    package = Path(__file__).parent
    buffer = io.BytesIO()
    # Sorted, so the member order is a fact about the package and not about
    # the order the filesystem happened to walk it.
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for source in sorted(package.rglob("*.py")):
            if "__pycache__" in source.parts:
                continue
            arcname = f"{package.name}/{source.relative_to(package).as_posix()}"
            info = zipfile.ZipInfo(arcname, date_time=ARCHIVE_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            # 0644, spelled the way the zip format spells it. Taken from the
            # constant rather than from the file, for the same reason the
            # timestamp is.
            info.external_attr = 0o644 << 16
            archive.writestr(info, source.read_bytes())
    return buffer.getvalue()


def _weak(etag: str) -> str:
    """An ETag with any `W/` prefix taken off, for comparison."""
    return etag[2:] if etag.startswith("W/") else etag


@app.get("/pyodide/model_based.zip", include_in_schema=False)
def pyodide_package(if_none_match: str | None = Header(None)) -> Response:
    """The archive, with an ETag strong enough to be worth revalidating.

    Strong rather than weak: these bytes are a digest of themselves, so two
    responses with the same ETag really are byte-identical and a client may
    treat them as interchangeable for anything, including a subresource
    integrity check.

    `If-None-Match` gets a 304 with no body. The editor asks for this on every
    load, and 300 KB per reload of a package that changes on deploys is the
    difference between a tool that feels local and one that does not.
    """
    blob = pyodide_archive()
    etag = f'"{hashlib.sha256(blob).hexdigest()}"'
    if if_none_match is not None:
        offered = {_weak(value.strip()) for value in if_none_match.split(",")}
        if etag in offered or "*" in offered:
            return Response(status_code=304, headers={"ETag": etag})
    return Response(
        content=blob,
        media_type="application/zip",
        headers={
            "ETag": etag,
            # Revalidate every time: the archive is the code, and a cached
            # copy of yesterday's code running against today's server is the
            # one bug this endpoint could introduce that nobody would guess.
            "Cache-Control": "no-cache",
            "Content-Disposition": 'attachment; filename="model_based.zip"',
        },
    )


# ==========================================================================
# The device: plan, bridge, observe.
#
# The split between these three is the design. Everything that needs a
# compiler happens in `/device/plan`; everything that needs a serial port
# happens in the BROWSER, over Web Serial or over the bridge below; and the
# comparison against the model happens in `/device/observe`, where the model
# already lives. The browser never learns the wire format -- it moves bytes
# and asks what they meant, so there is no second implementation of the
# message layout to drift.
# ==========================================================================

from model_based.device import CHIPS, device_from_dict  # noqa: E402
from model_based.esp_rom import Application, Link, VirtualDevice, VirtualLink  # noqa: E402
from model_based.esp32 import chip_summary  # noqa: E402
from model_based.codegen_wasm import ABI as WASM_ABI, WASM_TARGET  # noqa: E402
from model_based.verify import (  # noqa: E402
    artifact,
    build_pipeline,
    build_root,
    cobs_decode,
    cobs_encode,
    compare_observed,
    decode_message,
    default_script,
    encode_message,
    installed_targets,
    verify as verify_document,
)

#: Build key -> what a bridged device should run. Populated by `/device/plan`,
#: because the bridge must serve the binary that was just verified rather than
#: whatever was built last.
_BRIDGES: dict[str, dict[str, Any]] = {}


def _device(body: dict[str, Any]):
    document = _document(body)
    section = body.get("device")
    if not section:
        raise HTTPException(
            status_code=422,
            detail="the document has no `device` section, so there is nothing to flash",
        )
    try:
        return document, device_from_dict(section)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"malformed device: {exc}") from None


@app.get("/device/chips")
def device_chips() -> dict[str, Any]:
    """The parts this can build for, with the magic values used to identify them."""
    return chip_summary()


def _chip_summary_for(name: str) -> dict[str, Any]:
    """What the browser's flasher needs, and nothing that does not apply.

    `magic` and `flash_offset` belong to the ESP ROM loader. A part flashed
    another way gets neither rather than getting zeros, because a zero offset
    and an empty magic list are values the flasher would happily act on.
    """
    chip = CHIPS.get(name)
    if chip is None:
        return {"name": name, "family": "", "target": "", "magic": [],
                "flash_offset": 0}
    summary = {"name": name, "family": chip.family, "target": chip.target,
               "flash_method": chip.flash_method}
    if chip.esp is not None:
        summary["magic"] = [f"0x{m:08x}" for m in chip.esp.magic]
        summary["flash_offset"] = chip.esp.flash_offset
    return summary


@app.post("/device/plan")
def device_plan(body: dict[str, Any]) -> dict[str, Any]:
    """Everything up to the serial port: validate, generate, build, image.

    Returns the image itself, the exchange script, and the bridge address, so
    the caller can carry on into a port without asking anything else.
    """
    document, binding = _device(body)
    chip = CHIPS.get(binding.chip)
    if chip is not None and chip.family != "esp":
        # The browser's flasher IS the ESP ROM loader protocol -- SLIP frames,
        # chip-detect magic, `SPI_FLASH_MD5`. None of it applies to a part
        # flashed over SWD, and letting this fall through would report "the
        # build did not get as far as an image" about a build that succeeded
        # and produced exactly what it should have.
        raise HTTPException(
            status_code=422,
            detail=(f"{binding.chip} is a {chip.family} part, flashed with "
                    f"{chip.flash_method}. This endpoint drives the ESP ROM "
                    "serial loader, which that part does not speak. Build and "
                    f"verify it from the command line: mbsys verify <doc>."),
        )
    report, image, steps = build_pipeline(document, binding, build=body.get("build", True))
    result: dict[str, Any] = {
        "ok": report.ok and image is not None,
        "stages": [s.as_dict() for s in report.stages],
        "chip": _chip_summary_for(binding.chip),
        "baud": binding.baud,
        # Which reset sequence the part needs. Without it the browser guessed,
        # and guessed the one for boards with a USB-serial bridge -- on a part
        # whose own USB controller wants a different dance entirely.
        "interface": binding.interface,
    }
    if image is None:
        return result

    key = build_root(document, binding).name
    _BRIDGES[key] = {
        "chip": binding.chip,
        "simulator": str(artifact(build_root(document, binding), "sim")),
    }
    result.update({
        "image_base64": base64.b64encode(image.data).decode("ascii"),
        "image": image.summary(),
        "steps": [s.as_dict() for s in steps],
        "bridge": f"/device/serial?key={key}",
    })
    return result


@app.post("/device/wasm")
def device_wasm(body: dict[str, Any]) -> dict[str, Any]:
    """The model compiled to WebAssembly, for the page to run itself.

    What comes back is a module and the shape of its clock, and nothing else:
    the page needs no glue, because the interface is seven C functions and a
    linear memory. Notably absent is any decoder -- `WasmPort` moves bytes into
    and out of that memory and knows nothing about COBS or channel indices, so
    the rule that framing is decoded on the server is not weakened by this. It
    is strengthened: the framing running in the page is now the GENERATED RUST
    the board runs rather than hand-written JavaScript that resembles it.
    """
    document, binding = _device(body)
    report, _image, _steps = build_pipeline(
        document, binding, build=body.get("build", True), wasm=True,
        # The page needs the module and nothing after it. Building the chip
        # image too would make "run the model in this tab" wait for -- and on
        # a machine without the part's toolchain, fail at -- something it does
        # not use.
        stop_after="build-wasm")
    built = next((s for s in report.stages if s.name == "build-wasm"), None)
    result: dict[str, Any] = {
        "ok": built is not None and built.ok,
        "stages": [s.as_dict() for s in report.stages],
        "target": WASM_TARGET,
        "abi": list(WASM_ABI),
        # In `tick` index order, which is also the order `push_stream` fires
        # them in and the order the host simulator fires them in.
        "timers": [{"event": timer.event, "period_ms": timer.period_ms}
                   for timer in binding.timers],
        # The same exchange script `verify` sends a board, so the page's
        # comparison is the project's comparison and not a second one.
        "steps": [step.as_dict() for step in default_script(document, binding)],
    }
    if not result["ok"]:
        return result
    module = artifact(build_root(document, binding), "wasm.wasm")
    result["module_base64"] = base64.b64encode(module.read_bytes()).decode("ascii")
    result["bytes"] = module.stat().st_size
    return result


class ObservedIn(BaseModel):
    document: dict[str, Any]
    observed_hex: str = Field(
        "", description="every byte the device sent after booting, in order"
    )


@app.post("/device/observe")
def device_observe(body: ObservedIn) -> dict[str, Any]:
    """Compares what a device said against what the model says it should have.

    This is the step that makes a flash a verification. Everything before it
    proves that the bytes arrived; only this proves that the program they
    encode behaves like the model that produced them.
    """
    document, binding = _device(body.document)
    try:
        observed = bytes.fromhex(body.observed_hex)
    except ValueError:
        raise HTTPException(status_code=422, detail="observed_hex is not hex") from None
    steps = default_script(document, binding)
    ok, rows = compare_observed(document, binding, steps, observed)
    return {
        "ok": ok,
        "rows": rows,
        "matched": sum(1 for row in rows if row["match"]),
        "total": len(rows),
    }


@app.post("/device/live")
def device_live(body: ObservedIn) -> dict[str, Any]:
    """Decodes whatever a running device has said, with nothing to compare to.

    `/device/observe` answers "did the part do what the model said". This
    answers "what is the part doing", which is the question somebody watching
    a node actually has -- and there is no script behind it, because a node
    running on its own timer is not answering anything.

    The decode is the same `cobs_decode` and `decode_message` the comparison
    uses. A second implementation of it in the browser would be a second thing
    to keep right, and the frames would disagree in exactly the cases worth
    watching.
    """
    document, binding = _device(body.document)
    if binding.telemetry is None:
        raise HTTPException(
            status_code=422,
            detail="this device publishes no telemetry, so there is nothing to watch")
    try:
        observed = bytes.fromhex(body.observed_hex)
    except ValueError:
        raise HTTPException(status_code=422, detail="observed_hex is not hex") from None

    from model_based.verify import watched

    return watched(document, binding, observed)


class TuneIn(BaseModel):
    document: dict[str, Any]
    values: dict[str, float] = Field(
        default_factory=dict,
        description="tuning message field -> the value to send")


@app.post("/device/tune")
def device_tune(body: TuneIn) -> dict[str, Any]:
    """The bytes that write a parameter on a running device.

    Encoded here rather than in the browser for the same reason the decode is:
    the wire layout is fixed, little-endian and checked, and a second encoder
    would be a second thing that could be wrong about it.
    """
    document, binding = _device(body.document)
    if binding.tuning is None:
        raise HTTPException(
            status_code=422,
            detail="this device accepts no tuning; nothing can be written to it")
    assert document.channels is not None
    topics = document.channels.channels_by_name()
    types = document.channels.types_by_name()
    channel = topics[binding.tuning.channel]
    message = types[channel.type]
    index = [c.name for c in document.channels.channels].index(channel.name)
    values = {f.name: float(body.values.get(f.name, 0.0)) for f in message.fields}
    payload = bytes([index]) + encode_message(message, values)
    return {
        "frame_hex": (cobs_encode(payload) + b"\x00").hex(),
        "values": values,
        "writes": {field: target
                   for field, target in binding.tuning.fields.items()},
    }


@app.post("/device/verify")
def device_verify(body: dict[str, Any]) -> dict[str, Any]:
    """The whole chain against the virtual device, without a browser.

    The path CI takes. The browser runs the same stages over a real port.
    """
    document, binding = _device(body)
    return verify_document(document, binding, build=body.get("build", True)).as_dict()


#: What `?target=` may name, and the only things it may name.
#:
#: Three ends for one socket. `virtual-device` is the ESP ROM loader in Python,
#: which is what the browser's flasher was written against. `virtual-host` is
#: the payload loader answered in this process. `renode` is the payload loader
#: answered by the real host firmware, executing real instructions in an
#: emulator. The bridge below is the same code for all three, because the only
#: thing that differs is which `Link` is on the far end.
SERIAL_TARGETS = ("virtual-device", "virtual-host", "renode")


class _NoLink(Exception):
    """Why this deployment cannot put the requested thing on the socket.

    Carried as an exception rather than returned as a `None` so that the
    refusal reason travels with the refusal: the one failure this endpoint
    must never have is accepting a socket and then saying nothing, and a
    reason that gets dropped on the way out is how that happens.
    """


def _virtual_device_link(key: str, clock: str) -> Link:
    """Today's behaviour, unchanged: a virtual ESP32 running the host build."""
    entry = _BRIDGES.get(key)
    if entry is None:
        raise _NoLink("unknown bridge key; plan first")
    simulator = Path(entry["simulator"])
    # `clock=stream` makes the simulator's timers fire on the input stream
    # rather than on the wall clock, which is what the verification flow needs
    # and what the live view must NOT have: a node that only speaks when
    # spoken to is precisely not the thing being watched.
    args = ("--clock=stream",) if clock == "stream" else ()
    return VirtualLink(VirtualDevice(
        chip=entry["chip"],
        application=Application(simulator, args) if simulator.exists() else None,
    ))


def _virtual_host_link() -> Link:
    """The payload loader, answered by Python running the payload itself."""
    try:
        from model_based.payload_loader import VirtualHost, VirtualHostLink
    except ImportError:
        raise _NoLink("this build has no model_based.payload_loader") from None
    try:
        host = VirtualHostLink(VirtualHost())
    except ImportError:
        # `wasmtime` is imported where the payload is actually run, so its
        # absence can arrive here rather than at the import above.
        raise _NoLink("virtual-host needs wasmtime (pip install wasmtime)") from None
    except (AttributeError, TypeError, OSError) as exc:
        raise _NoLink(f"the virtual host would not start: {exc}"[:110]) from None
    return _as_link(host, "the virtual host")


def _renode_link(key: str, chip: str) -> tuple[Link, Any]:
    """A Renode instance of its own, and the session to shut down after it.

    Per connection rather than shared: two tabs pointed at one emulator would
    interleave their loader conversations into one stream, and the resulting
    digest mismatch would be blamed on the payload.
    """
    try:
        from model_based import renode as renode_module
    except ImportError:
        raise _NoLink("this build has no model_based.renode") from None
    if renode_module.renode_binary() is None:
        raise _NoLink("renode is not on PATH (install it from renode.io)")

    # Where the part's name comes from was left open, so: `?chip=` first,
    # because a page that wants Renode may have nothing planned -- the whole
    # point of the emulator is reaching a part nobody has -- and the planned
    # bridge second, so a caller that just planned a build does not have to
    # repeat what it already told the server.
    wanted = chip or (_BRIDGES.get(key) or {}).get("chip") or ""
    if not wanted:
        raise _NoLink("renode needs a part: pass ?chip=... or plan first")

    try:
        from model_based.wasm_host import build_host
    except ImportError:
        raise _NoLink(f"the host firmware was not built for {wanted}") from None
    try:
        build = build_host(wanted)
        elf = getattr(build, "elf", None)
    except (AttributeError, TypeError, ValueError, OSError) as exc:
        raise _NoLink(f"the host firmware was not built: {exc}"[:110]) from None
    if elf is None or not Path(elf).exists():
        raise _NoLink(f"the host firmware was not built for {wanted}")

    try:
        session = renode_module.Renode.start(elf)
        link = session.link()
    except (AttributeError, TypeError, OSError) as exc:
        raise _NoLink(f"renode would not start: {exc}"[:110]) from None
    return _as_link(link, "renode"), session


def _as_link(candidate: Any, what: str) -> Link:
    """Whatever the collaborator handed back, as something the bridge can use.

    `payload_loader` and `renode` are landing alongside this, and whether the
    thing they return IS a `Link` or HAS one is their call to make. Both
    spellings are accepted, and anything that is neither is refused here --
    where the reason can still be spoken into the socket -- rather than
    failing on the first `write` with the socket already open and silent.
    """
    if hasattr(candidate, "write") and hasattr(candidate, "read_available"):
        return candidate
    maker = getattr(candidate, "link", None)
    if callable(maker):
        made = maker()
        if hasattr(made, "write") and hasattr(made, "read_available"):
            return made
    raise _NoLink(f"{what} did not provide a serial link")


async def _bridge(websocket: WebSocket, link: Link) -> None:
    """Move bytes between a socket and a `Link`, and know nothing else.

    Written against `Link` and nothing more, which is the point of the
    refactor: there is one copy of the pump, the receive loop and the control
    channel, and adding an end to the socket adds a `Link` rather than a third
    near-copy of this loop to keep in step with the other two.

    Binary messages are serial bytes in both directions. Text messages are the
    control lines -- what DTR and RTS do to a real part, named by their effect.
    """

    async def pump() -> None:
        """Anything the far end says, unprompted."""
        while True:
            data = link.read_available()
            if data:
                await websocket.send_bytes(data)
            await asyncio.sleep(0.005)

    pumping = asyncio.create_task(pump())
    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            payload = message.get("bytes")
            if payload is not None:
                link.write(payload)
                # Drained here as well as in the pump so an answer to a
                # command goes out with the command rather than up to a poll
                # interval later: a flasher measuring its own round trips
                # should be measuring the protocol, not this loop's sleep.
                reply = link.read_available()
                if reply:
                    await websocket.send_bytes(reply)
                continue
            text = message.get("text")
            if text:
                control = json.loads(text)
                if control.get("signal") == "reset":
                    try:
                        link.reset(into_bootloader=bool(control.get("bootloader", True)))
                    except NotImplementedError:
                        # A far end with no reset line says so, rather than
                        # letting the caller believe a part was rebooted.
                        await websocket.send_text(json.dumps(
                            {"reset": False,
                             "reason": "this link has no reset line"}))
                        continue
                    await websocket.send_text(json.dumps({"reset": True}))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        pumping.cancel()


@app.websocket("/device/serial")
async def device_serial(websocket: WebSocket, key: str = "", clock: str = "",
                        target: str = "", chip: str = "") -> None:
    """Something that speaks a serial protocol, on the other end of a socket.

    This exists so the code in the BROWSER can be tested. The flasher's SLIP
    framing, command packets and digest check -- and now the payload loader's
    deploy and digest -- are code that will one day be pointed at somebody's
    board; running them against an implementation of the same documented
    protocol in this process is how they get exercised before that day.

    `target` picks which end that is, and defaults to the ESP ROM loader so
    every caller written before this parameter existed keeps working:

    - `virtual-device`  a virtual ESP32 running the generated host build.
    - `virtual-host`    the payload loader, answered by Python.
    - `renode`          the payload loader, answered by the host firmware
                        executing real instructions under an emulator.

    An unavailable target is REFUSED WITH A REASON before the bridge starts.
    That is the expensive failure this endpoint can have: a socket that
    connects, reports itself open to the page, and then never says anything
    looks exactly like a model that produces no telemetry, and the hours go
    into the model. A close code and a sentence cost nothing and name the
    thing to install.
    """
    await websocket.accept()
    wanted = target or "virtual-device"
    if wanted not in SERIAL_TARGETS:
        await websocket.close(
            code=1008,
            reason=f"unknown target {target!r}; use {', '.join(SERIAL_TARGETS)}")
        return

    session: Any = None
    try:
        if wanted == "virtual-device":
            link = _virtual_device_link(key, clock)
        elif wanted == "virtual-host":
            link = _virtual_host_link()
        else:
            link, session = _renode_link(key, chip)
    except _NoLink as exc:
        await websocket.close(code=1008, reason=str(exc))
        return

    try:
        await _bridge(websocket, link)
    finally:
        link.close()
        # Renode is a process of its own, started for this connection. Nothing
        # else will notice that the socket went away.
        if session is not None:
            stop = getattr(session, "stop", None) or getattr(session, "close", None)
            if callable(stop):
                stop()


#: The tools a `missing` line may tell somebody to install, and the only ones.
#:
#: Exported so `tests/test_editor_service.py` can assert an exact set rather
#: than a substring pair. The test used to check that each reason mentioned
#: "rustup" or "espup", which passes for a reason that mentions rustup and
#: names nothing to run -- and passes for a reason naming a tool this project
#: has never heard of. What an operator needs from that field is the name of a
#: thing they can go and install; this is the list of names that qualify.
INSTALLABLE = ("rustup", "espup", "cargo", "probe-rs", "wasmtime", "renode")


def _hosts(probe: Any) -> dict[str, Any]:
    """Which of the two payload hosts this deployment can actually run.

    Same discipline as `chips`: a `missing` line names a thing somebody can go
    and install, because "virtual-host: unavailable" is a fact nobody can act
    on. The modules are imported here rather than at the top of the file
    because they are optional -- a deployment that only serves the editor has
    no reason to carry a wasm runtime -- and because an absent one should read
    as an unavailable host rather than as a service that will not start.
    """
    host_missing: list[str] = []
    try:
        import wasmtime  # noqa: F401
    except ImportError:
        host_missing.append("wasmtime is not installed (pip install wasmtime)")
    else:
        try:
            # The name the bridge reaches for, not merely the module: a build
            # that half-landed the loader would otherwise report a host this
            # deployment cannot actually put on a socket, and `/capabilities`
            # exists precisely so that answer is trustworthy.
            from model_based.payload_loader import VirtualHost  # noqa: F401
        except ImportError:
            host_missing.append("model_based.payload_loader has no VirtualHost in "
                                "this build, so wasmtime has nothing to host")

    renode_missing: list[str] = []
    version: str | None = None
    try:
        from model_based import renode as renode_module
    except ImportError:
        renode_missing.append("model_based.renode is missing from this build, so "
                              "a renode binary here could not be driven")
    else:
        binary = renode_module.renode_binary()
        if binary is None:
            renode_missing.append("renode is not on PATH (install it from renode.io)")
        else:
            version = probe(binary, "--version")

    return {
        "virtual-host": {"available": not host_missing, "missing": host_missing},
        "renode": {"available": not renode_missing, "missing": renode_missing,
                   "version": version},
    }


@app.get("/capabilities")
def capabilities() -> dict[str, Any]:
    """What THIS deployment can actually do.

    A hosted instance is not interchangeable with a laptop. It may have no Rust
    toolchain, or only the RISC-V targets, or no espflash -- and the difference
    decides whether a given model can be built at all. Discovering that as a
    wall of cargo output after pressing a button is the worst version of the
    news; an operator should be able to curl it, and the editor should be able
    to say so before the button is pressed.

    `pyodide` says where the page's own Python comes from. The version is
    pinned in `PYODIDE_VERSION`, and `MBSE_PYODIDE_URL` overrides the URL it
    is fetched from: that is the escape hatch for an air-gapped deployment, or
    one whose browsers cannot reach a CDN, and it should point at a copy of
    the SAME release served from wherever they can reach. `hosts` says which
    ends `/device/serial` can put on a socket here, and why not, when not.
    """
    import subprocess as _sp

    from model_based.verify import CARGO

    def probe(*command: str) -> str | None:
        try:
            done = _sp.run(command, capture_output=True, text=True, timeout=20)
        except (OSError, _sp.SubprocessError):
            return None
        return done.stdout.strip().splitlines()[0] if done.returncode == 0 else None

    targets: set[str] = set()
    toolchains: set[str] = set()
    if CARGO is not None:
        listed = probe("rustup", "target", "list", "--installed")
        if listed is not None:
            done = _sp.run(["rustup", "target", "list", "--installed"],
                           capture_output=True, text=True, timeout=20)
            targets = {line.strip() for line in done.stdout.splitlines() if line.strip()}
        done = _sp.run(["rustup", "toolchain", "list"], capture_output=True,
                       text=True, timeout=20)
        toolchains = {line.split()[0] for line in done.stdout.splitlines() if line.strip()}

    chips = {}
    for name, chip in sorted(CHIPS.items()):
        missing = []
        if CARGO is None:
            missing.append("cargo is not installed (install it with rustup)")
        else:
            if chip.toolchain != "stable" and chip.toolchain not in toolchains:
                missing.append(
                    f"the {chip.toolchain!r} toolchain (install it with `espup install`)"
                )
            if chip.target not in targets and chip.toolchain == "stable":
                missing.append(f"the {chip.target} target "
                               f"(`rustup target add {chip.target}`)")
        chips[name] = {"target": chip.target, "toolchain": chip.toolchain,
                       "buildable": not missing, "missing": missing}

    # Said before the button is pressed, for the same reason Web Serial is:
    # the alternative is a person waiting through a build for a wall of cargo
    # output whose first line is the only one that mattered.
    wasm_missing = []
    if CARGO is None:
        wasm_missing.append("cargo is not installed (install it with rustup)")
    elif WASM_TARGET not in targets:
        wasm_missing.append(f"the {WASM_TARGET} target "
                            f"(`rustup target add {WASM_TARGET}`)")

    return {
        "cargo": probe(CARGO, "--version") if CARGO else None,
        "espflash": probe("espflash", "--version"),
        "chips": chips,
        "wasm": {
            "target": WASM_TARGET,
            # Always `stable`: a browser artefact should not need a vendor's
            # fork of Rust, and the build overrides any `rust-toolchain.toml`
            # the chip binding pinned.
            "toolchain": "stable",
            "buildable": not wasm_missing,
            "missing": wasm_missing,
        },
        # Where the page's own Python comes from, and where it puts this
        # package. `MBSE_PYODIDE_URL` is the escape hatch for a deployment
        # that cannot reach a CDN -- an air-gapped network, or a browser
        # behind a policy that blocks jsdelivr -- and points at a copy of the
        # same release served from anywhere else. The archive is always local,
        # because it is this package and no CDN has it.
        "pyodide": {
            "version": PYODIDE_VERSION,
            "url": os.environ.get("MBSE_PYODIDE_URL") or PYODIDE_URL,
            "archive": "/pyodide/model_based.zip",
        },
        # Which ends `/device/serial?target=` can actually put on a socket
        # here. Said before the connection for the same reason the rest is
        # said before the button: a bridge that accepts and then goes silent
        # is the most expensive way to learn that a runtime is missing.
        "hosts": _hosts(probe),
        # Web Serial is gated on a secure context, which the SERVER decides by
        # how it is exposed. Said here so an operator sees it next to the rest.
        "note": (
            "Flashing from the browser needs Web Serial, which browsers offer "
            "only to a secure context: serve this over https, or reach it on "
            "localhost. Behind a TLS-terminating proxy, that is satisfied."
        ),
    }
