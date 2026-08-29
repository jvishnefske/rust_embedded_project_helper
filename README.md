# model-based

A small model-based systems engineering core: a typed element/relation model,
requirement traceability, and the consistency checks worth running over the
pair.

No third-party dependencies. Python >= 3.11.

## Quick start

```sh
PYTHONPATH=src python3 -m model_based.cli example.json
```

```
WARNING: unsatisfied: R2: no element satisfies it and it has no children to inherit from
WARNING: untraced-element: bus: interface satisfies no requirement
WARNING: untraced-element: spare: component satisfies no requirement
WARNING: unverified: R1.2: nothing verifies it
WARNING: unverified: R2: nothing verifies it

5 elements, 4 requirements: 0 error(s), 5 warning(s)
```

Note what is *not* reported: `R1` has no satisfying element of its own, but its
children do, so it is covered.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -t tests
```

The suite is stdlib `unittest`, so it runs with nothing installed. `pytest`
executes the same files unchanged if you prefer it (`pip install -e '.[dev]'`).

## Layout

| module | what it holds |
|---|---|
| `model.py` | the system structure: typed `Element`s joined by typed `Relation`s |
| `requirements.py` | `Requirement`s, their hierarchy, and `Trace` links into the model |
| `validate.py` | the consistency checks, returning `Finding`s |
| `io.py` | load/save one JSON document holding both halves |
| `cli.py` | the `mbse` command |

## Design decisions

These are the choices most likely to be questioned later, so they are stated
rather than left to be inferred.

**Structure and intent are separate, joined only by explicit links.** Nothing
infers that an element satisfies a requirement from naming, containment or any
other heuristic. A trace link is a claim someone made. The whole point of the
discipline is that an unsatisfied requirement is *visible*, and a tool that
guesses at satisfaction hides exactly the gap you built it to find.

**The metamodel is open.** An element's `kind` is free text, not a closed enum.
A fixed vocabulary is the thing most likely to be wrong on day one, and
widening one later breaks every stored model. `validate` reads `kind` and a
project can be as strict as it likes without the core committing to a
vocabulary.

**Errors are refused at insertion; gaps are reported.** A duplicate id or a
relation naming a missing element is refused by `Model` immediately — the first
makes load order significant, the second makes every traversal through it
wrong. Neither belongs in a findings list nobody reads. What `validate` reports
is the softer class: things that are true but incomplete.

**Two severities, and incompleteness is not breakage.** `ERROR` means some
claim in the model is false (a trace naming an element nobody defined).
`WARNING` means the model is coherent but incomplete — the normal state of a
system under design, which must not fail a build by default. `--strict` is
there for a gate that wants otherwise.

**Findings are sorted deterministically.** Two runs over the same input produce
identical output, because a report you cannot diff is one nobody notices a
regression in.

**A parent requirement is covered by its children.** Reporting every parent as
unsatisfied would make any hierarchical model noisy, and noisy reports get
muted. This is the single most load-bearing behaviour in `validate`, and it has
its own test.

## Document schema

One file holds both halves — a model and the requirements it satisfies are only
meaningful together, and splitting them makes a half-loaded state
representable.

```json
{
  "elements":     [{"id": "..", "kind": "..", "name": "?", "attrs": {}}],
  "relations":    [{"source": "..", "kind": "..", "target": ".."}],
  "requirements": [{"id": "..", "text": "..", "parent": "?", "attrs": {}}],
  "traces":       [{"source": "..", "kind": "satisfies|verifies|refines",
                    "requirement": ".."}]
}
```

Load order is fixed: elements before relations, requirements before traces,
because each later kind checks the earlier one's endpoints.

## The block compiler (MBD)

A second, independent half: a block graph goes in, a **complete, compiling
`no_std` cargo project** comes out. `POST /compile` generates it *and builds
it*, so the answer is backed by rustc rather than by a template renderer.

```sh
.venv/bin/uvicorn model_based.service:app --reload      # needs: uv pip install fastapi uvicorn
curl -s localhost:8000/blocks | jq
curl -s -X POST localhost:8000/compile -H 'content-type: application/json' \
     -d @example-model.json | jq '.ok, .sources["src/lib.rs"]'
```

| endpoint | what it does |
|---|---|
| `GET /blocks` | the catalogue, with each kind's direct-feedthrough flag |
| `POST /schedule` | the Kahn order alone — shows an algebraic loop without generating |
| `POST /generate` | the sources, uncompiled |
| `POST /compile` | generates a project, runs `cargo build`, returns sources either way |

### Why blocks are data, not crates

This is the decision most worth arguing with, so here is the reasoning.

The usual options for a plugin registry in Rust are manual trait wiring, a
link-time registry (`linkme`/`inventory` distributed slices), feature flags, or
a `build.rs` that generates a manifest. For a *generated* project the question
partly dissolves: **the generator already knows the complete block set when it
writes the file**, so it *is* the manifest generator. That is the `build.rs`
option, for free, with no build-pipeline setup.

What is left is where contributed blocks live, and this project makes them
**data** (a catalogue row: ports, params, and a Rust body) rather than Rust
crates. That buys three things a distributed slice cannot:

- **No linker magic.** `#[distributed_slice]` depends on section placement,
  which is exactly what goes wrong under a custom embedded linker script — the
  Embassy/`no_std` case this targets.
- **No service recompile to add a block.** A block is a row.
- **Static dispatch in the output.** The schedule is straight-line code, so the
  optimiser sees the whole graph. No `dyn`, no registry, no allocation. A test
  asserts the generated source contains neither `dyn ` nor `distributed_slice`.

The cost is real: a block body is a Rust string Python cannot type-check. It is
paid back by the compile oracle — a malformed body fails with a genuine rustc
diagnostic attached to the model that caused it, which is verified by a test
that feeds in a deliberately broken block and asserts `E0425`.

If blocks ever need to be *Rust crates* contributed by third parties, that is
the point where `inventory` earns its keep — and the recommendation would flip.

### Direct feedthrough, and algebraic loops

The scheduler is Kahn's algorithm, but an edge is an ordering constraint **only
when it lands on a direct-feedthrough input**. A stateful block (`UnitDelay`,
`Integrator`) outputs last step's value, so a connection into it constrains
nothing this step — which is precisely what turns a feedback loop into
something schedulable.

A cycle that survives that rule is an **algebraic loop**: no evaluation order
exists. The service returns 422 and names the blocks, rather than picking an
arbitrary order and returning a plausible wrong answer.

Generated code puts every stateful `output()` first and every `update()` last,
so "last step's value" stays true. That ordering has its own test, because
getting it wrong is a semantic error no compiler can catch.

### Status

Early, and honestly so. Works: the catalogue, resolution, Kahn scheduling with
loop detection, `no_std` codegen, and the compile oracle. Not there yet: `f32`
is the only signal type, blocks have exactly one output, there is no
multi-rate/task partitioning, no simulation, and no `Cargo.toml` dependency
injection for blocks that need a crate.

## Status (MBSE core)

Early. The core, traceability and validation work and are tested; there is no
diagram export, no query language, and no incremental/merge story for models
assembled from several files.
