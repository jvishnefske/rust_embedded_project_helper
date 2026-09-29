# model-based

**Your model is text your team reviews, and the code generated from it is
checked against the model rather than trusted.**

A block diagram, its state machines, its equations and the requirements it has
to meet live in one JSON document. From that document this generates `no_std`
Rust, compiles it, runs it, and compares every telemetry frame it produces
against the model's own interpreter — so the generated code is evidence, not a
promise. For the block diagram that comparison is driven by the document's own
scenarios and made on `f32` bit patterns: `mbsys check --against-generated`
compiles the crate, replays every scenario through it, and exits non-zero
naming the signal and the step where the compiled control law and the model
first disagree. The same document also diffs against its own previous version to say
which *requirement* a change broke, and runs on seven realisations at once to
show they all still say the same thing.

No third-party dependencies. Python >= 3.11.

## Quick start

Nothing to install. From a clone:

```sh
PYTHONPATH=src python3 -m model_based.system_cli demo   # the worked example, end to end
PYTHONPATH=src python3 -m model_based.system_cli new > model.json
```

That form leads because it is the one that always works. `pip` is absent from
a NixOS dev shell, from a pipx-only setup, and from a Debian box under PEP 668;
on this machine `python3 -m pip` reports *No module named pip* and even
`python3 -m venv` fails, because `ensurepip` is a separate package there. A
quick start opening with `pip install -e .` therefore opens with a command a
fair number of readers cannot run — and `mbsys` is then not on PATH for the
line after it.

If you want `mbsys` on PATH, use something that can install:

```sh
uv venv && uv pip install -e .        # then: .venv/bin/mbsys demo
uv run --with-editable . mbsys demo   # or, without managing a venv at all
```

**The rest of this file writes `mbsys ...`.** Every one of those is
`PYTHONPATH=src python3 -m model_based.system_cli ...` from a clone.

### What `demo` does, and what it needs

`demo` takes the worked example from a plain-text model to `no_std` Rust,
compiles it, runs it, and compares every frame it produces against the model's
own interpreter — then tells you to change a guard and watch the one-line `git
diff` move the generated code with it. A second when the build cache is warm,
half a minute the first time, because that first run is compiling an esp-hal
project.

**Compiling and comparing needs `cargo`,** which nothing installs for you.
Without it `demo` still runs and still exits 0 — it does not pretend, it stops
and says where:

```
VERIFY  the part nobody else does
--------------------------------------------------------------
  cargo is not on PATH, so this stops at generating.
  Install Rust and re-run to see the generated code compiled and
  its behaviour compared, frame by frame, against the model.
```

Generating alone is the ordinary half. Install Rust before judging this.

`new` is for when you would rather write your own: a small model that already
validates and passes its own check, with the explanation on stderr so the JSON
can be piped.

If you would rather read a finished model first, `mbsys example` prints one.

### Two commands worth trying after `demo`

These are the two that do something no text diff and no single test run can,
and they are otherwise buried a long way down this file.

**`mbsys review before.json after.json`** diffs *behaviour* between two
versions of a model and names the requirements that got worse. Here is a whole
change, as `git diff` shows it:

```diff
-      "params": { "lo": -1.0, "hi": 1.0 }
+      "params": { "lo": -100.0, "hi": 100.0 }
```

Nothing in those two lines mentions an actuator. `review` runs both versions
and says what they did (abridged; this is real output from the worked example
with that edit applied):

```
REGRESSIONS
  hard-over/within-actuator-range: met -> NOT MET
      verifies REQ-COMMAND-LIMIT
      command = 12.5 at t=0.05, where `fabs(x) <= 1.0` is false
  ...
BEHAVIOUR THAT LEAVES THE MODEL
  hard-over/command: moved by up to 15.38
  ...
  and 5 internal signal(s) downstream of these
WHAT CHANGED
  ~ block diagram.blocks[sat].params.hi: 1 -> 100
  ~ block diagram.blocks[sat].params.lo: -1 -> -100

5 requirement judgement(s) worse than before
```

It exits 1 when a requirement is worse off than it was, so it goes in a
pipeline beside the tests. The reasoning is under *Reviewing a change* below.

**`mbsys equivalence doc.json`** runs one document on every realisation
available — oracle, host binary, WebAssembly, a module emitted without a
compiler, virtual part, an emulated STM32 under Renode, browser, mesh pod,
real MCU — and puts them in one table. What makes it worth running is the
`skipped` column: it never reports success for a substrate that did not answer.

```
$ mbsys equivalence src/model_based/example-system.json
document 32ba965c1cf797808b4ebbcfebbfb9f9a9563e3390fb7d38016e224febd9e61c

substrate  frames  telemetry digest  status
oracle       10  2100e9472bf4504f  agrees
host         10  2100e9472bf4504f  agrees
wasm          -  ----------------  skipped: wasmtime is not installed
virtual      10  2100e9472bf4504f  agrees
browser       -  ----------------  skipped: playwright is not installed
mesh          -  ----------------  skipped: kubectl is not on PATH
mcu           -  ----------------  skipped: no --port given

AGREE across 3: oracle, host, virtual
```

Fewer than two answering is reported as `NOT COMPARED`, not as agreement.

Two of those rows need no Rust toolchain at all. `wasm-direct` compiles the
document straight to WebAssembly in Python — `mbsys wasm doc.json` — so a
contributor with neither cargo nor a board still gets a real comparison rather
than a table containing only the oracle agreeing with itself. `renode` goes
further and is the one that answers for the second deployment shape:

```
$ mbsys equivalence --substrate oracle --substrate wasm-direct \
      --substrate renode examples/sensor-node.json

substrate    frames  telemetry digest  status
oracle           16  c85358cf8724403c  agrees
wasm-direct      16  c85358cf8724403c  agrees
renode           16  c85358cf8724403c  agrees
```

## Two ways a model reaches a part

Everywhere above, **the model IS the firmware image**: a crate is generated,
compiled, and written whole, through a reset into the part's ROM loader. About
a minute per change.

The second way keeps a **model-independent host firmware** on the part and
sends the model to it as a **wasm payload**, written into a reserved flash slot
on a *running* board over the same link the telemetry comes back on. No reset,
no rebuild, and from the browser no cargo anywhere — the module is emitted by
this project's own Python running in the tab under Pyodide.

```
mbsys host-firmware --chip esp32c3             # build it; prints sizes and digests
mbsys host-flash --chip esp32c3 --port DEV     # once, the ordinary way
mbsys deploy doc.json --port DEV               # thereafter, as often as you like
mbsys deploy doc.json --virtual                # or against a host in this process
```

`deploy` ends in the same kind of ledger `verify` does, and the stage that
carries the claim is `verify-payload`: the part hashes the bytes **in its own
flash** and they must be the module that was packed. What this route does not
prove is the flash programming sequence — Renode's flash accepts writes
whatever the controller's lock bits say — which is why `HARDWARE.md` step 9
exists and why `DESIGN.md` lists it among the limits rather than burying it.

The rest of this file is the reasoning behind each piece.

## Every capability, and whether anyone can reach it

Three iterations running found the same defect: something modelled, validated,
generated, oracle-supported and tested, which the editor could not author. The
block graph, `compute`, `timers`, requirements and checks. No test fails for
that, because every other test drives the model directly.

`tests/test_editor_reaches_the_schema.py` is a **register**, not a detector.
Attempts at detecting it by pattern were wrong in both directions -- calling
`transitions[].internal` unreachable when it has a checkbox. So every field
the schema can carry is listed as reachable, with where, or deferred, with a
reason. A field that is neither fails the suite, so adding a capability means
deciding in writing whether a person can use it.

The field list is walked from the dataclasses rather than from a worked
example, because an example only exercises what somebody happened to write:
deriving it from the two documents missed `states[].parent` and
`transitions[].internal` completely. On its first run the register found
`channels[].channels[].depth`, which nobody had thought about either way.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -t tests
```

Stdlib `unittest`, so the whole suite runs with nothing installed. On a bare
interpreter — no `fastapi`, no `wasmtime`, no `playwright` — that command ends:

```
Ran 969 tests in 74.355s

OK (skipped=148)
```

Every one of the 148 names what it wanted — `playwright not installed` (76),
`fastapi not installed` (56), `wasmtime is not installed`, `espflash not on
PATH` — so a skipped test is something you can go and enable, not a silence.
`pytest` collects the same files unchanged if you prefer it
(`uv pip install -e '.[dev]'`, then `.venv/bin/python -m pytest`).

What each optional thing unlocks:

| present | what starts running |
|---|---|
| `cargo` | the generated Rust is compiled, run, and compared against the model |
| `espflash` | the image is checked byte-for-byte against another implementation |
| `fastapi` | the editor's endpoints |
| `playwright` + a browser | the editor is driven as a person drives it |
| a serial port | a real part is flashed and interrogated (`--port`) |
| `kubectl` + a cluster | the mesh policy is applied and probed |

Nothing here fails when a dependency is absent, and nothing passes quietly
either: `mbsys equivalence` reports `NOT COMPARED` rather than success when
fewer than two realisations answered.

That first half is a claim the suite has to keep earning. Three tests read
`service.py`'s source and imported it un-guarded, so on a bare interpreter they
raised `ModuleNotFoundError` and the run ended `FAILED (errors=3, skipped=145)`
— an absent optional dependency reported as a broken test, in the one command
this file offers somebody who has installed nothing. They now skip with a
reason, like the other 145.

## Layout

`DESIGN.md` holds the decisions that constrain future work — the invariants
that must not be traded away (chiefly: the model carries no coordinates), what
was taken from Node-RED and what was deliberately refused, and the shape a
subflow would have to have. Read it before changing the editor.

| module | what it holds |
|---|---|
| `expr.py` | the equation language: the C `math.h` / Python `math` intersection |
| `render.py` | one AST, rendered as Rust, C and Python |
| `equations.py` | named equations, and what makes one wrong |
| `channels.py` | pubsub channels, and transports as declared capabilities |
| `statemachine.py` | event-triggered, table-based machines |
| `project.py` | one document, one `no_std` cargo crate |
| `checks.py` | what the model must do, judged over scenarios that run |
| `differential.py` | the generated Rust, driven by your scenarios, compared bit-for-bit |
| `editor.html` | the browser editor the service serves at `/editor` |
| `device.py` | binding the model to a wire, and interpreting it as an oracle |
| `codegen_app.py` | the application layer: framing, the loop, the host simulator. Names no chip |
| `codegen_wasm.py` | the same crate as a bare WebAssembly module, for the browser |
| `firmware.py` | which family's generator writes the crate; no default |
| `esp32.py` | the ESP firmware crate: manifest, chip binary, README |
| `stm32.py` | the same for an STM32, plus the attestation it cannot make |
| `esp_image.py` | ELF to a flashable ESP-IDF image |
| `esp_rom.py` | the ROM serial loader protocol, and a device that speaks it |
| `verify.py` | the chain of evidence, from document to telemetry |
| `k8s.py` | the topology as Kubernetes objects and Istio policy |
| `equivalence.py` | one document, every realisation, one table |
| `system_cli.py` | the `mbsys` command |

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

`jq` is a fourth prerequisite here, and only for reading the answer: the first
`jq` pretty-prints, the second pulls two fields out of a reply whose
`src/lib.rs` is a whole Rust file with the newlines still escaped. Drop both
pipes if you do not have it.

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

That cost used to be real: a block body was a Rust string Python could not
type-check, so nothing could say in advance what a graph would compute. A
block now states its arithmetic as an **expression in the model's own
language**, and the same expression is rendered into Rust and evaluated by the
interpreter — checked bit-for-bit on `f32` patterns across a graph with an
integrator, saturation and two divided rates. (A graph with feedback is
compiled and run, but the bit-pattern comparison is over the acyclic one.) Raw Rust bodies
remain as an escape hatch, and a graph that uses one refuses to be evaluated
rather than guessing.

It also means a block can be contributed by somebody who does not write Rust,
which for a catalogue meant to be extended by control engineers is the
difference between "a project adds a row" and "a project adds a row of Rust".

#### A document defines its own block kinds

The stock catalogue is nine linear blocks. It is not a component library and
was never meant to be one — but a real signal chain starts with something none
of the nine can say, and "our library is bigger" is the first objection anyone
arriving from Simulink raises. So a document carries its own kinds, in
`blockKinds`:

```json
{ "name": "Steinhart", "doc": "NTC thermistor resistance to degrees C",
  "inputs": ["r"], "outputs": ["c"], "params": ["a", "b"],
  "step": "1.0 / (a + b * log(r)) - 273.15" }
```

That is a whole block. It appears in the palette, schedules like a builtin,
runs in the interpreter, and generates `no_std` Rust through the same code
path — `libm::logf`, and the crate picks up the `libm` dependency because a
block needs it, which is a question nothing had to ask while every stock kind
was arithmetic. A stateful kind names what it `output`s and what it `updates`,
so it carries no ordering constraint and can close a loop; a parameter named
`initial` seeds its state:

```json
{ "name": "RateLimit", "inputs": ["u"], "outputs": ["y"],
  "params": ["rate", "initial"], "output": "prev",
  "updates": [{"field": "prev",
               "expr": "u > prev + rate ? prev + rate : (u < prev - rate ? prev - rate : u)"}] }
```

The document form deliberately cannot carry raw Rust. The escape hatch exists
for the stock catalogue, which is reviewed as source; a kind that arrives in a
document is arithmetic somebody typed, and if it could only be *rendered* then
the plot would be a guess about the board rather than a prediction of it. Two
properties are tested rather than asserted: the document form can express
every one of the nine stock kinds — so it is an extension point and not a
crippled subset — and a document defining a deadband, a thermistor curve and a
rate limiter is run for forty steps by the interpreter *and* by the compiled
crate, and the two are compared step for step.

A kind that redefines a stock one is an error rather than a silent override: a
diagram that looks like every other diagram and computes something else is the
worst thing this feature could do quietly. A kind that does not parse is a
finding and is kept verbatim, because the editor saves what somebody is in the
middle of typing.

The escape hatch is still backed by the compile oracle — a malformed body fails with a genuine rustc
diagnostic attached to the model that caused it, which is verified by a test
that feeds in a deliberately broken block and asserts `E0425`.

If blocks ever need to be *Rust crates* contributed by third parties, that is
the point where `inventory` earns its keep — and the recommendation would flip.

#### A subgraph used as a block

A block graph was **flat**, and `examples/attitude.json` is what that costs: 71
blocks expressing about twenty distinct ones, because the three axes are three
hand-written copies of one PID and the four motors are four copies of one
mixing chain. Every real Simulink model has subsystems in it, so a tool without
them turns somebody's three-hundred-block model into three hundred blocks
rather than into sixty.

A `composites` entry is a named subgraph — inputs, outputs, parameters, blocks,
connections — instantiated by naming it as a block's `kind`:

```json
{ "id": "roll", "kind": "RateAxis",
  "params": { "kp": 0.14, "ki": 0.09, "kd": 0.004, "dt": 0.002,
              "band": 0.02, "iclamp": 0.3 } }
