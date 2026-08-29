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

import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from model_based.blocks import BlockError, BlockKind, catalogue
from model_based.codegen import generate_cargo_toml, generate_lib_rs, write_project
from model_based.graph import (
    BlockGraph,
    BlockInstance,
    Connection,
    Endpoint,
    GraphError,
    resolve,
    schedule,
)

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


class GraphIn(BaseModel):
    name: str = "generated_model"
    blocks: list[BlockIn] = Field(default_factory=list)
    connections: list[ConnectionIn] = Field(default_factory=list)
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)

    def to_graph(self) -> BlockGraph:
        return BlockGraph(
            name=self.name,
            blocks=[BlockInstance(b.id, b.kind, dict(b.params)) for b in self.blocks],
            connections=[
                Connection(
                    Endpoint(c.source.block, c.source.port),
                    Endpoint(c.target.block, c.target.port),
                )
                for c in self.connections
            ],
            inputs=list(self.inputs),
            outputs=list(self.outputs),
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
    """The Kahn order alone -- useful for showing a loop without generating."""
    graph = graph_in.to_graph()
    try:
        kinds = resolve(graph, catalogue())
        return {"order": schedule(graph, kinds)}
    except (BlockError, GraphError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@app.post("/generate")
def generate(graph_in: GraphIn) -> dict[str, Any]:
    """The sources, without compiling."""
    graph = graph_in.to_graph()
    try:
        return {
            "Cargo.toml": generate_cargo_toml(graph),
            "src/lib.rs": generate_lib_rs(graph, catalogue()),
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
            "src/lib.rs": generate_lib_rs(graph, catalogue()),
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
        root = write_project(graph, catalogue(), tmp)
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