```

**A composite is expanded before anything runs.** The scheduler, the generator,
the interpreter and the verifier never see one: `roll` becomes `roll_db`,
`roll_filt`, `roll_err` and so on, and the Kahn ordering, the
direct-feedthrough rule and the generated `step` are exactly what they were.
The alternative — carrying a per-port feedthrough summary for a composite
through the scheduler — means re-deriving the one rule the whole schedule rests
on, for a second kind of node.

`examples/attitude-composed.json` is the same controller written as **8
instances of 2 composites**, and a test asserts the two documents generate
**byte-identical Rust**. That equality is the point: a composite is a way of
writing the model, not a second model, and nobody has to know which one their
board is running.

An inner parameter may be an **expression over the composite's own**:

```json
{ "id": "d", "kind": "Gain", "params": { "k": "-kd / dt" } }
```

evaluated once at expansion, in the same language as everything else. Without
it two instances could only differ by numbers somebody worked out by hand,
which is most of the reason to write the chain out three times in the first
place.

The editor edits a composite with the *same cards* as the model, because a
composite has the same shape. Stepping into one is a switch at the top of the
Blocks pane, not a second editor — the diagram draws its interior with its
ports as the boundary, and the parameter cells become text because a parameter
in there is an expression.

A composite that contains itself is refused rather than unrolled; there is no
finite expansion, and picking a depth would generate a model nobody wrote. An
expansion that fails is one finding, and the block-graph checks are skipped
rather than reporting the composite as an unknown kind twenty times.

### At the size a real model is

Every worked model here was six blocks or fewer, and a tool that becomes
unusable at real size is a demo — the way that failure hides is that every
test on the small models passes. `examples/attitude.json` is a three-axis rate
controller with mixing: **71 blocks, 102 connections**, two block kinds it
defines itself, four filter loops, five requirements and eight checks over
three scenarios.

Writing it found three bugs in an afternoon, none of which is visible at six
blocks:

- A one-pole filter is `y += a * (u - y)`, and the validation added with
  document-defined kinds rejected it. A body is an expression over inputs,
  parameters and state; an output *port* never enters that namespace, so
  counting output names as a collision refused the first filter anybody
  writes.
- `mbsys check` — the CI gate — resolved the graph against the stock nine
  whatever the document defined. Every scenario came back "unknown kind", so
  a document that validated and generated could not be verified.
- `mbsys review` printed 63 lines of downstream propagation for a one-line
  change.

What held up: it validates, verifies 20/20 across three scenarios, generates
321 lines of Rust and compiles in under a second, and the editor draws it in
0.4 s with the schedule order as the columns. What did not: the Blocks pane
was **14.2 screens**, four thousand pixels of which was the connection table.
The lists that grow without bound now fold — saying how much is inside them,
which is the one thing a fold may not hide — and the diagram, the trace and
the verdicts do not, because somebody who has just opened a real model is
trying to understand it rather than edit it. 14.2 screens to 4.5.

### Wiring from the picture, without putting the picture in the model

A connection was a table row with four dropdowns: source block, source port,
target block, target port. I built `examples/attitude.json` — 102 of them —
with a Python script rather than type them, which is a fair prediction of what
somebody evaluating this does instead of using the editor.

Every port is now a handle on the diagram. Click one end, click the other, and
the wire is drawn; landing on an input that already has a source **replaces**
it, because the graph refuses an input driven twice and that is what dropping
a wire on an input means everywhere else. Escape or a click on the background
puts a half-drawn wire down.

What has deliberately **not** changed is that positions are not in the model.
Node-RED and every other flow editor stores `x`/`y` per node, and pays for it
with diffs full of coordinates. Here a block's column is how far down the chain
it sits, computed from the schedule — which is why the diagram doubles as a
picture of execution order, and why a model diff shows what changed rather than
what moved. So you can draw a wire; you cannot drag a block, because where it
sits is a fact about the model rather than a preference about the picture.
`DESIGN.md` records that as an invariant, along with the rest of what
Node-RED is worth taking and what it is worth refusing.

Two bugs came out of making it clickable, both invisible while it was a
picture:

- `/system/validate` returned **500** for any graph with an algebraic loop —
  which is what a model looks like for the second between unplugging one wire
  and plugging in the next. A function-level `from model_based.graph import
  GraphError` made the name local to `validate_document`, so the `except
  (BlockError, GraphError)` forty lines above raised `UnboundLocalError`
  instead of catching. The panel that exists to report loops died on them.
- `svg()` set every prop with `setAttribute`, so `onclick: fn` became a
  stringified attribute — an inline handler that builds a function and throws
  it away. The handles were drawn, hit-testable and completely inert. It was
  nearly missed because the first check called the handler through
  `page.evaluate` rather than clicking: calling the function is not testing
  the path.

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

## The editor: channels, state machines, blocks, equations

A third half, and the one with a user interface. `mbsys serve` puts a browser
editor at `/editor` over three things that show up together in every embedded
system and are usually written down in three unrelated places:

```sh
uv pip install fastapi uvicorn        # or: pip install -e '.[service]'
PYTHONPATH=src python3 -m model_based.system_cli serve
```

| pane | what it edits |
|---|---|
| Equations | named arithmetic, rendered live in Rust, C and Python |
| State machines | a dense (state × event) transition table |
| Blocks | the block diagram, its schedule, a scope, and the requirements it must meet — **where a first visit lands** |
| Channels | message types, pubsub topics, and the transports under them |
| Device | the model on a part: what runs the graph, what time raises, and build, flash and verify |
| Rust | the generated crate, and `cargo build` over it |

Everything the editor does, `mbsys` also does, over the same file:

### A report you finish reading

Every validator reports one finding per subject, which is right: you need to
know *which* cells drop an event. But a twenty-state supervisor emits
thirty-three copies of the same advice about guarded rows, and printed flat
they bury the nine unreachable states underneath -- which are the actual bugs
and the reason to look.

So findings are grouped by code for reading, in the editor and on the command
line alike, from the same `group_findings` call:

```
WARNING: no-default-row (33)
    every row is guarded, so the event is silently dropped when no guard holds
    machine/big:s0/e3, machine/big:s0/e9, ..., and 27 more
WARNING: unreachable-state (9)
    no sequence of transitions reaches it from 's0'
    machine/big:s11, machine/big:s12, ..., and 3 more
```

Fifty-two findings, nineteen lines, and the nine that matter are visible. A
code whose message differs per subject is not collapsed, because which event
is ignored where is the part worth reading. Grouping is presentation only: the
findings list and the exit code are unchanged.

#### Grouping is not the same as being right

Grouping made fifty-two findings readable. It did not make them *true*. The
worked example — the first screen a first-time reader sees — carried **five
warnings**, and every one of them was on a decision the example got right:

- Four said an event was `ignored in fault, open, opening`. You do not reopen a
  hatch that is already open. An event handled in some states and not others is
  not a defect; it is what a state machine *is*, and warning about it fires on
  every real machine ever written.
- One said `opening/tick` has no default row. Its guards are `pos < 1` and
  `pos >= 1`. Nothing is missing.

`findings.py` already states the contract — ERROR means a claim in the model is
false, WARNING means the model is coherent but **incomplete** — and neither of
these was incomplete. A panel whose advice is wrong five times out of five is a
panel nobody reads, and what that costs is not the noise: it is the errors
skipped along with it.

So `no-default-row` now proves the question is worth asking. If two guards on a
cell are complements — `x < k` beside `x >= k`, `e` beside `!e` — the set is
total and there is nothing to report. The proof is syntactic and one-sided on
purpose: it may fail to notice an exhaustive set, and it may never claim one
that is not.

And `partially-handled-event` is gone, because the editor already had a better
answer to it — the transition table, every state against every event, where
the silences are visible as silences instead of being called mistakes. It is
`coverage()` on the Python side, which is the same walk the runtime makes:
a state nested inside another **inherits** its rows, so those cells are handled
and the editor's matrix said they were empty. It now marks them `↳ from run`,
and offers `+ override` rather than `+ handle`, because a row added there
shadows one you could not previously see.

Every document this project ships now validates silently, and a test keeps it
that way. It is the cheapest way to hold the panel honest: the examples are the
only models the project can be held to.

```sh
mbsys validate src/model_based/example-system.json
mbsys expr 'hypot(dx, dy) < tol' -b dx=3 -b dy=4 -b tol=6
mbsys generate doc.json -o ./crate
mbsys build doc.json                  # generate, then hand it to rustc
```

An editor that is the only way to check a model cannot run in CI, and a CI
check that reads a different format from the editor is one people learn to
distrust. So there is one document format and two front ends over it.

### Opening a model and saving it changes nothing

The pitch for a git-native tool is that the model is text you review in a
diff. That claim fails quietly, because nothing about a noisy diff turns a
test red.

A browser has one number type. A model that left Python holding 0.0 came back
holding 0, so saving a document nobody had edited rewrote eight lines of it --
and a team alternating between the editor and `mbsys` got that churn on every
switch. The editor therefore does not serialise: **Save asks the server for
the bytes `mbsys` would write**. One implementation, nothing to drift, and a
model too broken to parse still saves as the browser's own JSON rather than
not at all.

The shipped documents are already in that form, so no tool rewrites a file it
was only asked to read. Two tests hold the line: every example is a fixed
point of read-then-write, and changing one gain is a two-line diff.

A field at its default is left out rather than written as `null`, because
`"guard": null` is a line of review for four characters of nothing -- and
leaving it out is not lossy, since reading supplies the same default.

### Equations: the intersection IS the language

`+ - * /`, comparison, `&&`/`||`/`!`, `?:`, and every function that exists in
**both** C99 `math.h` and Python's `math` with the same argument order and the
same meaning — 39 of them. Where the two spell it differently (`tgamma` /
`math.gamma`) the C name is canonical, because C is the more constrained.

The boundary is the interesting part, so it is written down rather than
discovered:

- **Two operators are refused outright.** `^` is xor in C and in Python and
  exponentiation in neither; `%` is integer-only in C, and takes the sign of
  the *divisor* in Python where C's `fmod` takes the sign of the *dividend*.
  Both parse in both languages and mean different things, so accepting them
  would mean silently picking a side. The parser names the portable spelling
  instead — `pow(x, y)`, `fmod(x, y)`.
- **`fmin`/`fmax`, `frexp`/`modf`, `degrees`/`radians` and the integer
  functions are absent**, each for a stated reason, served to the editor
  alongside the palette. "Why can I not write `x % 3`" is the question a
  palette has to answer.
- **There is one numeric type.** That is what makes `/` portable at all: the
  C/Python division difference is entirely about integers, which the language
  does not have.

Rust is what gets generated; C and Python are rendered into the doc comment
above each generated function, so the person who wrote the equation can read
it without reading Rust. That is only worth doing if the three cannot drift,
which is what two tests are for: the Python rendering is `eval`'d and compared
against this package's own interpreter, and the compiled Rust is *run* and
compared against the same interpreter.

```
$ mbsys expr 'x < 0 ? -sqrt(-x) : sqrt(x)'
type       float
variables  x
rust       if x < 0.0 { -libm::sqrtf(-x) } else { libm::sqrtf(x) }
c          x < 0.0 ? -sqrt(-x) : sqrt(x)
python     -math.sqrt(-x) if x < 0.0 else math.sqrt(x)
```

The conditional is the clearest case for holding an AST rather than a string:
the three spellings share no syntax at all.

### What a first visit sees

The editor opened on Equations for twenty iterations: an expression editor
with a function palette and a parse tree. That is the least differentiating
thing here -- every calculator has expressions -- and everything worth
switching for was one click away and invisible until you knew to look.

It opens on Blocks: the diagram, then the trace, then what the model must do
and whether it did, then the tables it is built from. What the model *does* before what it is *made of*, at both levels.
Somebody coming back resumes wherever they were, because only a first visit
needs steering and having no remembered tab is exactly what a first visit
looks like.

### Blocks: the picture is the schedule

A block diagram is the one artifact a controls engineer will not give up, and
for a long time this tool could compile one but not show it. The pane draws it
— and draws it out of the answer `/schedule` gives, which comes from the same
`schedule` and `decimation` calls the generator makes. A diagram produced by a
second implementation of scheduling is a picture of that second
implementation.

Two things are on it that a hand-drawn block diagram cannot carry:

**The ordinal in each block is the line it occupies in the generated `step`.**
A block that holds state carries two — `1·7` on the example's integrator —
because it occupies two lines: its `output()` is read before anything else
runs, and its `update()` is written after every signal it consumes exists.

**Column is how far down the chain a block sits.** Not where it runs: those
differ precisely at a block that holds state, whose output is last tick's
value and so depends on nothing. Position follows the model, and the ordinals
and the dashed wires carry the timing. Pinning stateful blocks to column 0
instead — true, and what this did at first — was fine on an eight-block
example and unusable on a real one: a model with a dozen integrators half way
down a dozen chains dragged all twelve against the left edge and routed every
one of their feeds backwards across the whole diagram. A wire that runs
backwards now means what it should: a loop closing.

**A wire that touches a block holding state is dashed**, and says which
direction it crosses in: `integ.y → ki.u` carries *last tick's value*, while
`err.y → integ.u` is *stored now, visible next tick*. Drawn like every other
wire — which is what a whiteboard does — that distinction is invisible, and it
is where integrator bugs come from.

`/schedule` answers with the line-by-line `emitted` order as well as the
topological one, so the same listing is available without a browser:

```sh
curl -s localhost:8000/schedule -H 'content-type: application/json' \
  -d @graph.json | python3 -m json.tool
```

A seventy-block model is part of the test suite for this reason — twelve
parallel chains into a mixer, checked for the same properties as the small
one. Every model in this project is otherwise eight blocks or fewer, and a
tool that becomes unusable at real size fails in a way where all the small
tests still pass. The diagram is height-capped and scrolls: it is a view of
the model, not the whole pane.

Wires that would run through a block they do not touch are routed under the
diagram instead. A line entering one side of a box and leaving the other reads
as a connection, and on a control diagram a connection that is not there is
the most expensive kind of wrong — so a browser test walks every path and
fails if one passes through a block that is not one of its endpoints.

### The scope: the arithmetic the part will run

Edit, run, look, tune is the loop a controls engineer actually works in, and
until there was a scope the only way to find out whether a control law did
anything sensible was to flash a board — a long way round for "is the sign
right".

What makes this one worth believing is which interpreter draws it. The trace
comes from `BlockRun`, the same code already used as the oracle that hardware
output is checked against frame by frame: `f32`, in the generated schedule's
order. So the line on the plot is not an approximation of what the part will
compute, it *is* what the part will compute — and a test compiles the crate
and compares `f32` bit patterns over 300 steps to keep that sentence true.

That is the whole claim. "The model and the generated code disagree" is a
sentence embedded engineers say about the tools they already have, and it is
why a simulation becomes something you stop trusting exactly when it starts to
matter.

A stimulus is an expression in the same language as the equations, with `t` in
seconds:

```json
"stimulus": { "setpoint": "t < 0.05 ? 0.0 : 0.02", "measured": "0.0" }
```

It lives in the document rather than in whoever ran it, so a trace is
reproducible instead of something somebody saw once:

```sh
mbsys simulate doc.json --signal sat --signal integ      # CSV, full precision
mbsys simulate doc.json --stimulus 'sp=sin(6.28318 * t)' --steps 500
```

Full precision on purpose: a rounded column would hide a bit-level regression
in exactly the diff meant to catch it. Every internal signal is returned, not
only the declared outputs — the outputs rarely say *why* a control law is
doing what it is doing.

One thing the plot deliberately does not do is rescale silently. On a linear
model an amplitude change moves the axis labels and leaves the curve pixel for
pixel identical, which a test in `test_e2e_browser.py` pins so nobody later
"fixes" the axis into hiding it.

### The machine reads the graph

The two halves of a model run on the same part and, until this, were blind to
one another. A control law computed a number; the supervisor deciding what
mode the system is in could not react to it. "If the commanded current stays
against its limit, that is a jam" was not something the model could say — the
device had to be **told** it was in trouble, by a message from somewhere else.

A machine declares what it reads:

```json
"inputs": ["command"],
"transitions": [
  { "state": "opening", "event": "tick", "target": "fault",
    "guard": "hard >= 3" },
  { "state": "opening", "event": "tick", "target": "opening",
    "guard": "pos < 1",
    "actions": ["pos = pos + step",
                "hard = fabs(command) >= 1.0 ? hard + 1.0 : 0.0"] }
]
```

The hatch now detects a jam from the control law's own output, over three
ticks, instead of waiting to be sent an `overcurrent` event.

**The hand-over is one direction and one tick.** The graph runs, its outputs
are copied into the machine, the machine reacts — the order fixed when a graph
first ran on a part, so nothing new is decided here; only that the machine may
look. The generated `dispatch` and the Python oracle make the same copy at the
same point, and a test asserts the copy precedes the dispatch, because reacting
to last tick's value would be wrong in a way nothing else would catch.

**An input is read, never written.** An action assigning to one is refused:

```
ERROR assigns-to-an-input  action 'command = 0.0' assigns to 'command', which
      is an input: a value the graph computed this tick. Writing it would make
      every later read the machine's own number instead of the model's, with
      nothing to notice the difference.
```

A name that is both an input and a variable is refused too — a guard
mentioning it could mean either. And an input no graph produces is an error
rather than a default: it would compile, read zero forever, and take whichever
branch zero happens to select.

### Requirements: the only part that asks whether the model is right

Everything else in this project answers *does the code match the model*. The
generated Rust matches, the image on the part matches, the frames coming back
match. None of that answers *is the model right*, and the two are different
questions: a control law can be generated faithfully, flashed bit-exactly and
confirmed frame-by-frame against a device, and still overshoot by forty
percent.

A requirement says what the system must do. A scenario is a set of conditions
to run under. A check verifies a requirement, under every scenario, unless it
names some:

```json
"requirements": [
  { "id": "REQ-COMMAND-LIMIT",
    "text": "The commanded value never leaves the actuator's range of ±1." }
],
"scenarios": [
  { "id": "step-up",   "stimulus": { "setpoint": "t < 0.05 ? 0.0 : 0.35" } },
  { "id": "step-down", "stimulus": { "setpoint": "t < 0.05 ? 0.0 : -0.35" } },
  { "id": "hard-over", "stimulus": { "setpoint": "t < 0.05 ? 0.0 : 5.0" } }
],
"checks": [
  { "id": "within-actuator-range", "verifies": "REQ-COMMAND-LIMIT",
    "signal": "sat", "expect": "fabs(x) <= 1.0" },
  { "id": "responds-to-a-step", "verifies": "REQ-STEP-RESPONSE",
    "signal": "sat", "start": 0.07, "expect": "x > 0.0",
    "scenarios": ["step-up", "hard-over"] }
]
```

A stimulus lives in a scenario and nowhere else, on purpose: a scope playing
with one signal while the checks run against another is how a plot and a
verdict come to disagree, and the disagreement is invisible from either side.
`x > 0` is a true requirement of a positive step and a false one of a negative
step, which is what the per-check `scenarios` list is for.

A condition is an expression in the model's own language, with `x` for the
sample of the signal it watches and `t` for that sample's time, and it must
hold at **every** sample in its window.

It may also name any **other** signal of the model, which is what makes a
relation between two of them sayable — and most real requirements are
relations. A model input `setpoint` is `in_setpoint` and a machine state
`heating` is `state_heating`; a block or a model output is its own name. Those
are not new spellings: `codegen` already emits `in_setpoint: f32` as the
generated `step`'s parameter, so a check and the firmware use one word for one
thing.

```json
{ "id": "never-opposes-the-error", "verifies": "REQ-DRIVES-TOWARD",
  "signal": "command", "expect": "x * (in_setpoint - in_measured) >= 0.0" }
```

The verdict then reports the range of **every** signal the condition read:

```
holds at all 200 samples from 0 s, over which command ranged [0, 1],
in_measured ranged [0, 0] and in_setpoint ranged [0, 0.35]
```

`in_measured ranged [0, 0]` is the point. One signal's range is not evidence
for a condition about two, and a tracking check that held over a run where the
setpoint never moved is the same theatre as a limit of one verified by a run
that never went past a tenth of it. Reporting only the watched signal would
hide it exactly as well.

Widening the namespace makes two latent ambiguities real, so both are now
errors. A signal named `e` would silently mean 2.718 in every condition —
`atom` resolves a constant before a variable, so there would be no diagnostic
at all — and a block named `in_setpoint` collides with the alias for an input
called `setpoint`. That second one is detected by counting keys per alias
rather than by reading the alias map, because the map is a dict and the two
collapse into one entry before anything can see them. `mbsys check` runs them and exits non-zero, which is the whole
of what a pipeline needs:

```sh
mbsys check doc.json                     # 0 if every requirement is met
mbsys check doc.json --scenario step-up  # just one of them
```

#### `--against-generated`: the same scenarios, through the compiled crate

Everything above judges the MODEL. `--against-generated` adds the other
question, over the same runs: does the generated Rust compute what the model
says it does?

```sh
mbsys check examples/attitude.json --against-generated
```

```
13/13 scenario(s) match the compiled crate bit-for-bit, over 6600 step(s)
```

It writes the crate, compiles it, feeds each scenario's stimulus into
`Model::step` as the exact `f32` bit patterns the interpreter used, and
compares every declared output bit for bit. A divergence names where it
started, and exits non-zero:

```
roll-step step 25: roll_demand expected 3d8f5c29, got 3f800000
```

This exists because the claim at the top of this file was false for the block
diagram, and looked true. `mbsys verify` compared firmware telemetry against
the interpreter, but drove it with a stimulus it synthesised itself, and for
the worked example that stimulus left the graph's output telemetry field at
zero in all ten compared frames. Setting every `Gain::new` in the generated
`blocks.rs` to `999.0` and reversing a subtraction still gave 10/10 frames
matching, PASS. The document's own scenarios — the ones the requirements are
judged over, written by somebody who wanted the control law to *do* something
— were never fed to the generated code at all.

So the report also names the outputs that never moved in a scenario, because
agreement over a flat line is exactly what the old check was, and a run where
nothing moved anywhere fails rather than passes.
`tests/test_differential.py` is the evidence that the gate can close: it
rewrites a gain constant and a subtraction in the generated Rust and requires
the comparison to name the diverging signal and the step.

It needs cargo, so it is a flag rather than the default: `check` is the
model's gate and should not start needing a toolchain. It needs no `device`
binding — `attitude.json` has none, and it is the flagship control example.

#### Starting your own

`mbsys example` prints a finished system — equations, a state machine,
channels, a device binding. That is what somebody is working *toward*, and as
the only starting point it read as a list of things you must have. An outside
evaluator with thirty minutes got the worked example running in seconds and
then spent seven attempts building a three-block model of their own, getting
there only by mining `mbsys example` for the shape of a connection.

`mbsys new` is the other end of that road: the smallest document that is a
whole model — a one-pole filter, a requirement about what it must do, a run to
judge it under, and a check that does the judging. It validates clean and
passes its own `check`, because a starter its own gate rejects would be worse
than none.

It prints to stdout like every sibling command, with the explanation on
stderr, so `mbsys new > model.json` gives clean JSON and `mbsys new` alone
still reads as an introduction. The stderr half carries the things a document
cannot say: that `"block": null` means the port is the model's own rather than
a block's, which of the nine stock kinds take `a`/`b` and which take `u`, and
what to run next.

The filter is built from stock blocks rather than a kind the document defines.
That puts seven connections in front of the reader — the shape of a connection
being the one thing that actually stops people — and the `UnitDelay` closing
the loop is direct feedthrough, this project's signature idea, which cannot be
shown in a straight line.

Then the tour asks you to change the gain from `0.2` to `0.01`, which is the
whole pitch in ten seconds: `check` fails naming the requirement and the range
it reached, and `review` says which requirement regressed and which parameter
did it.

#### What mutation testing did to the flagship example

`examples/attitude.json` — 71 blocks, a three-axis rate controller into a
four-motor mixer — scored **16%**. A control engineer reviewing it against
that report added 17 requirements, 10 scenarios and 69 checks, and it now
scores **100%** with 293 judgements across 13 scenarios.

More usefully, writing those requirements found things wrong with the *model*
that no amount of checking the existing ones could have:

- **The anti-windup is not anti-windup.** The `Saturate` sits *downstream* of
  the `Integrator`, so the accumulator state is unbounded — measured at 8.0
  against a clamp of 0.3, growing without limit with hold time. It leaves a
  permanent +0.027 motor bias after the stick is centred, because at zero
  error there is no mechanism to unwind, and 0.712 s of stuck integral after
  a full command reversal. The old `REQ-NO-WINDUP` could not see any of it:
  its only check was `fabs(roll_iclamp) <= 0.3` on a block that *is* a
  `Saturate(-0.3, 0.3)` — the check restated the block's own parameter, so it
  was structurally incapable of failing.
- **The mixer has no desaturation.** Each motor is clipped independently, so
  at the rail the achieved moments are not the commanded ones. With throttle
  1.0, roll and yaw commanded hard over and **pitch commanded exactly zero**,
  a full-scale pitch differential appears.
- **`yaw_d.k` is `-0.0`** — the whole yaw derivative path is dead code, and
  it is the root cause of every one of the six mutants still not killed.
- **There is no plant.** `roll_gyro` is an exogenous input, so the loop is
  open and every "the controller responds correctly" claim is a claim about
  arithmetic. A 100% mutation score on an open-loop model is not
  airworthiness evidence, and the document now says so.

Being straight about the numbers: several thresholds are fitted to the
model's current behaviour rather than derived from a handling-qualities spec.
They are excellent mutation detectors and mediocre requirements, and each one
says so in its text.

#### A scenario can drive a supervisor

`event` on a scenario is the clock — what is raised every period. `raises` is
the operator pressing a button:

```json
{ "id": "open-the-hatch", "event": "tick",
  "raises": [{ "at": 0.05, "event": "cmd_open" }] }
```

Until now a scenario could name exactly **one** event, raised every step. The
worked example's supervisor starts `closed`, needs `cmd_open` to reach
`opening`, and then needs tick after tick to travel — so there was no way to
write a scenario that exercised it, and the half of this tool that competes
with Stateflow could not be reached from `check` at all.

Nobody had noticed. `mbsys mutate` noticed immediately: every mutation of the
machine — all four guards forced true, forced false, negated, relaxed — came
back as *not exercised*, meaning no run distinguished the mutant from the
model. The report's advice for that bucket is "add a scenario, not a check",
and it was right.

#### Which of your requirements are load-bearing

Every other gate here asks whether the model is right. `mbsys mutate` asks
whether the checks would notice if it were not — the question a team has once
they have decided to trust a green tick in their pipeline.

It changes the model deliberately, one small way at a time — a parameter
doubled, zeroed, set to one; a machine variable's initial value moved; a
transition guard forced true, forced false, negated, or relaxed from `>` to
`>=` — and re-runs every check.

```
$ mbsys mutate examples/sensor-node.json
19 mutants over sensor-node.json

  killed           12   a check noticed
  survived          4   the model behaves differently and every check stayed green
  not exercised     3   no scenario tells this mutant from the model

  75% of the 16 mutants that changed behaviour were caught
```

**The middle outcome is the reason this is worth doing here rather than
anywhere else.** In general software, mutants that change nothing observable
are undecidable and each is a human adjudication — the single reason mutation
testing rarely survives contact with a real project. A trace here is the
model's *complete* observable behaviour and the simulator is deterministic, so
the question is `==` on two dicts of floats. What sinks it elsewhere is free,
and it becomes a second finding rather than noise:

- **survived** — the model behaves differently and everything stayed green.
  The fix is a check.
- **not exercised** — the trace is byte-identical. No scenario tells the
  mutant from the model, so no check could have. The fix is a *scenario*.

**It found two real faults in the shipped example the first time it ran.**

The check named `smoothed`, verifying a requirement whose text was *"The
reported value is smoothed, not raw"*, was `x <= 40.0` on a signal that peaks
at 20 — a bound the **raw** signal also satisfies. Setting the filter
coefficient to 1.0, which is a pass-through, left it green. It is now a real
attenuation bound and a pass-through fails it.

Worse: negating the alarm's guard, so the alarm rises when the reading is
*below* the limit, left every check green. `REQ-ALARM` said when the alarm
must rise and never that it must stay down. That missing sentence is now
`REQ-QUIET`, and it exists because the tool said so.

The score went 50% → 62% → 75% across those two fixes. On the 71-block
`attitude.json` it is 16% over 250 mutants in 16 seconds with `--jobs 8`, and
80 of those mutants are unexercised — no scenario ever drives the deadbands or
reaches the integrator clamps, so `REQ-NO-WINDUP` is verified by runs that
never wind up.

`--fail-under PCT` is the CI knob; without it the command is advisory and
exits 0.

Three things had to be fixed before mutants could be run at all, and all three
were bugs in their own right. `single()` rounded to `f32` by packing, which
**raises** past the range, so a model that diverged produced an
`OverflowError` traceback — while Rust's `as f32` saturates to an infinity.
The oracle was not modelling `f32`, it was modelling `f32` plus an exception.
Then `x <= 40.0` is true of `-inf`, so a diverged run reported PASS with
`[-inf, 0]` beside it as its evidence; a window containing an infinity or a
NaN now fails. And a parameter written `true` became `1.0`, because
`float(True)` is — see below.

#### A source that names nothing

`device.compute.inputs` says which field each graph input reads. Misspell one
and, until now:

```
$ mbsys validate node.json
0 error(s), 0 warning(s)

$ mbsys check node.json
3/3 judgement(s) passed across 2 scenario(s)

$ mbsys verify node.json
FAIL generate   generator raised StopIteration
```

Three gates, and the only one that noticed said `StopIteration`.

The sources *were* checked — against the fields of the message that raises
the compute. When a **timer** raises it, which is what a sensor node does,
there is no such message, so the check was skipped entirely. At runtime the
device reads `retained.get(source, 0.0)`: the union of the fields of every
message it subscribes to, defaulting to zero. That namespace was known to the
code generator, which searched it and raised when it found nothing, and was
not known to the validator.

```
ERROR unknown-field [device:compute.raw]
  reads 'zzz', which no message this device subscribes to carries, so it
  would be read as zero on every tick -- a law computing from a number
  nobody wrote. The messages here carry raw
```

The reasoning was already in the file, one finding away, for a port with no
source at all: *a law with an unbound input computes from a zero nobody
wrote*. It was applied to missing ports and not to misspelled sources.

An adversarial sweep for the same shape then found a worse one. **`device.
tuning` was not validated at all.** Misspell the channel and the generated
device emits no handler; misspell a field and it matches nothing; write
`lp_a` instead of `lp.a` and `targets()` drops it. The part accepts the
channel, publishes it, documents it, and ignores every frame written to it —
so somebody turns a knob on a running fleet and nothing moves. And this one
was invisible even to `verify` **against real hardware**, because the oracle
uses the same channel guard, the same target parsing and the same silent
skip: both halves are wrong identically and the frames agree.

Three more of the same kind went with it. A `device.node` naming nothing
became ordinal 0 — the identity of whichever node is listed first, so a fleet
flashed from documents differing only in `node` would all claim to be the
same one, in the field that exists precisely so a reading can say where it
came from. Duplicate *requirement* ids were accepted, though duplicate check,
scenario, block, channel and machine ids were all refused. And `baud` and a
channel's `rate_hz` were unchecked while `timers[].hz <= 0` was refused — the
same rule, never applied to its siblings.

**Why the gates downstream could not have caught it.** A scenario drives the
block graph directly, so `check` never exercises the device binding — that is
correct, a scenario is about the model rather than the wiring, and it is
exactly why the binding needs a gate of its own. And the frame comparison
could not help either: the oracle and the generated firmware both read the
missing name as the same zero, so they agree, which is the shape
`clamped_in` already exists to catch. A fault where both halves are wrong
identically has to be found by inspection, never by comparison.

#### The generated crate is a handover

`mbsys firmware model.json -o fw/` writes a crate somebody else will build and
flash, so the test of it is not whether the code is good. It is whether a
person who has never seen this project can get it onto a part.

Given exactly that -- a directory of Rust, no tool, no repository, no
colleague to ask -- an evaluator found the crate answered every hard question
and none of the easy ones. Its concurrency, its numerics, its framing and its
failure modes were documented better than most hand-written firmware. Then:
plain `cargo build` failed with eight errors whose headline said a dependency
was missing, and whose suggested fix -- `cargo add esp_hal` -- would have
broken the target-gating the manifest exists to protect. There was no flashing
tool named, no offset, and no `runner` in `.cargo/config.toml`, so `cargo run`
tried to execute a RISC-V ELF on the laptop.

The crate now carries a `README.md`, and every line of it is something the
generator already knew and used to throw away:

- the target triple and `rustup target add` line, or `espup install` for the
  Xtensa part, from the chip table;
- that bare `cargo build` fails, why it is deliberate, and that cargo's own
  advice would corrupt the manifest;
- the flash offset **and** the fact that the linked ELF is not itself
  flashable until `espflash` gives it a header;
- which cable, chosen by the model's `interface`. On a USB-serial-JTAG build
  that is the two-socket trap, which fails in the worst way available: the
  wrong socket **flashes successfully**, so you believe you are fine, and the
  port is then silent forever;
- the wire layout with offsets **including the leading channel-index byte**,
  because getting that wrong is the likeliest mistake here and it yields a
  plausible answer. `state = 2` looks entirely reasonable — the machine has
  two states and `node` is 2 and sits one byte earlier — so the table says
  outright that there is no state 2 and that you are off by one;
- the machine's state *names*, not its indices;
- and what a healthy board says, three frames of it, produced by asking the
  same device oracle that `verify` compares the real part against. The
  README's expected output and the verification's expectation are one
  computation, so they cannot drift.

`.cargo/config.toml` gained the missing line, so the whole exercise is now
`cargo run --release --bin firmware --target <triple>`. And `src/blocks.rs`,
the one generated file that began at `pub struct Lowpass` with nothing saying
what it was, now says it is the block diagram and prints its schedule.

#### Watching a running part

```
$ mbsys watch examples/sensor-node.json --frames 4
# sensor_a  sensor.sample  virtual device
node=2  uptime_ms=50   filtered=0  readings=0  state=nominal  seq=0
node=2  uptime_ms=100  filtered=0  readings=0  state=nominal  seq=1
```

`--port /dev/ttyUSB0` listens to a board; without it this runs a host build
of the same firmware, so the command works, demos and tests with no hardware
at all. `--format csv` pipes somewhere, `--format json` is one object per
line, and the banner goes to stderr so stdout stays clean.

**`state=nominal`, not `state=1`.** A telemetry field carrying the runtime
variable `state` is an index, and an index on a screen is a number somebody
has to go and look up. The document knows it is called `nominal`. That is the
whole argument for watching a device *through its model* rather than through
`screen /dev/ttyUSB0` -- which in any case shows COBS-framed little-endian
binary, which is to say nothing.

This was the last mile and it was missing. The tool could flash a part, check
its digest and compare its behaviour, and then close the only handle on it and
exit -- leaving somebody with a node publishing at 20 Hz into nothing. The
decoder for exactly those frames existed, was tested, and was reachable only
over HTTP, from a route whose own docstring says it answers *"what is the part
doing, which is the question somebody watching a node actually has"*. The
command line never called it. The editor's **Watch it run** card had done this
for a while; nothing in the CLI, the quick start, or `mbsys firmware`'s output
had ever mentioned that it existed.

Both surfaces share one decoder now, and both name the states.

#### A run that compared nothing is not a pass

`mbsys verify` is the claim this project rests on: the generated firmware and
the model agree, frame for frame. It ran against one document in the test
suite, and `examples/sensor-node.json` -- the timer-driven sensor node, the
model that matches an actual devkit -- reported

```
FAIL behaviour  0.52s  Device agrees with the model
                       0/19 telemetry frames match the model
NOT VERIFIED (virtual device)
```

for as long as timers have existed. Two causes.

`DeviceRun.tick`, the oracle's model of a timer expiry, **had no caller in
the verification harness.** It was written when timers were, documented, and
covered by six tests -- and the script that drives a device delivered
messages and never advanced the clock, so every frame the timer produced was
one the model had not predicted.

And the host simulator fired its timers on `Instant::now()`, so how many
ticks landed between two arriving messages was a fact about how fast the
harness happened to run. That is not merely unpredicted, it is unpredictable,
and a comparison against it is not a test. So the simulator has two clocks. By default the wall
clock, because a node that reports without being asked is the entire point of
a timer and the live view in the browser needs one. With `--clock=stream`,
which is what `verify` runs, each timer fires once per frame delimiter -- and
a lone zero is an empty frame the decoder already ignores, so a clock pulse
costs nothing on the wire and needs no second protocol.

Every shipped document with a device binding is inside the gate now, and a
premise test fails if none of them declares a timer.

The trade is stated where it is made. The boot stage reads *"the timers fire
on the input stream, so their frames are exact and their PERIOD is not
tested"* -- and against a real board, where the part runs its own clock, the
frames it volunteers between the ones we asked for are not ours to predict,
so the comparison is refused rather than scored:

```
NOT COMPARED (real device)
```

which exits non-zero. A stage nobody could score is not a stage that passed;
that argument was settled on the model side by `checks.py`, where a check
nothing ran against fails, and it is the same claim one layer down.

#### The errors are the reference

There is no schema document, and that is on purpose. Put a key this document
does not have anywhere in a model and `validate` prints every key that
position accepts; name a signal wrong in a check and it prints every signal
the model has, the synthesised `state:` ones included. An evaluator who had
never seen the tool grew `mbsys new`'s output into a working two-state
supervisor in **146 seconds and fourteen commands**, without opening this
file, the examples, or the source -- by guessing and reading the complaint.

The tradeoff is real: somebody who wants to know what is *possible* before
writing anything still has nowhere to look. What they get instead is an
answer that cannot be out of date, arrives at the moment it is needed, and is
about their document rather than a general one.

`mbsys new` now says this out loud, because the property is worth nothing if
nobody knows to use it.

#### A model that will not run says so

A document can load cleanly, validate cleanly, and still not do the thing it
plainly describes. The case that mattered: a fully-formed two-state machine
that no scenario fires. It never steps, every `state:` signal stays at its
initial value, and the failure surfaces later at `check` as

```
no signal named 'state:alarm' in the trace; there is acc, err, filtered, ...
```

which reads like a typo in the check -- the one place the fault is not. The
evaluator above shipped exactly that model, believed a device timer drove it,
and found out only by ablating their own document. `validate` had said
nothing.

It says so now, naming the events the machine does handle, and the `check`
failure points at the cause rather than the spelling. Two findings, because
the two cases are not equally certain: `checked-machine-never-driven` when a
check watches one of its states, where the check simply cannot pass; and
`machine-never-driven` when *nothing* in the document fires it -- no scenario,
no device input, no timer.

The distinction matters, and the first draft of this rule got it wrong. The
worked example's machine is fired by arriving messages on a device input and
exercised by `verify` against the firmware, while its scenarios test only the
block graph. "No scenario fires it" is true of that document and is not a
defect in it -- warning there would have been the very mistake the paragraph
below is about.

Two adjacent repairs, both from watching the same session:

**A warning has to be true of the command you just ran.**
`inputs-never-handed-over` said graph outputs "stay at zero" for a machine
with no device binding. In the generated firmware, yes. In `check` they
demonstrably do not -- which is how a model with no device at all passes
checks about its own supervisor. Acting on it cost six commands writing
`device`, `compute`, `timers` and `channels`, none of which `check` reads. It
now fires only when a device exists, and says which half of the tool it is
about.

**A wrong type is diagnosed like a wrong key.** Wrong keys got a sentence
naming the right ones; wrong types got the loader's exception.
`"machines": "BOGUS"` produced `AttributeError: 'str' object has no attribute
'get'` -- a sentence about our code, and a misleading one, since `.get` reads
as "it wants a mapping" and the reader's next guess is `machines` keyed by
name. It now reads:

```
ERROR wrong-shape [machines]
  machines is a list and this document has a string there, so nothing can be
  built from it
```

with no second table to maintain: a path is a list exactly when the schema
vocabulary has an entry for its items. The register that keeps that
vocabulary honest keeps the shapes honest too.

#### A document that will not load says why

The loaders read required keys with `raw[...]`, so a document missing one
raised where it stood: `KeyError: 'id'`, no path, no line, nothing about what
was expected. And the raise happened *before* the key check ran — so a
document whose real problem was a misspelled key got diagnosed as a missing
one. Writing `from`/`to` for a transition produced `KeyError: 'state'` while
the diagnosis naming both wrong keys sat in `schema.py`, computed on the next
line, unreachable.

The keys are examined first now, and a document that cannot be built is still
returned — enough of one to carry the findings that say why:

```
ERROR: missing-key
    blocks.blocks[] needs 'id' and does not have one, so nothing can be built
    from it. blocks.blocks[] takes id, kind, params, rate_hz
```

The same document reports its misspellings too, so `from`/`to` now gets both
halves: `state` is needed, and `from` is not a key.

#### A key nothing reads is not silently dropped

Every loader here takes what it recognises and ignores the rest, which meant a
document with `connectons` where it meant `connections` loaded cleanly,
reported nothing, and had no signal chain. The only symptom was a finding
about an input that is not connected — pointing somewhere else entirely.

And the loss was written back. The editor's Save asks `/system/canonical` for
"the bytes `mbsys` would write", and those bytes are
`document_to_dict(document_from_dict(…))`. So opening a hand-edited file and
pressing Save deleted the key, and the deletion arrived in `git diff` as a
clean removal attributable to whoever saved — in a tool whose whole claim is
that the model is text your team reviews. A `.slx` at least does not pretend
you can hand-edit it.

`schema.py` writes the vocabulary down, and an unread key is an ERROR that
names what was expected:

```
ERROR: unknown-key
    nothing reads 'connectons' here, so it has no effect on the model and
    would be dropped by anything that rewrites the file. blocks takes
    blocks, connections, inputs, name, outputs, stimulus
    blocks:connectons
```

Naming the expected keys is deliberate: it is the only schema documentation
the system document has, and it arrives exactly when somebody needs it.

The other half stops the loss rather than reporting it. `/system/canonical`
now **refuses** a document with an unread key, and the editor's existing
fallback writes its own text — which still has the key in it. The failure path
was already the safe one; this puts the right documents on it.

What is *not* checked: several dicts have user-chosen keys — a block's
`params` are named by its kind, a `stimulus` by the model's inputs, a
telemetry `fields` by the message. Those are declared open, and a test lists
them, so adding a schema-shaped object and forgetting to declare it cannot
hide among them.

#### Reviewing a change, which is what a `.slx` cannot do at all

`check` answers "is this model right". A reviewer is asking something else:
"is this *change* right". That is the worst part of using Simulink in a team —
a `.slx` is a binary blob, so `git diff` prints *binary files differ* and the
model becomes the one artefact in the repository nobody reviews. Teams buy a
comparison tool for it, or they stop reviewing models.

Storing the model as JSON gets a legible diff, and a legible diff is still
only half an answer. This is the whole textual change that broke a safety
requirement:

```diff
-      "params": { "lo": -1.0, "hi": 1.0 }
+      "params": { "lo": -100.0, "hi": 100.0 }
```

Nothing in those two lines mentions an actuator. `mbsys review` runs both
versions and says what they did:

```
$ mbsys review before.json after.json
REGRESSIONS
  step-up/within-actuator-range: met -> NOT MET
      verifies REQ-COMMAND-LIMIT
      command = 1.001000165939331 at t=0.95, where `fabs(x) <= 1.0` is false
  ...
BEHAVIOUR THAT LEAVES THE MODEL
  hard-over/command: moved by up to 15.38
  and 5 internal signal(s) downstream of these
WHAT CHANGED
  ~ block diagram.blocks[sat].params.hi: 1 -> 100
```

It exits non-zero when a requirement is worse off than it was, so it belongs
in a pipeline beside the tests:

```yaml
- run: git show "$BASE_SHA:model.json" > /tmp/before.json
- run: mbsys review /tmp/before.json model.json
```

Three things it says that a text diff cannot:

- **Which requirement broke, where, and on which sample.** Running the model
  is the only way to know, and this tool already has the scenarios and the
  checks to run it against.
- **Coverage that was lost.** Deleting the check that verifies a requirement
  makes every remaining judgement pass — the build goes *greener* while the
  model becomes less verified. That is reported as a regression and fails the
  gate, because a green build cannot catch it.
- **Behaviour nothing was watching.** A signal that moved with no check on it
  is either a missing check or an unintended change, and it is exactly what
  a reviewer needs in order to make the judgement the exit code deliberately
  does not make for them. Retuning a gain passes, and still says what moved.

**What it names, and what it counts.** A change propagates: one gain in a
seventy-block model moves fifty signals, and listing them is a wall of text
saying "arithmetic works". A model's *outputs* are its contract with the rest
of the firmware and the only part that escapes, so those are named — with
whether a check applicable *to that scenario* watches them — and the rest is
a count. On `examples/attitude.json` that is the difference between 66 lines
and 14, and the 14 contain the one thing worth knowing: under `gust`, the roll
demand moved and nothing judged it.

Identity, not position: reordering the file is not a change, and renaming
something reads as a removal and an addition, because that is what it is to
everything downstream. The structural half walks the canonical document
generically, so a field added to the schema is reviewable the day it exists
rather than the day somebody remembers to teach the reviewer about it.

#### A window anchored to an event, not to the clock

`start: 0.85` was chosen because the thermostat switched at 0.80. Change the
stimulus and that number means nothing -- and it goes wrong quietly. Start the
room one degree warmer and the heater never turns on at all, while "from
0.85 s, not heating" stays green over a run where the thing the requirement is
about never happened.

So a window can start when something happens:

```json
{ "id": "settles-off-once-warm", "signal": "state:heating",
  "after": { "signal": "filtered", "holds": "x > 1.0" },
  "start": 0.05, "expect": "x == 0.0" }
```

`start` and `end` become offsets from the anchor. If the anchoring event never
happens the check **fails** -- a requirement about something that did not
occur is not a requirement that was met.

And `mode: "eventually"` is at least one sample rather than all of them, which
is what "reaches ready within 200 ms" means and a for-all check cannot say:

```json
{ "id": "heater-turns-on-when-cold", "signal": "state:heating",
  "mode": "eventually", "expect": "x == 1.0", "end": 0.1,
  "after": { "signal": "filtered", "holds": "x < -1.0" } }
```

That one is what actually catches the warmer room. Anchoring alone did not:
"after the error rises past the deadband the heater is off" is *true* on a run
where it never turned on. Saying the run must reach the situation at all is a
separate claim, and it needed a separate quantifier.

**An `eventually` check needs an `end`, and is warned about without one.**
This was the hole in the middle of the anti-vacuity discipline above. Without
a deadline the check passes if the condition ever holds before the run stops,
so it cannot fail for being *late* -- while the report prints the
requirement's own words next to the green verdict. Three of the examples
shipped here had it, including the attitude controller, whose requirement
says "a roll rate command is followed within 100 ms" and whose check bounded
nothing at all. That is the failure that discredits model-based engineering
inside a team: not a wrong answer, a green one that proved less than it
looked like it proved.

So the verdict for an `eventually` check leads with **when** it first held,
because that is the number the requirement's deadline is compared against:

```
PASS  settles-within-200ms
      verifies REQ-SETTLE: The filtered reading reaches 95% of a unit step within 0.2 s.
      first holds at t=0.18, and at 8 of 26 samples between 0 s and 0.25 s,
      over which filtered ranged [0, 0.990777]
```

A count cannot show promptness -- "holds at 37 of 100 samples" reads as
substantial evidence and is equally true of a model that held far too late.
And if the window has no end the verdict says so in the same breath as the
pass, the way `verify` and `equivalence` already report what they did not
establish.

`always` with no `end` is not warned about: it is the *stronger* reading,
holding for the whole rest of the run.

#### Writing one

Requirements and checks are edited in the Blocks pane, under the trace they
are judged against, and each row carries its own verdict. A requirement is an
id, a sentence, and what the run on screen says about it; a check names what
it verifies, which signal it watches, what must hold and how that came out,
with the window, `always`/`eventually` and the anchor on the row beneath. A
scenario's `Raises` field is what makes the supervisor run, and so what makes
a check about a state possible.

All of it was display-only for five iterations. The card showed verdicts and
offered no control at all, so the strongest thing this tool does could be
authored only by editing the document in another program. Then for two more
there were *three* cards -- verdicts, requirements, checks -- because the
editors were added beside the card that judged them rather than into it, and
two of the three had names meaning the same thing.

A verdict is always about the scenario on screen. A check can be scoped to
particular scenarios, so under the others the requirement it verifies is
neither met nor broken but **unasked**, and the row says `not asked in
step-down` rather than showing a stale green. A requirement that *no* check
verifies anywhere is a different thing -- a hole, not a scope -- and says
`no check asks` in amber. The heading counts only what was asked.

#### A requirement can be about a state

Name an `event` on a scenario and the supervisor runs alongside the graph —
graph, hand-over, dispatch, the order the firmware follows. The trace then
carries `state:<name>`, one per state, and the machine's variables:

```json
{ "id": "noisy", "event": "sample",
  "stimulus": { "reading": "20.0 + 0.5 * sin(50.0 * t)", "setpoint": "20.0" } }
```

```json
{ "id": "noise-never-switches-it", "verifies": "REQ-HYSTERESIS",
  "signal": "state:heating", "expect": "x == 0.0", "scenarios": ["noisy"] }
```

Set the thermostat's deadband to zero — the classic chattering bug, where the
guards meet at a point and noise smaller than anything flips the supervisor on
every sample — and `mbsys check` exits 1 naming the sample:

```
FAIL  noise-never-switches-it
      state:heating = 1.0 at t=0.1, where `x == 0.0` is false
```

A scenario with no `event` runs only the graph, exactly as before. A machine
variable sharing a name with a graph signal is refused, because a check naming
it could be about either.

#### A check watches the interface, not the wiring

`signal` names one of the model's **declared outputs** — or, if you want to
reach inside, a block id. The distinction matters more than it sounds:

```json
{ "signal": "command", "expect": "fabs(x) <= 1.0" }   // the model's output
{ "signal": "sat",     "expect": "fabs(x) <= 1.0" }   // the block feeding it
```

Today those are the same signal. Rewire `command` to come from the unsaturated
sum instead of the limiter — a plausible mistake, and exactly the one an
actuator-range requirement exists to catch — and the second check is still
watching the limiter, still passing, still reporting the requirement holds.

A block and a model output sharing a name is refused for the same reason: every
mention of it would be ambiguous, and they are only the same value until
somebody rewires the output.

#### Why one scenario is not verification

A requirement is almost never a claim about one run. "The commanded value
never leaves the actuator's range" is a claim about every input the thing will
ever see.

Raise **only** the lower saturation bound — `lo` from `-1` to `-100`, the sort
of asymmetric typo nobody notices — and against a single positive step every
check still passes. It is completely invisible. Against the three scenarios
above:

```
step-down
  FAIL  within-actuator-range
        sat = -1.001000165939331 at t=0.95, where `fabs(x) <= 1.0` is false
```

That is the difference between a demo of verification and verification, and it
is why the passing lines report the range they covered: `step-down` reaches
`[-1, 0]`, the half of a symmetric limit that a single positive step never
touches.

A check that names only scenarios the document does not have is an **error**,
not a skip — a check nothing runs looks exactly like a check that passed. A
scenario no check applies to is a warning for the same reason in reverse.

Raise the `Saturate` block's bound from 1 to 100 — an ordinary edit while
tuning — and the gate names the sample that broke it:

```
FAIL  within-actuator-range
      verifies REQ-COMMAND-LIMIT: The commanded value never leaves ...
      sat = 1.001000165939331 at t=0.95, where `fabs(x) <= 1.0` is false
```

The editor shows the same verdicts beside the trace and marks the failing
sample on the plot.

#### Three ways a verification tool lies, refused by construction

**A window with no samples fails.** "For every sample in an empty set" is
true, and in any summary that counts passes it is indistinguishable from a
requirement that was actually verified. A check whose window falls past the
end of the run reports that it verified nothing.

**A window boundary is a float.** Sample times come out of `index * dt`, so
the step a person calls `0.3` seconds is `0.30000000000000004`, and a naive
`t <= 0.3` silently drops it. Membership is decided with half a step of grace.

**A pass reports what the run exercised.** This one shipped here for about an
hour. The example's limit check passed on a run whose command never went past
`0.066` of a limit of `1` — nothing was wrong with the check, the *stimulus*
never exercised it, and no verdict can show that. So a passing check reports
the range its signal covered, and the worked example's stimulus was changed to
one that genuinely reaches the limit.

An unverified requirement is a warning, not an error — it is the normal state
of a system under design. But a document with no checks at all fails
`mbsys check`, because exit zero would mean "no requirements were broken",
which is true of a document with no requirements and is not what anyone reads
it as.

### A guard can name a condition

An equation is named arithmetic, generated into the crate as a plain function
for callers outside the model. Nothing *inside* the model could say it: a
guard had to restate the arithmetic, and then two places needed keeping in
step by hand. The worked example declares one called `slew_ok`, which is
plainly a guard condition and could not be used as one.

```json
"equations": [
  { "name": "at_limit", "expression": "fabs(x) >= 1.0", "inputs": ["x"] }
],
"transitions": [
  { "actions": ["hard = at_limit(command) ? hard + 1.0 : 0.0"] }
]
```

The call is substituted where the expression is read, so everything after it
sees the arithmetic written out -- the same type check, the same three
renderings, the same interpreter. Naming that condition in the worked example
produced a flashed image with the identical MD5, confirmed by the part's own
digest: the model reads better and the silicon runs the same bytes.

Arguments bind positionally, the wrong number is refused with the arity, and a
name no equation declares is still an unknown function.

### Channels: a transport is a set of capabilities, not a name

The ways a pubsub topology goes wrong are mostly not about the topology. A
24-byte message does not fit a classic CAN frame. A channel *declared*
reliable does not become reliable by riding UDP. Four channels at 1 kHz do not
fit a 500 kbit/s bus. None of that is visible in a diagram of boxes and
arrows, and all of it makes a finished-looking wiring diagram not work.

So a transport carries its ceiling, ordering, reliability, addressing and
per-frame overhead, and a channel carries what it **requires**. Validation is
the question of whether the second fits inside the first — a requirement the
carrier cannot meet is an error, not a silent downgrade. The bus load estimate
falls out of the same data, including the per-frame overhead that a naive
payload×rate calculation understates.

Messages are fixed-size, and that is a constraint rather than a simplification:
it is what lets the fit be checked at model time instead of at the first
oversized send, and what lets the generated buffer live on the stack. The wire
format is generated little-endian rather than taken from `repr(C)`, because
`repr(C)` guarantees *a* layout, not the *same* layout, and the two ends of a
channel are routinely not the same compiler.

The generated Rust is one `Transport` trait implemented once per project, with
every channel generic over it. Static dispatch, no allocation, no `dyn`, and
the topic string and CAN id are constants.

### State machines: table-based, and event-triggered

Both halves of that are commitments rather than style.

**Table-based** because a machine written as nested `if`s has a control flow
you can only learn by reading it. "Which states can never be entered?", "which
rows can never fire?", "which events does `armed` silently drop?" have no
answer short of reading every branch — and each of those is a check here,
answerable by inspection. The editor's matrix shows every (state, event) pair
*including the empty ones*, because a machine's ignored events are as much a
decision as its handled ones and are the half nobody writes down.

**Event-triggered** because nothing is evaluated between events: a machine at
rest costs nothing, and re-evaluating guards on a tick would turn every guard
into a polling loop and erase the difference between "became true" and "is
true".

Rows for one cell are tried in declaration order and the first whose guard
holds wins. So an unguarded row is a default, anything after it is dead code —
reported as an error — and a cell where *every* row is guarded can drop the
event, which is reported as a warning because it is sometimes what you meant.

The generated dispatch is a lookup, not a search: `INDEX[state][event]` gives
the offset and length of that cell's rows. Guards and actions cannot be table
data, so they are indexed into `match` arms; guard id 0 is the unguarded row
and compiles to `true`, which is why a default row costs nothing.

### One document, one crate

```json
{
  "name": "hatch",
  "equations": [{"name": "..", "expression": "..", "inputs": [], "unit": "?"}],
  "machines":  [{"name": "..", "initial": "..", "states": [], "events": [],
                 "variables": [], "transitions": [
                   {"state": "..", "event": "..", "guard": "?", "target": "..",
                    "actions": ["x = x + 1"], "internal": false}]}],
  "channels":  {"types":    [{"name": "..", "fields": [{"name": "..", "ty": "f32",
                                                        "count": 1}]}],
                "channels": [{"name": "..", "type": "..", "transport": "can",
                              "config": {}, "rate_hz": 100, "reliable": false}],
                "nodes":    [{"name": "..", "publishes": [], "subscribes": []}]},
  "blocks": { ... an optional block-diagram model ... }
}
```

Out comes `src/lib.rs` with `#![no_std]` and one `pub mod` per section,
`src/equations.rs`, `src/channels.rs`, one `src/<machine>.rs` each, and a
`Cargo.toml` that depends on `libm` **only when the model actually calls a
transcendental** — `core` has `abs` and the `is_nan` family but no `sqrt`, so
the dependency is a question rather than a constant.

Errors block generation; warnings do not. A model under design normally has
warnings, and a generator that refuses until every warning is gone is one
people stop running.

| endpoint | what it does |
|---|---|
| `GET /editor` | the editor (also at `/`) |
| `GET /language` | the function catalogue, all three spellings, and the exclusions |
| `GET /transports` | transport capabilities |
| `POST /expression` | parse, typecheck, render three ways, evaluate |
| `POST /system/validate` | every finding from every section, one sorted list |
| `POST /system/generate` | the crate's sources; 422 if the document has errors |
| `POST /system/compile` | generate, then `cargo build`, and return rustc's own answer |

### Status

Works, and tested against rustc rather than against a golden file: the
language and its three renderings, channel validation and codegen, table-based
machine validation and codegen, the crate assembly, the editor, and `mbsys`.

Not there yet: equations are `f32` only and cannot call each other (the
function set is closed by design, but composition is a real gap); C and Python
are *renderings*, not generators — nothing emits a C or Python project;
machines are flat, with no nesting, no history and no timers as first-class
things; channels carry no versioning or schema evolution, and no transport
implementation ships with them — the trait is yours to implement; the editor
has no undo and no diff.

## Using the model without an ESP32

Everything visible about this project is ESP32 -- the flasher, the image
format, the browser page, the worked example's chip -- and a team on STM32 or
nRF could reasonably read that and leave. The reason would be wrong.

The generated crate depends on `libm` and nothing else, and only because
`core` has no transcendental functions. A model that calls none pulls in
nothing at all. There is no HAL under it, no linker section, no registry: the
schedule is straight-line code and `new()` is `const`.

```sh
mbsys generate doc.json -o ./control
cargo build --release --target thumbv6m-none-eabi     # or whatever you use
```

The test suite builds both worked examples for `thumbv6m-none-eabi` -- an ARM
Cortex-M0, no FPU, no atomics -- and compiles a third-party consumer module
against them, because building is not the same as being usable:

```rust
let command = self.law.step(setpoint, measured);
self.supervisor.command = command;
self.supervisor.dispatch(Event::Tick);
let n = channels::Telemetry { current_ma: (command * 1000.0) as i16, ..z }
            .encode(out)?;
```

### The loop comes with it

The model alone is arithmetic and a jump table. Something still has to decode
a frame, work out which events it raises, run the graph, dispatch and publish
-- and that loop mentions no chip. It used to be generated only inside the
ESP32 firmware crate, so a team on any other part received the model and wrote
the loop themselves, from an example they could not build.

`mbsys generate` emits it. What is left is one `Sink`:

```rust
impl app::Sink for MyUart {
    fn write(&mut self, bytes: &[u8]) { /* your HAL */ }
}

// from your interrupt, your RTOS task, your `loop {}`:
app.push(byte, &mut uart);
```

Or nothing at all, if your HAL already implements `embedded_io::Write` — most
do, and `src/hal.rs` wraps anything that does. The crate asks for
`embedded-io = ">=0.6, <0.8"` rather than pinning a version, because it names
no HAL and pinning one would decide, on your behalf, which ecosystem you are
allowed to be in: esp-hal carries 0.6, embassy-stm32 takes 0.7, and two copies
in one dependency graph do not unify. One consequence worth knowing before you
meet it: 0.7 requires your error type to implement `core::error::Error`, which
0.6 did not.

A control law runs on a period, so the device can say so:

```json
"timers": [{ "event": "tick", "hz": 100, "doc": "the control period" }]
```

```rust
// their timer interrupt, configured from the model's own constant
pub const fn hz() -> f32 { App::TICK_HZ }
fn on_timer(&mut self) { self.app.on_tick(&mut self.uart); }
```

Every way into the application used to be a byte, and the worked example's
"tick" was a message with a non-zero field -- which works because a test
harness sends those messages, and cannot express the ordinary shape of
embedded control. A timer has no message behind it, so a timed control law
runs on the last sample that arrived, which is what a real device does:
samples come when they come, the law runs on its period.

An event raised by both a timer and a message is a warning: it then runs at
the period *plus* whatever arrives, which is rarely what anyone means.

#### The plot runs at the board's clock

A graph says how often a block runs *relative to a base clock*. A device timer
says how often that clock ticks. Only the second is a duration, so it is the
one a trace is measured in -- and a scenario that does not state its own `dt`
now takes it.

Without that the scope assumed 100 Hz while a 20 Hz timer ran the board, so
every settling time, integrator rate and anchored timing check on the plot was
wrong by five times. Silently: both halves stayed internally consistent and
only the axis moved.

A graph divided from a 100 Hz base clock, invoked by a timer at 20 Hz, is now
an **error** -- one of the two is wrong and nothing downstream can tell which.

That is the whole HAL binding, and the suite compiles exactly that shape for
Cortex-M0. The decoding, the event mapping, the schedule and the telemetry are
generated, and are the same code the ESP32 firmware runs -- not a port of it.

The ESP32 firmware is *one caller* of that crate, not a layer under it.
Flashing over Web Serial is how you get to a running board in a minute; it is
not how you use the rest.

Each generated crate carries a `README.md` saying so, because the artifact a
team receives may be the only thing they read.

### What the model costs

Adding sixty blocks to the worked example's control law grew the flashed image
by **320 bytes** -- 77,872 to 78,192. Essentially all of a 76 KB image is
esp-hal and the bootloader; the model itself is a few bytes per block, because
what is generated is arithmetic and a jump table rather than a framework.

### What makes it a controller

The Device pane described a device that receives messages and publishes
telemetry. Two things that make it a controller rather than a relay were
reachable only by editing the document in another program:

* **Runs the block diagram** -- which event runs the control law, and which
  field of the message feeds each graph input.
* **Raised by time** -- which events the passage of time raises, and how
  often, with the period shown in milliseconds beside the rate.

Both were modelled, validated, generated and tested. Neither could be reached
by the person the tool is for, for twenty-two and eight iterations
respectively. A capability nobody can find is not a capability.

Declaring a timer on an event that an arriving message also raises is called
out where it is typed: the model then runs at that period *plus* whatever
arrives, which is rarely what anyone means -- and the worked example's `tick`
already comes from a message, so it is the mistake nearest to hand.

## Flashing a part, and verifying the chain

The last section generates code. This one runs it on something, and then
checks that what runs matches what was modelled.

```sh
mbsys verify src/model_based/example-system.json
```

```
ok   model             0.00s  The model validates
       document_sha256        ef94f6c9d521ebbf…5793f49d0f0d8445
ok   generate          0.00s  Firmware sources generated
       sources_sha256         ef78f17fad3257d4…3522aa5b569ca8bb
ok   build-host        0.03s  Host simulator built
ok   build-firmware    0.05s  esp32c3 firmware built
                              125,708 byte ELF for riscv32imc-unknown-none-elf
       elf_sha256             12641852d03687db…afb5b14246a86ce3
ok   image             0.00s  Flashable image built
                              76,928 bytes, 5 segments, entry 0x42010072
       md5                    d19ab168bf4b3920…4eb6ea8378b847a2
ok   identify          0.00s  Chip identified            magic 0x6921506f
ok   flash             0.01s  Image written              76,928 bytes at 0x10000
ok   verify-flash      0.00s  Device digest matches the image
       device_md5             d19ab168bf4b3920…4eb6ea8378b847a2
ok   boot              0.05s  Device booted
ok   behaviour         1.23s  Device agrees with the model
                              10/10 telemetry frames match the model

VERIFIED (virtual device)
```

(Digests are shown truncated here; the command prints them in full. The first
run compiles esp-hal and takes a minute or so; the build directory is
content-addressed and reused, so later runs are the seconds shown.)

The same chain runs from the editor's **Device** pane, where the last stage is
a table of every frame the device sent against the frame the model says it
should have sent. In the browser the flashing is done by the page itself, over
Web Serial to a real board or over a WebSocket bridge to a virtual one.

### Peripherals as traits, not as one vendor's

The generated app writes frames into a `Sink` and that is all it knows about
the outside. Until now the only thing implementing `Sink` was written by hand
in the ESP32 binary, against esp-hal types — so a team on an STM32 got the
model, the machine and the wire format, and then wrote the adapter themselves.
That is the one piece it would be reasonable to expect from a tool.

`src/hal.rs` is generated instead, against the traits the embedded Rust
ecosystem agreed on rather than against a chip:

- `embedded_io::{Read, Write}` for a byte stream — a UART, a USB-serial
  controller, an RTT channel, a socket.
- `embedded_hal::i2c::I2c` for an I2C bus, with the address the peer answers
  on taken from the model.

```rust
let mut port = Serial::new(uart);          // anything embedded-io
port.poll(|byte, sink| app.push(byte, sink));
app.on_sample(&mut port);
```

The ESP32 binary now uses those adapters rather than its own, so there is one
adapter and it is the one everybody else gets. The proof that it is not
ESP-only is a test: two stub peripherals implementing the traits, driving the
generated app, built for `thumbv6m-none-eabi` — an architecture this project
has never run on, with no HAL in the crate at all.

The dependencies follow the rule `libm` established. `libm` appears when an
equation calls a transcendental; `embedded-io` and `embedded-hal` appear when
the model binds to a device. A model that does neither is still a crate with
no dependencies at all, and no vendor is ever named in one.

**What is deliberately not there.** `embedded-hal` 1.0 models an I2C
*controller* and no target, so an I2C link is the controller polling a peer and
the far side of one cannot be generated portably. Saying so is better than
generating something that compiles on one HAL and nowhere else.

Also fixed here: the firmware manifest asked for `esp-hal = "1.1"`, which is a
caret requirement and admits 1.2 — and esp-hal 1.2 moved `usb_serial_jtag`, so
a crate generated today stopped building against one generated last week. It
is a tilde now, which admits patches only. A generated tree that does not
regenerate the same way is not reviewable.

### External mode: watching a node run, and changing it while it does

The two established toolchains both make this the centrepiece of their
hardware story — LabVIEW binds a front panel to a running RT target, Simulink's
External Mode logs signals and tunes parameters without a rebuild. Two vendors
of opposite heritage arriving at the same feature is the strongest evidence
there is that the domain requires it.

Three things had to be true here and were not.

**A timer had to tick.** `Timer` was in the schema, in the validator and in
codegen — `on_<event>` and `<EVENT>_HZ` were both emitted — and the firmware's
`main` was `loop { read a byte; push it }`. It never called them. So a control
law ran only when a message happened to arrive, telemetry published only when
a transition fired, and a node holding a steady reading said nothing at all,
which is most of what a sensor does. `main` now drives every declared timer
off `esp_hal::time::Instant`, advancing by a period rather than from *now* so
a late tick does not drag the schedule.

A tick publishes whether or not the machine moved. A sample is not a state
change, and a device that spoke only when something happened would be
indistinguishable from one that had stopped. Arriving messages keep the old
rule; both go through one `react`, so no caller can hand the machine a stale
output.

The same assumption was buried in two more places, both found by writing a
model that used a timer: `uncaused-compute` reported *nothing raises 'sample'*
when a timer plainly did, and `_message_field_type` raised `StopIteration`
looking for the message binding a timer-driven law does not have.

**Tuning had to be possible.** Every parameter is a literal in a `const fn`
constructor, so retuning a gain meant a rebuild and a reflash — about a minute,
long enough that nobody tunes a loop that way. A `tuning` binding names an
ordinary inbound channel whose fields write block parameters instead of raising
events:

```json
"tuning": { "channel": "sensor.tune",
            "fields": { "alpha": "lp.a", "gain": "trim.k" } }
```

It therefore inherits the framing, the fixed-size layout and the exact
saturating conversion the wire already has, and it works on any transport a
node can carry rather than only down a cable. Only what is named gets a
setter: a part that accepted a write to anything would have a surface nobody
could review, and this way it is a list in the document and it is in the diff.

**A frame had to say where it came from.** `node` and `uptime_ms` join `state`
and `seq` as runtime variables. Several sensors reporting on one topic is the
ordinary shape of a sensor network and was reported as *publishers a subscriber
cannot tell apart*; carrying `node` is exactly what makes it able to, so the
warning no longer fires when the message does. Uptime is accumulated a period
at a time rather than read from a clock, so the oracle counts the same periods
in the same order and the two agree exactly — including as they drift, which a
hardware clock would not.

`examples/sensor-node.json` is a probe, two edge nodes and a collector. **Watch
it run** in the Device pane opens the port without flashing anything and shows
each field with the range it has been seen in; the frames are decoded by the
same `cobs_decode` and `decode_message` the verification uses, because a second
decoder in the browser would be a second thing to keep right and the two would
disagree in exactly the cases worth watching. A test drives the whole of it
against the virtual device: a node publishing on its own timer, with its gain
changed from 1.0 to 3.0 while running.

### Asking for the board before building it

`navigator.serial.requestPort()` needs transient user activation, and the
first `await` spends it. The flow asked the server to build the firmware
first -- "a minute or so", says its own progress line -- and only then asked
for a port. By then the activation was long gone: Chromium rejected the
request without opening a chooser, and the person was told to *pick a port in
the browser's dialog*, about a dialog nobody had shown them.

So the board is chosen first, straight out of the click, and the build
follows. That is better to use as well as correct -- you pick the board, then
wait, rather than waiting and then being asked.

No automation here can answer a port chooser, so this is not covered by a test
that watches one appear. It is covered by asserting the property that was
violated: `requestPort` is called while `navigator.userActivation.isActive`,
and nothing is fetched before it. Putting the old order back fails that test.

### Two implementations of one reset

The browser had its own copy of the reset dance, and it was the wrong one. It
ran the sequence for a board with a USB-serial bridge -- DTR and RTS wired to
IO0 and EN -- on every part, including the ones whose own controller is the
USB device and which watch the two lines for something different. That is the
worked example's part, and the one on the desk.

Nothing had compared them because the browser's half had never been executed.
The command-line half was made to work against real hardware through seven
protocol bugs; the browser's was written once and never run.

Now the plan tells the browser which interface the model declares, the browser
has both dances, and each is transcribed from `esp_rom.SerialLink` a line at a
time -- because that half writes DTR and RTS separately and the part sees the
states in between. A test runs the command-line reset against a recording
stand-in, runs the browser's through a stubbed port, and compares the two
signal sequences write for write. Putting the single dance back fails it.

The layer above it is pinned the same way. Both hosts implement the ROM
protocol, and the browser's runs only against the virtual device -- which is
also mine, so agreement there is not evidence the two hosts agree with each
other. A test drives both over the same image at the same offset, with a last
block that needs padding, and compares every request in order: command,
payload, value. Sending `FLASH_BEGIN` with four words instead of five fails
it, which is one of the seven bugs the hardware taught.

That comparison found nothing, which is the useful part: reset had diverged
because the bridge answers it as a message rather than as signals, so the
browser's half never ran. The protocol above it does run, and had not drifted.
The difference between believing that and knowing it is the test.

### What "end to end" is being claimed

Each stage records a digest of what it produced and the next checks it, so the
report answers the question a flashing tool usually leaves open — *is the thing
running the thing I edited?*

    document sha256 -> sources sha256 -> ELF sha256 -> image md5
                    == the digest the DEVICE computed of its own flash
                    -> telemetry bytes == the bytes the model predicts

The last link is the one that is usually missing. Tools stop at "wrote 76,928
bytes, verified", which proves the **transfer** and says nothing about the
**program**. Here the flashed device is then talked to: the modelled events are
sent as messages, and what comes back is compared frame by frame against the
same model interpreted in Python. A generator that emits the wrong variable,
tries transition rows in the wrong order, or writes the wire format
big-endian compiles perfectly and fails at that step.

**Two kinds of device, and the report always says which.** With `--port`, that
is a real part: the image is written to its flash, the part computes the digest
of what it holds, and the program that answers the modelled events is the one
that was flashed. Without a port, the device is virtual and what executes is a
*host build of the same generated firmware* — the same app, the same state
machine, the same wire format, with the UART replaced by a pipe. The image is
still built, still written block by block over the real ROM protocol, and still
verified by digest; but those chip bytes are not executed. The distinction is
in every report, because it is the whole distance between "it compiles" and
"it works".

### One crate, three binaries

```
src/lib.rs           the model: equations, channels, the machine, and the app
src/bin/firmware.rs  the chip binary: a HAL, a port, the app
src/bin/sim.rs       a host binary: stdin/stdout, the SAME app
src/bin/wasm.rs      a WebAssembly module: linear memory, the SAME app
```

That split is what makes the thing verifiable without hardware. Neither the
simulator nor the module is a second implementation to drift from the first —
both link the same generated state machine and the same `encode`/`decode`.
What neither can tell you about is the HAL, and that is precisely the part the
report refuses to claim.

`esp-hal` is a dependency of the *chip target only*, so a host build never
pulls in a HAL it cannot use, and `cargo build --bin firmware --target
riscv32imc-unknown-none-elf` never sees the std binary.

Four parts are offered: the RISC-V ESP32s (C3, C6, H2), whose targets ship
with rustup, and the Xtensa S3, which needs a forked LLVM through `espup`. The
difference is not hidden — `GET /capabilities` reports per chip whether its
toolchain is actually installed, and a crate generated for the S3 carries a
`rust-toolchain.toml` naming the forked channel. The RISC-V parts get no such
file, because pinning `stable` for them would be a promise this project has no
reason to make and the first thing to break when somebody's default moves on;
their generated `README.md` gives the `rustup target add` line instead. A part
whose toolchain is missing is reported as missing rather than failing halfway
through a build.

The original ESP32 and the S2 are absent rather than present and broken.

#### What comparing the two halves cannot catch

`mbsys verify` compares a flashed part against the model's own interpreter,
and `mbsys equivalence` compares every realisation against every other. Both
are worth having and neither can find a **common-mode omission**: the oracle
and the generator are derived from one document by one program, which is the
property this project keeps celebrating, and it means a thing that is missing
from both is missing from the comparison too.

There is a worked example of exactly that, found by an outside reader rather
than by the suite. A state machine enters its initial state on the way up, and
entering a state runs its `on_entry`. The generated table carried a `start()`
saying so, with a doc comment telling the caller to run it once before the
first event — and no caller ever did, in the firmware or the simulator, and
the Python oracle had no `start` at all. So the initial state's setup never
happened anywhere, the two halves agreed perfectly about it, and every frame
comparison passed. The worked example's initial state has no entry actions,
which is why it survived thirty-nine iterations.

Both halves now enter the initial state, and a test holds each of them to it
separately. But the general point stands and is worth stating plainly: the
comparison proves the halves agree, not that either is right. Only a
requirement, written by somebody who knew what the system was supposed to do,
asks the other question.

### The binding is written down, not inferred

A message is not an event, and nothing about the model says which is which.
So the document says it:

```json
"device": {
  "chip": "esp32c3", "machine": "hatch", "baud": 115200,
  "inputs": [
    {"channel": "hatch.command", "event": "cmd_open", "when": "open > 0.5 && rate == 0"},
    {"channel": "hatch.command", "event": "tick",     "when": "rate > 0"}
  ],
  "telemetry": {
    "channel": "hatch.telemetry",
    "fields": {"pos": "pos", "current_ma": "pos * 1000", "state": "state", "seq": "seq"}
  }
}
```

`when` is an ordinary expression over the message's own fields and telemetry
fields are expressions over the machine's variables, so both are parsed,
type-checked and rendered by the same code as every other expression in the
model. A telemetry field with no expression is an **error**, not a zero: an
unexplained zero arriving from a device is the worst possible failure mode,
because it looks like data.

### The oracle runs at the target's precision

This one was found by the tool rather than reasoned out in advance. The first
comparison between the generated firmware and the Python interpreter diverged
at the seventh telemetry frame — and the interpreter was wrong. The generated
code accumulates `pos = pos + step` in `f32`; the interpreter was accumulating
in `f64` and rounding once at the end, which is not the same number after seven
additions.

So `expr.evaluate` takes a precision, and anything used as an oracle runs at
the target's. It makes `+ - * /` exact against the generated code, which is
what iteration is built from; transcendentals may still differ in the last
place between `libm` and the host, and that limit is stated where it matters.

### The image format is implemented, and checked against espflash

`espflash` is not shelled out to. The ESP-IDF image format is built here —
header, segment table, the checksum, the SHA-256 — for one reason worth the
effort: **64 KiB alignment**. A segment the MMU maps from flash has to sit at
an offset congruent to its virtual address modulo the page size, and the format
has no padding field, so alignment is achieved by inserting a whole padding
*segment*. That is why 11 KiB of code becomes a 75 KiB image, and an
implementation that skips it produces a file that passes its own checksum and
does not boot.

Getting it right is checked rather than asserted: a test builds the example
firmware, runs it through both this and `espflash`, and compares. The images
are **byte-for-byte identical**, once the same chip-revision policy is passed
in — espflash reads that from the ELF's metadata, and this takes it as an
argument. The test skips when espflash is not installed.

### What hardware found that the simulation could not

An ESP32-S3 on the end of a USB cable found seven things, and every one of them
had passed the virtual device. They are worth listing because they are all the
same shape: the simulator was **more forgiving than the part**, and a simulator
that is easier to talk to than the thing it stands in for turns a green suite
into a claim nobody should believe.

1. **`SPI_ATTACH` is mandatory, and its absence is silent.** Until the ROM has
   been pointed at its flash, `SPI_FLASH_MD5` does not return an error -- it
   returns *nothing*, which on a serial line is indistinguishable from a dead
   cable. The virtual device answered regardless.
2. **`FLASH_BEGIN` takes five words on the S2 and later**, not four; the fifth
   says whether the ROM should encrypt as it writes. A four-word request is not
   malformed, it is a request for a different chip, and the ROM says only
   "could not parse the message".
3. **The `FLASH_END` reply must not be trusted.** Only the stub loader answers
   it properly; a ROM refuses it, and treating that as fatal aborts a flash
   that has already landed. esptool ignores it for the same reason.
4. **A digest cannot be read while the part is still in flash-download mode.**
   Re-entering the loader first is both necessary and better: it reads what the
   flash *holds*, not what the write thought it wrote.
5. **DTR means opposite things to the two programs.** The ROM loader answers
   only a host that asserts DTR; the application answers only one that does
   not. Opening a port asserts it, so the default is right for flashing and
   wrong for talking. Backwards, you get a device that reads everything you
   send and replies to nothing -- which looks exactly like broken firmware.
6. **Booting costs two USB enumerations, not one.** The controller belongs to
   the chip, so a reset takes the device node down; then the application
   initialises it *again* for itself. Reopening immediately lands on the ROM's
   device, which vanishes underneath you a moment later.
7. **The app descriptor's section name is a version coupling.** esp-hal's
   linker script places `.flash.appdesc` first; `esp-bootloader-esp-idf` before
   0.5 emitted `.rodata_desc.appdesc`, which matches nothing in that script and
   lands in the orphan pile after `.rodata`. Every tool accepts the result --
   it builds, `espflash` flashes it, the digest verifies -- and the part
   refuses to boot, saying so only on a UART nobody was watching:

   ```
   E boot_comm: Image requires efuse blk rev >= v359.46, but chip is v1.3
   E boot: Factory app partition is not bootable
   ```

The image builder learned two more from a second chip. Reading ELF **program
headers** instead of sections double-counts memory that is addressable twice
(on the S3 the same SRAM is both DRAM and IRAM, under one `PT_LOAD`); and
sections have to be **padded to alignment before** they are tested for
adjacency, or the one-to-three byte gaps a linker leaves turn neighbours into
separate segments and cost whole 64 KiB pages of padding. Together those made a
78 KiB image into a 143 KiB one. Neither was visible on the first chip, which
is the argument for cross-checking on two.

The fixes went into both the flasher **and** the virtual device: it now stays
silent without `SPI_ATTACH` and refuses a four-word `FLASH_BEGIN`, so the
conversation that passes in CI is one a part accepts.

### Does it terminate, and is it deterministic?

Two questions, and they have different answers.

**Termination: yes, everywhere.** Every wait is bounded. The protocol commands
take a deadline; `sync` takes an attempt count; reopening a re-enumerating port
gives up after ten seconds; the exchange bounds each step. A device that says
nothing produces a failed stage, never a hung one, and there are tests that
assert exactly that against a deliberately deaf link. The parser's loops
consume a token per iteration, the scheduler's is Kahn's algorithm, and the
one drain that had no structural bound now has one -- its producer could never
have flooded it, but "in practice it stops" is not a termination argument.

**Determinism: yes up to the serial port, and necessarily not past it.**

Measured rather than assumed. Generation is a pure function of the document
(tested). The image is a pure function of the ELF (tested, and byte-identical
to espflash's on two chips). Four consecutive runs of the whole virtual
pipeline produce byte-identical ledgers -- same image digest, same ten
telemetry frames, same everything.

Compilation needed a fix to get there. Two clean builds of an identical
document differed by **exactly one byte**: the tens digit of the seconds in a
build timestamp that `esp-bootloader-esp-idf` stamps into the ESP-IDF
application descriptor. Everything the compiler emits was already
deterministic. `SOURCE_DATE_EPOCH` is now pinned for the build, which restores
the property that matters -- not tidiness, but that the evidence chain is
**re-derivable**. A digest you can read but cannot reproduce records what
happened; it does not let anyone check it afterwards, which is most of the
point of writing it down. (A caller who wants a real timestamp can still set
the variable.)

Past the serial port, no. The `behaviour` stage is a wall-clock-bounded read
loop against a physical device: it waits for the frames a step should produce,
plus a short grace so that a device saying MORE than the model predicted is
caught too. A part that answers slower than the deadline yields a different
result -- a missing frame and a reported mismatch, never a hang. That is
inherent in talking to hardware rather than a defect to be engineered away, and
it is why the stage reports the frames side by side instead of a verdict: a
timing failure and a behavioural one look different when you can see both
columns, and identical when you cannot.

### Two implementations of the protocol, on purpose

The ROM serial loader protocol — SLIP framing, an eight-byte request header, a
checksum over payload data only — is implemented twice: in Python
(`esp_rom.py`) and in JavaScript (the editor's flasher). That is not an
accident of porting. The browser is where flashing actually happens and a bad
place to discover that your framing is wrong, so the browser's implementation
is driven against the Python one over a WebSocket bridge, in a test, before it
is ever pointed at a board.

Both are written from esptool's documented wire format, and both have since
flashed a real ESP32-S3 — the Python one directly, the JavaScript one against
the Python device over the bridge. Everything the section above records was
found by the first of those, and fixed in both.

| endpoint | what it does |
|---|---|
| `GET /device/chips` | the parts this can build for, and their magic values |
| `POST /device/plan` | validate, generate, build, and return the image and the exchange script |
| `POST /device/observe` | compare what a device said against what the model says |
| `POST /device/verify` | the whole chain against a virtual device, server-side |
| `WS /device/serial` | a virtual ESP32 on the end of a socket, for the browser's flasher |

```sh
mbsys firmware doc.json -o ./firmware   # the crate: lib + three binaries
mbsys verify   doc.json                 # the whole chain, with a ledger
```

The browser never learns the model's message layout: frames to send arrive from
the server as bytes, and frames received go back to be decoded. There is
exactly one implementation of the wire format in JavaScript, and it is none.

### Status

**Verified on hardware.** An ESP32-S3 was flashed by this tooling and then
interrogated: the modelled events went out over its built-in USB-serial-JTAG,
and all ten telemetry frames it sent back matched the model's own predictions
exactly, `f32` bit patterns included. The full ledger:

```
ok   model           0.00s  0 error(s), 5 warning(s)
ok   generate        0.00s  11 files
ok   build-host      0.03s  the host simulator
ok   build-firmware  0.09s  190,388 byte ELF for xtensa-esp32s3-none-elf
ok   image           0.00s  77,616 bytes, 5 segments, entry 0x403785f0
ok   connect         0.00s  /dev/ttyACM0, usb-serial-jtag
ok   identify        0.62s  esp32s3, magic 0x00000009
ok   flash           1.81s  77,616 bytes in 76 blocks at 0x10000
ok   verify-flash    0.76s  the device computed the digest of its own flash and it matches
ok   boot            2.01s  running the image that was just written
ok   behaviour       1.48s  10/10 telemetry frames match the model
```

Also tested: the image is byte-identical to espflash's on **two** chips, the
ROM protocol round-trips between two independent implementations, the digest
check catches a single flipped bit, and the browser drives the whole chain in a
Playwright test ending in a frame-by-frame comparison.

Not there yet: three RISC-V parts and the ESP32-S3 (the other Xtensa parts are
the same work and simply have not been run); no bootloader or partition table
is written, so the image goes to the app offset of a part that already has
both; no OTA, no secure boot, no flash encryption; the exchange script's
condition solver is crude, nudging a field either side of the constant it is
compared against; and a device that disagrees with the model is reported, not
diagnosed.

## The same topology, on a service mesh

The channel model records who publishes to a channel and who subscribes. On a
device that is a comment. On a cluster it can be **enforced** — and the gap
between documented and enforced is the reason to generate the mesh from the
model rather than write it alongside.

```sh
mbsys mesh manifests doc.json | kubectl apply -f -
mbsys mesh sources   doc.json -o ./mesh     # the crate and its Dockerfile
mbsys mesh verify    doc.json               # the ledger below
```

```
ok   cluster        0.03s  Cluster reachable
ok   pods           0.04s  Every node is running with a sidecar
                           3/3 pods ready
ok   declared       6.92s  The declared publisher reaches the subscriber
                           supervisor -> controller -> observer: 10/10 telemetry
                           frames match the model
ok   undeclared     4.29s  An undeclared publisher is refused
                           observer -> controller: sidecar denials 3 -> 4, and 0
                           further telemetry bytes

VERIFIED (mesh)
```

### Both directions, because one of them is free

That a declared edge carries traffic is the easy half, and **a mesh that
permits everything passes it**. The half worth testing is that an undeclared
edge is refused. So each node gets its own `ServiceAccount` — a shared one
would make every pod present the same certificate and the policy could not tell
a declared publisher from anything else — `PeerAuthentication` is STRICT so the
identity is mTLS rather than a header, and each subscriber gets an
`AuthorizationPolicy` naming exactly the principals the model says publish to
it. An ALLOW policy is deny-by-default for what it selects, so one generated
object states both halves.

The refusal is checked against the **sidecar's own RBAC counter**, not the
client's impression. A denied L4 connection is accepted and then closed with
nothing said, so from the client end it is nearly indistinguishable from a peer
that had nothing to say — the generated node reports `CLOSED-BY-PEER` and the
proxy reports the truth.

### What runs in the pod

The same `App`, the same generated state machine, the same COBS frames as the
firmware — a TCP socket where the UART was. One library, now three binaries:
the chip's, the host simulator's, and the pod's. A mesh test that exercised a
reimplementation would be testing the reimplementation.

The image is `FROM scratch` around a 578 KB static binary. There is no shell in
it to debug with, which is the trade.

Only channels on a transport a sidecar can carry are meshed; a CAN frame does
not become routable by wishing, and one on a bus transport is reported and
skipped rather than quietly turned into a port. A publisher is wired to one
destination, so a channel with several subscribers has the others authorised
but not sent to — reported as `fan-out-not-generated` rather than left to be
discovered.

### Where this was run

A rootless `kind` cluster under podman with Istio 1.30.4, with **container
storage redirected to tmpfs** — the machine this was built on had 2.3 GB free on
its root filesystem, and a cluster's images would have filled it. Everything
above ran without touching that disk. `tests/test_istio_e2e.py` skips unless a
cluster is already prepared; its docstring says how, and `tests/test_k8s.py`
checks the policy generation offline, where it belongs.

## One document, seven realisations

Each half of this project checks itself against the model separately: the
firmware on a part, the pod in a mesh, the page in a browser, the WebAssembly
module, the simulator on the host. `mbsys equivalence` runs one document on
every realisation available and puts them in one table.

```
$ mbsys equivalence doc.json --port /dev/ttyACM0
document a83cc701bcdf10bbc4d5f20b90bbc0cbebf59f8639d6530f7085f45654d580ca

substrate  frames  telemetry digest  status
oracle         10  c723f96426a80003  agrees
host           10  c723f96426a80003  agrees
wasm           10  c723f96426a80003  agrees
virtual        10  c723f96426a80003  agrees
browser        10  c723f96426a80003  agrees
mesh           10  c723f96426a80003  agrees
mcu            10  c723f96426a80003  agrees

AGREE across 7: oracle, host, wasm, virtual, browser, mesh, mcu
```

### What this does and does not prove

**It is not a new guarantee.** If every realisation matches the oracle, they
match each other; pairwise agreement follows, and claiming otherwise would be
the sort of overstatement the rest of this exists to avoid.

What it adds is **provenance**: one document digest, seven named realisations,
one telemetry digest. Seven passing test files prove seven things about seven
artefacts built at seven different times. This proves one thing about one
document — and configuration drift, a cluster still running last week's image,
shows up as a digest that does not match, which no per-substrate check can see.

And **coverage, stated rather than assumed**. Every substrate is optional: no
board, no cluster, no browser, no compiler. A suite where they all skip is
green and has checked nothing, so fewer than two answering is reported as
`NOT COMPARED` rather than passed. There is a test asserting that, and another
asserting that the guard would still catch it.

### The one thing it found

On its first run the browser row disagreed. Not a bug in the firmware, the
mesh, or the editor: **JavaScript has a single number type**, so a telemetry
field of `0.0` returns from the page as `0`, and a digest over the raw values
called that a difference.

The interesting part is that no per-substrate check could see it, because
Python holds `0 == 0.0` — the browser test passed, and the digests still
differed. The fix was not to loosen the digest but to say what the value *is*,
and the model already does: `pos` is an `f32` on every substrate, whatever
carried it. Frames are now normalised against the model's declared field types
before anything is hashed.

So the matrix's first find was a flaw in its own comparison rather than in the
system. That is worth writing down as what it was.

## The browser runs the model, not a description of it

The editor could always simulate a document. It did so by posting it to the
server and letting a native binary answer — a good answer about the *model*
and a poor one about the *artefact*: the bytes the page drew had been produced
by a process on somebody else's machine, framed by code compiled for x86.

`mbsys` now compiles the same generated crate to `wasm32-unknown-unknown`, and
the editor runs it in the page. **Watch it in this page** needs no board, no
serial port and no bridge; **Verify (in this page)** runs the modelled exchange
against it and compares the frames.

```sh
mbsys equivalence doc.json --substrate oracle --substrate host --substrate wasm
```

### A bare module, and why that was the cheap choice

The artefact is a `#![no_std] #![no_main]` binary exporting seven C functions
and its linear memory. **No `wasm-bindgen`, no allocator, no generated
JavaScript.** That looked like the risky choice and is the cheap one, because
only one direction of this interface needs a buffer at all: input is one byte
per call, which `App::push` already was, and output is a `static` array drained
after each call — three lines of JavaScript.

`wasm-bindgen` exists to marshal `String`, `Vec` and closures, none of which
appear here. It would have cost a second host CLI pinned to the exact crate
version, a JavaScript glue module in an editor that has no build step, and an
allocator in a crate whose README says it has none.

The ABI is **fixed and model-independent** — `start`, `push`, `push_stream`,
`tick`, `timers`, `out_ptr`, `overflowed`, `memory`. Only the bodies vary with
the document. That is what lets the page's driver be written once and never
regenerated; an ABI shaped by the model would force generated JavaScript, which
forces a build step, which brings back the whole argument for `wasm-bindgen`.

### Byte-identical, not merely equivalent

Feed the same script to `sim --clock=stream` and to the module's `push_stream`
and the output is **byte-for-byte the same**. That is strictly stronger than
the equivalence matrix, which digests *decoded* telemetry and would accept two
substrates that framed the same values differently.

It is achievable because of the existing design rather than anything added for
it: the library is `#![no_std]`, so a transcendental goes through the `libm`
crate on both sides rather than glibc on one and a wasm shim on the other, and
`Saturate` renders as a ternary rather than `f32::min` — so the one genuine
wasm/x86 divergence, what `min` does with a NaN, is unreachable.

### What it does not cover

**"The browser runs the same code the board runs" is true of the application
logic and the wire format, and false of the HAL.** `src/hal.rs` and
`src/bin/firmware.rs` are not in the wasm build. `sim.rs` has always said the
same thing about itself, in the same words.

The `wasm` substrate runs under `wasmtime`, not a browser, and deliberately:
the browser CI job does not gate pull requests, so a Playwright-only substrate
would never gate one either. That means it proves **the module** matches the
model, and *not* that the editor's hand-written driver drives it correctly.
That claim belongs to a browser test, and saying so is better than pretending
one substrate covers both.

Nor does this weaken the rule that framing is decoded on the server
(`DESIGN.md`). It strengthens it: `WasmPort` moves bytes into and out of linear
memory and knows nothing about COBS or channel indices, so what runs in the
page is now the *generated Rust* a board would run rather than JavaScript that
resembles it. There is a source-reading test rather than a memory of the rule.

The `esp` toolchain ships no `wasm32-unknown-unknown` std, so the wasm build
sets `RUSTUP_TOOLCHAIN=stable`, which beats any `rust-toolchain.toml` the chip
binding pinned. That is desirable anyway: a browser artefact should not need a
vendor's fork of Rust — the same lesson
`test_the_host_does_not_need_the_chip_toolchain` already encodes for `sim`.

## A second family: what an STM32 gets, and what it is not promised

The generated crate was always portable — `tests/test_portable.py` builds it
for Cortex-M0 as a standing proof — but the *wrapper* was ESP-only: the
manifest, the linker configuration, the chip binary, the flash image, and the
ROM loader. A second family now has its own wrapper, and the split is visible
in the tree: `codegen_app.py` holds everything that names no chip, `esp32.py`
and `stm32.py` hold what does, and `firmware.py` dispatches on
`Chip.family` with **no default** — an unknown family raises rather than
quietly generating somebody else's manifest.

`src/hal.rs` binds unchanged, which is what `codegen_hal.py` was written for:
`embassy_stm32::usart::BufferedUartTx` implements `embedded_io::Write`, which
is all `Serial<T>` asks for. The chip binary waits on `select(next byte, next
due timer)`, because a blocking read would stop the clock on a quiet bus.

### `stm32f407vg` is not in `CHIPS`, and that is the point

`device.py` says listing a part nobody has run is how a catalogue becomes a
promise it cannot keep. Nobody has run this one. So the generator, the family
dispatch, the observe-only ledger and their tests have all landed, and the
catalogue promises exactly what it promised before. The tests build their own
`Chip` and patch it in for the duration; reading that as "nearly ready" is
right, reading it as "supported" is what the absent entry prevents.

### The attestation that is missing, stated rather than omitted

STM32F4 has no equivalent of the ESP parts' `SPI_FLASH_MD5`, where the **device
digests its own flash** and the host compares that digest against the image it
built. Without it there is no way, from here, to know that the part in front of
you is running the image above.

So the chain is `model → generate → build-host → build-firmware → artifact`,
then `boot` and `behaviour`, and the missing link is a **stage**:

```
ok  artifact    7,792 bytes at 0x08000000 of 1,048,576
ok  provenance  NOT ATTESTED: this run did not write the flash and cannot
                attest that the running image is the one built above…
ok  behaviour   16/16 telemetry frames match the model
```

`provenance` carries `compared: false`, which `Report.uncompared` already
recognises and which already prevents a VERIFIED claim — the mechanism
`checks.py` settled for the model layer, reused rather than reinvented one
layer down. "Not attested" is not "not tested": the behaviour row is a real
result, and a different one.

The `artifact` stage asserts a minimum image size, which is not paranoia.
Without `-Tlink.x` the linker keeps no `.vector_table`, garbage-collects the
program as unreachable, and **still produces a valid ELF**: build, flash and
verify all report success and the board does nothing.

**Not built, and why.** No AN3155 ROM-bootloader client — it would be a second
`esp_rom.py` for a route that needs a human to move BOOT0 anyway. No USB
CDC-ACM interface: `embassy-usb`'s `CdcAcmClass` is async-only and has not been
wrapped into the blocking `embedded_io::Write` that `hal.rs` binds to, so
`INTERFACES_BY_FAMILY` offers an STM32 only `uart0` and a binding asking for
USB is a validation error. That is a statement about this project, not about
the silicon, and the error says so.

## Running a control law on the device

A block graph used to be generated into the firmware and never called: the
state machine ran, the dataflow did not. A `compute` binding says which event
runs the graph and where its inputs come from:

```json
"compute": { "on": "tick", "inputs": { "setpoint": "open", "measured": "rate" } }
```

Nothing new was invented to say it — an event, and fields of the message that
raised it, are vocabulary the device binding already had. The order on the
device is fixed and worth stating: **the graph computes from the message, then
the machine reacts, then telemetry is published**, which is the only order in
which a published sample is consistent with itself. Telemetry expressions can
read the graph's outputs by name alongside the machine's variables.

The Python oracle runs the graph in the same order, so what the device computes
is compared frame by frame against what the model says it should — the same
check the state machine already got, now covering the arithmetic too.

## What the model can and cannot say

Four questions worth answering precisely, because the difference between
"declarable" and "generated" is where a modelling tool misleads you.

**State machines — yes, fully.** Table-based, event-triggered, with guards and
actions as expressions, validated for unreachable rows, unreachable states and
dropped events, and generated as a lookup rather than a search.

**Pure functions — generated, but not callable from the model.** A named
equation becomes an `#[inline] pub fn`, rendered in Rust, C and Python. What
you cannot yet do is *use* one: the expression language's function set is
closed to the C/Python intersection, so a guard cannot call `disc_area(r)`.
Equations are leaves. Composition is the clearest missing feature here.

**One signal on several transports — declarable, not fanned out.** An `i32`
on CAN, serial and UDP multicast at once is expressed as three channels sharing
a message type, one publisher, three transports. That validates, and each gets
its own generated module with its own endpoint, its own payload ceiling and its
own QoS check — the CAN one is refused if the message will not fit a frame, the
UDP one if the channel demands reliability.

What the model does *not* have is the idea that those three are **one signal**.
They are three independent channels that happen to share a type, nothing checks
they stay in step, and no generated node sends one value to all three — the
device publishes its telemetry on one channel, and a mesh node publishes to one
destination. Both are now reported (`fan-out-is-not-one-signal`,
`fan-out-not-generated`) rather than left to be discovered, because a model that
accepts something looks like a model that supports it.

**Multi-input blocks and update rate — now checked, having been silent.** The
generated `step()` runs every block exactly once per call, so a block diagram
here is single-rate by construction. That was true before and unstated, which
made this possible:

```
sensor   (100 Hz) ─┐
                   ├─> Sub ─> ...
setpoint  (10 Hz) ─┘
```

Well-formed as a graph. It resolves, schedules, compiles, and produces numbers
in which one operand is nine steps stale. Nothing said so.

A block may now declare `rate_hz`; rates propagate to whatever they drive, and
a block whose inputs arrive at two different rates is an **error**, named at the
block with both rates and both paths:

```
ERROR: rate-mismatch: err: inputs arrive at different rates (10 Hz via
setpoint -> b; 100 Hz via sensor -> a). The generated step() runs every block
once per call, so the slower operand would be stale and the arithmetic would
mean nothing. Split the model, or resample before combining them.
```

Refused at generation rather than reported, on the same reasoning as an
algebraic loop: the alternative is a plausible wrong answer. A model that
declares no rates is unaffected — silence is not a contradiction.

### Time-triggered, event-triggered, and the boundary between them

**Both paradigms are here, and until now neither could reach the other.**

A block diagram is *time-triggered*: `step()` runs the whole schedule, and
nothing in it responds to an event. A state machine is *event-triggered*:
`dispatch(event)` is the only entry point, and nothing is evaluated between
events. They generate as separate modules of one crate — `blocks.rs` and
`hatch.rs` — and neither mentions the other.

**Between time domains: an explicit crossing, and a divided clock.**

The schedule now keeps one clock, the fastest rate in the model, and a block
declared slower runs on every Nth tick of it. Blocks are still one ordered
straight-line schedule, so the optimiser still sees the whole graph; what
changes is that a slow block's output is *held* in a field between its runs
rather than recomputed:

```rust
pub struct Model {
    b_setpoint: Gain,
    /// Ticks of the base clock, for the divided rates below.
    tick: u32,
    /// `setpoint` runs every 10 ticks; between them its output is held.
    h_setpoint: f32,
}

/// One tick of the base clock (100 Hz).
pub fn step(&mut self, in_fast: f32, in_slow: f32) -> f32 {
    if self.tick % 10 == 0 {
        self.h_setpoint = self.b_setpoint.step(in_slow);
    }
    let s_setpoint_y = self.h_setpoint;
    ...
```

Crossing a domain needs a `ZeroOrderHold`, which is the only block permitted a
different rate on each side. It is a block rather than an implicit conversion
so that the crossing is visible in the diagram — wiring two rates straight into
a `Sub` is still the error from the previous section. Rates must divide the
base evenly: 100 Hz and 30 Hz cannot share a tick, and nothing here will round
one of them for you.

A model that declares no rates generates exactly as before, with no clock and
no held fields. There is a test asserting that, because a feature that changes
the output of models that do not use it is not a feature.

**Between time and event: not built.** A block diagram cannot raise an event
into a machine, and a machine cannot enable a subsystem or supply a signal to
one. That is the significant remaining gap, and it is a metamodel decision with
several defensible answers — an event-emitting block kind, a machine that
exposes its state as a signal, a machine that gates a subsystem — so it is
written down here rather than guessed at.

## A second model

`examples/thermostat.json` is deliberately not the hatch: a different chip
(`esp32c3`), a graph whose output feeds the supervisor's guards directly
rather than a telemetry field, hysteresis instead of travel, and ramps instead
of steps.

```sh
mbsys validate examples/thermostat.json   # 0 errors, 0 warnings
mbsys check    examples/thermostat.json   # 9/9 across 3 scenarios
```

It exists because a tool that only works on the model it was developed against
is a demo, and the way that failure hides is that every test passes. Writing
it as an outsider found a real defect in the first hour: a check could not
name a declared output at all — the section above is the fix.

Its first version could not state its own central requirement: "the heater
never chatters" is about **states**, and a scenario ran only the block graph.
That is what `event` on a scenario fixes, above — the thermostat now says it
directly, and a third scenario dithers the reading inside the deadband so the
requirement is exercised rather than assumed.

## What a modelled number becomes on the wire

A model holds `f32`. A channel field is a `u8`, an `i16`, a `bool`. Something
converts, and both halves do it: the generated Rust with an `as` cast, the
oracle in Python. **They disagreed.**

Rust's float-to-integer `as` saturates and sends NaN to zero. The oracle
wrapped, which is C's rule. A command of `-1000.0` published into an `i16` as
milliamps was reported by the model as **-16960** and by the part as
**-32768** -- two wrong answers to the same question, inside the machinery
that exists to prove the two agree. Nothing caught it because the worked
example's command is limited to ±1 and never leaves an `i16`.

The conversion is now checked against the compiler itself: a test generates a
Rust program over thirteen values and six integer types, runs it, and compares
every answer to the oracle's. Restoring the old rule fails it.

### A sequence number that stopped counting

Worse, and separate. The counter was a `u32` squeezed into its `u8` field by
that same saturating cast, so after 255 frames a device reported `seq = 255`
for ever. A sequence field exists to show that a frame went missing, and this
one silently stopped being able to. The end-to-end run exchanges ten frames,
which is why it was never seen.

The counter now lives at the width of the field that carries it, in the
generated struct and in the oracle alike, so it wraps as a counter should.

### Agreeing on a wrong number is not agreement

Making both halves saturate identically fixed a real divergence and removed an
accidental alarm. Before, an out-of-range value made the model say one number
and the part another, and comparing frames failed -- for the wrong reason, but
it failed. Afterwards they agree, on a number the model never computed, and
the comparison passes.

So the accident was replaced with a signal. Only the oracle can raise it: the
part never had anything but the clamped value, and the model is the only half
that knows what was meant.

```
error: hard:current_ma: reaches 108896 at t=0.39, and an i16 carries -32768 to
       32767. The part would publish the nearest value it can hold, and the
       model would agree with it, so nothing comparing frames would notice
```

It is checked over the scenarios somebody wrote, in `mbsys check`, with no
board and no build -- because the generated exchange holds the control law at
zero and could never reach a limit. `mbsys verify` reports it too, and a run
that had to clamp does not pass.

A field carrying `seq` is exempt: it wraps in its own width, so it cannot
overflow and says nothing about the model.

## Deploying it as a web service

The intended shape is one a team hosts, and a user reaches with a URL and a
cable — the ESPHome web installer's model, with a modelling tool behind it. The
browser flashes the board over Web Serial; the server builds the firmware.

```sh
uv pip install '.[service]'         # or any installer you have
mbsys warm                          # once, at deploy
mbsys serve --host 0.0.0.0 --port 8000
```

**Serve it over https.** Browsers offer Web Serial only to a secure context, so
a page served over plain http from anywhere but localhost has no
`navigator.serial` at all. The editor detects that and says so — naming the
page rather than blaming the browser, because the browser is usually fine and
"unsupported browser" sends people looking for a fault they do not have. Behind
a TLS-terminating proxy the requirement is satisfied.

**Warm it at deploy time.** The first model built on a fresh server compiles
esp-hal and its dependency graph. Measured here: 21 seconds for a model the
machine had never seen, against about 3 for every model after it, because all
models share one target directory. `mbsys warm` pays that once so the first
visitor does not.

Two consequences worth knowing. Cargo locks a target directory, so concurrent
builds serialise rather than corrupt each other — fine for a small instance, a
queue for a large one. And per-model directories accumulate one per distinct
document; `mbsys warm` prunes the least recently used, and `MBSE_TARGET_DIR`
moves the shared one off a tmpfs if you would rather it survived a reboot.

**The server needs the toolchain for the chips it offers.** A deployment
without cargo can validate, generate and show code, and cannot build. One with
stock rustup can build for the RISC-V parts; the Xtensa parts need the forked
toolchain from `espup`. `GET /capabilities` reports exactly what this instance
can do, per chip, with the command that fixes each gap:

```json
{"chips": {"esp32c6": {"buildable": false,
   "missing": ["the riscv32imac-unknown-none-elf target
                (`rustup target add riscv32imac-unknown-none-elf`)"]}}}
```

The editor reads it and says so on the Device pane *before* the button is
pressed. A chip being in the catalogue means the tool knows how to build it,
not that your deployment can — and finding that out as a wall of cargo output
is the worst version of the news.

## Status (MBSE core)

Early. The core, traceability and validation work and are tested; there is no
diagram export, no query language, and no incremental/merge story for models
assembled from several files.
