# Design notes

`README.md` explains what this project does and why each piece is the way it
is. `PMF.md` is the running log of what was built and what wants validating.
This file is for the decisions that constrain future work: the invariants that
must not be traded away, and the ideas from other tools that were considered
and deliberately not taken.

It exists because most of these decisions are easy to give away by accident,
one convenience at a time.

---

## The invariant: the model has no coordinates

A block's position in the diagram is **computed**, not stored. Its column is
how far down the chain that feeds it it sits; its row is where it falls among
its peers in that column. Nothing about layout appears in the document.

This is load-bearing in three separate ways, and each is a thing the project
claims out loud:

- **The diagram is a picture of execution order.** The ordinal in the corner
  of a block is the line of the generated `step` it occupies, from the same
  `step_order()` call the generator makes. A block's *column* is how far down
  the chain that feeds it it sits, which is the same thing on an acyclic
  graph and is not on a feedback one: a stateful block breaks the cycle, so it
  can sit right of a block that runs after it. Read the ordinals, not the
  left-to-right order — and a hand-placed block would make even the ordinals
  a drawing of somebody's preference instead.
- **A model diff shows what changed, not what moved.** The pitch is that a
  model is text a team reviews. Coordinates in the document mean a diff full
  of coordinates, and a reviewer who learns to skim them learns to skim the
  file.
- **A generated diagram cannot drift from the model.** There is no second
  representation to keep in sync, no "the layout says this and the graph says
  that".

**So: a wire can be drawn; a block cannot be dragged.** Where a block sits is
a fact about the model rather than a preference about the picture. Any feature
that requires storing a position is refused, and if the layout is bad the
answer is a better layout algorithm.

The known cost: at seventy blocks the long wires from `roll_out` to the four
mixers cross most of the diagram. That is a real complaint and the fix is
routing (see *junctions* below), not coordinates.

---

## Node-RED, item by item

Node-RED is the closest widely-used thing to this editor: a browser flow
editor over a text document. It is worth mining, and worth being explicit
about where it goes the other way.

### Rejected

**Stored `x`/`y` per node.** Node-RED's `flows.json` carries coordinates for
every node, which is why its diffs are famously noisy and why merging two
people's edits is unpleasant. This is the single most tempting thing to copy
and the one that would cost the most — see the invariant above. Not doing it
is why our diagram means something Node-RED's cannot.

**Free-form canvas.** Following from the same decision: no empty space to drop
a block into, because there is no space, only columns the schedule implies.

### Taken, or worth taking

**Drawing wires on the diagram** *(done, iteration 36)*. Node-RED's core
interaction. Ours is click-then-click rather than drag: fewer moving parts,
works on touch, and testable without simulating a drag. Landing on an input
that already has a source replaces it, because the graph refuses an input
driven twice and replacing is what dropping a wire on an input means
everywhere else.

**A palette you add blocks from** *(open)*. Adding a block here is "+ Add" in a
table, then changing a dropdown. Node-RED's searchable, categorised palette is
the right shape — more so now that a document can define its own block kinds,
which should appear in the palette beside the stock nine rather than being
discoverable only as a dropdown entry.

**Editing a block where the block is** *(open)*. Node-RED opens a properties
panel on the node. Here you find the block's row in a table further down the
pane. Now that blocks are click targets, the parameters could come to the
block.

**A dirty indicator** *(open)*. Node-RED tells you there are undeployed
changes. Here `Save` downloads a file and nothing says whether what is on
screen matches what is on disk. This matters more than it sounds: the whole
workflow assumes the document lives in the user's git repository.

**Junctions / link nodes** *(open)*. Node-RED's answer to a wire that crosses
the whole canvas. Ours is the same problem, and the honest fix given the
no-coordinates invariant: a wire may be broken into a named hop that the
layout treats as a boundary. Note this must be *presentation*, derived from
the graph — the moment a junction is a document object with a position, the
invariant is gone.

**Deleting a wire by clicking it** *(open)*. Currently a table row. Deferred
because a single click that destroys something needs an undo or a
confirmation, and neither exists yet.

---

## Composites (done, iteration 37)

Built as analysed below, and the analysis held: **expand before scheduling**.
`composite.py` turns every instance into its contents before anything else runs,
so the scheduler, the generator, the simulator and the verifier are unchanged
and cannot be wrong about composites, because none of them knows composites
exist.

The proof is `examples/attitude-composed.json`: the same controller as
`examples/attitude.json`, written as **8 instances of 2 composites instead of
71 hand-written blocks**, generating **byte-identical Rust**. That equality is
a test, and it is the thing that makes a composite a way of *writing* the model
rather than a second model.

Two decisions worth keeping:

- **`document.blocks` is the EXPANDED graph.** The authored form lives in
  `source_blocks` and is read only when saving. The alternative -- leaving
  `blocks` as authored and calling `expand()` at each of ~28 consumers -- is
  how the last extension point ended up half-wired (iteration 32 swept for
  exactly that and still missed one). A consumer cannot forget an expansion it
  never performs.
- **An inner parameter may be an expression over the composite's own.**
  `-kd / dt` for a derivative gain, evaluated once at expansion in the same
  language as everything else. Without it, two instances can only differ by
  numbers somebody worked out by hand, and the composite stops being worth
  having.

The editor edits a composite with the *same cards* as the model, because a
composite has the same shape -- inputs, outputs, blocks, connections. Stepping
into one is a switch, not a second editor.

### Still open

- A composite instance cannot be created from the diagram, only from the
  Blocks table.
- There is no way to see, from inside a composite, which instances use it.
- Nothing warns that editing a composite changes every instance of it, which
  is both what makes it worth having and what makes it dangerous.

## The original analysis

A block graph here is **flat**. In `examples/attitude.json` the three axes are
three hand-written copies of the same PID, and the four motors are four copies
of the same mixing chain. That is 71 blocks to express maybe 20 distinct ones.

Node-RED's subflows — a named group of nodes, instantiated many times — are
the standard answer, and this is most likely the answer to the question left
open by iteration 34: *what survives another factor of five?* A production
attitude controller with mode logic, failsafes and sensor fusion is several
hundred blocks flat, and perhaps sixty composed.

It was not a small feature, and the hard parts were specific to this project.
Recorded as written, because each of these calls was made on the reasoning
below rather than after the fact:

- **Scheduling across the boundary.** The schedule is a Kahn ordering over the
  whole graph, and direct feedthrough is per-port. A composite is
  feedthrough-on-some-ports and not others depending on what is inside it, so
  either it is inlined before scheduling (simple, and the diagram shows the
  expansion) or the composite needs a computed per-port feedthrough summary.
  Inlining is almost certainly right, and it makes the composite a source
  construct rather than a runtime one — which matches how block kinds already
  work.
- **Naming in the trace.** Every signal in a trace is addressed by block id.
  Two instances of one composite need distinct ids, so instances prefix:
  `roll/err`, `pitch/err`. Checks, the scope legend and the `data-port`
  addresses all consume those names.
- **Generated Rust.** An inlined composite generates the same straight-line
  `step` it does today, which keeps the no-`dyn`, no-allocation property. A
  composite as a Rust type would be nicer to read and needs thought about
  state field naming.
- **What it is not.** Not a block *kind*. A kind's arithmetic is one
  expression (see `blockKinds` in the README); a composite is a subgraph.
  These are different things and conflating them would break the property that
  a kind can be evaluated as well as emitted.

Before it existed a realistic model was written by a script, which is exactly
the complaint that motivated iteration 36.

---

## A dependency appears only when the model needs it

`libm` is in the generated manifest when an equation calls a transcendental
and absent when it does not. `embedded-io` and `embedded-hal` are there when
the model binds to a device and absent when it does not. A model that does
neither is a crate with no dependencies at all.

This is worth stating as a rule because the tempting alternative — always
depend on the peripheral traits, they are tiny — costs the thing that makes
the generated crate worth having: it drops into somebody's build and adds
nothing they did not ask for.

The corollary is that **no vendor is ever named in a generated manifest or a
generated module**, except in the ESP32 firmware crate, which exists to be
ESP-specific. `src/hal.rs` is the one place the model meets a peripheral, and
it meets it as `embedded_io::Write` and `embedded_hal::i2c::I2c` — the traits
every HAL implements. Everything above it is arithmetic and bytes.

**Pin the minor version of a HAL.** `esp-hal = "1.1"` is a caret requirement,
so it admitted 1.2, and 1.2 moved `usb_serial_jtag` — a crate generated today
stopped building against one generated last week. Tilde requirements only. A
generated tree that does not regenerate the same way cannot be reviewed, which
is the same argument as computing the layout rather than storing it.

## External mode goes over declared channels

Monitoring and tuning a running node are carried by the model's **own
channels** — a `Timer` publishing the declared telemetry message, and a
declared inbound channel whose fields write block parameters — rather than by
a debug side-channel of the kind Simulink's External Mode and LabVIEW's
front-panel binding each invent for themselves.

What that buys:

- **One wire format.** The framing, the fixed-size little-endian layout and
  the exact saturating conversion are already specified and already tested.
  A second protocol would be a second thing to keep honest, and the two would
  disagree in precisely the cases worth watching.
- **It is not serial-specific.** A node on UDP or MQTT publishes the same
  message a board on a cable does. The distributed case is the same code.
- **The tunable surface is reviewable.** Only parameters the binding names get
  a generated setter, so what a running part will accept is a list in the
  document and it shows up in a diff.

Corollaries worth keeping:

- **A timer tick publishes unconditionally; an arriving message does not.** A
  sample is not a state change. Both paths go through one `react`, so the
  ordering rule — graph, then machine, then publish — has one copy.
- **Uptime is counted, not read.** The device accumulates a period per tick
  and so does the oracle, which is why they agree exactly. A hardware clock
  would be more accurate and would stop the model being able to predict the
  device, which is the property the whole project rests on.
- **Decode on the server.** The browser never parses a frame. Running the
  model as WebAssembly in the page did not weaken this and was not allowed to:
  `WasmPort` moves bytes into and out of linear memory and knows nothing about
  COBS or channel indices, so the framing executing in the page is the
  *generated Rust* a board would run rather than hand-written JavaScript that
  resembles it. A source-reading test enforces it, because a rule that depends
  on somebody remembering it is a rule with a shelf life.

## Interaction rules established so far

- **Click-then-click, not drag.** Arming a port and then clicking the other end.
  Escape or a background click puts a half-drawn wire down.
- **Replace, do not refuse.** An input takes one source; landing a second wire
  on it replaces the first rather than producing an error about being driven
  twice.
- **Folds may hide rows, never counts.** A card that folds says how much is
  inside it. Lists that grow without bound fold above ~16 rows; the diagram,
  the trace and the verdicts never fold, because somebody who has just opened
  a model is trying to understand it rather than edit it.
- **Evidence before parts.** The Blocks pane is diagram, trace, verdicts, then
  the tables the model is built from.

---

## The wasm payload path, and the four things it does not prove

A model can now reach a part two ways. The original one is that **the model IS
the firmware image**: a cargo build, a reset into the ROM loader, a whole image
written, about a minute per change. The second is that a **model-independent
host firmware** runs a **wasm payload** written into a flash slot on a running
board, over the same link the telemetry comes out of — no reset, no rebuild,
and in the browser no cargo anywhere.

The second is not a replacement. It trades native code for an interpreter, and
adds a loader and a container to the surface somebody has to trust. What makes
it worth having is that the payload is produced by a **Python emitter that
also runs under Pyodide**, so the browser and the server run one implementation
of the model's semantics rather than two — and byte-identity against
`sim --clock=stream` is the test that keeps it one.

The limits below are stated here because each is the kind of thing a green tick
hides, and each was found rather than anticipated.

**Renode does not model flash programming.** Its `MappedMemory` accepts a write
whatever the flash controller's lock bits say and never asserts `BSY`. So a
missing unlock, a missing erase, or a write racing the busy flag all pass in
CI and fail on a desk. Two things push back: the Rust unit tests run the loader
against a slot that **refuses writes to unerased bytes**, which catches the
missing erase; and `HARDWARE.md` step 9c asks a person to do the three things
an emulator cannot answer. Neither closes it. A green `renode` job means the
protocol, the container and the behaviour are right; it says nothing about the
programming sequence.

**Imported transcendentals are bit-identical to the oracle, not to the Rust
build.** Arithmetic-only models compile to native wasm ops and are byte-
identical to everything. A model using `sin`, `pow` or `atan2` imports it from
`env` by its libm name, and the three hosts bind three implementations: the
board `libm::sinf`, the page `Math.fround(Math.sin(x))`, wasmtime
`expr.single(math.sin(x))`. The first two agree with the oracle exactly and
with each other to within 2 ulps. `wasm_emit.imported_functions()` says which
class a given model is in, so this is a question with an answer rather than a
caveat.

**The ESP slot's safety depends on the partition table already on the part.**
espflash's default table gives `factory` the rest of the flash, which includes
the slot. The host therefore reads the partition table at boot and refuses
`BEGIN` with `E_SLOT_UNSAFE` when anything overlaps — it does not assume the
slot is free, because the cost of being wrong is overwriting the application
that is running.

**A refused deploy keeps the old model running only where the slot is not
memory-mapped.** This was planned as an unconditional property and is not one.
On the ESP32-C3 the slot sits outside the MMU's window, so the interpreter
holds a RAM copy of the module and a payload that fails its CRC leaves the
running one untouched. On the STM32F407 the slot IS in the address space and
the interpreter parses the module in place, so `BEGIN` must erase the sector
the running code is executing out of — there is one slot and no staging area,
and "keep the old one" is not a choice the host has. `wasm_host`'s `BEGIN`
says so in one line, `keep = !slot.memory_mapped()`.

What holds on both, and is the property that actually matters, is that a
payload which failed its CRC is **never run**. The magic word is written last,
after the host has checked what landed, so a slot that failed mid-deploy reads
as `empty` — a true statement — rather than as `valid` over bytes nobody
verified. A memory-mapped part therefore goes quiet after a bad deploy and can
be given a good one immediately; it does not brick and it does not lie. Buying
the stronger property back would cost a second slot, which on the F407 means
another 128 KiB sector and a bank-switching scheme, and nothing has needed it
yet.

**`stm32f407vg` entered the catalogue having run in an emulator only.** Its
`doc` string says so, `mbsys` prints that string, and a test asserts that every
STM32 in the catalogue names the substrate that answered for it. The rule that
kept the catalogue honest was "a part is listed once something has been built
and run for it"; the rule now is the same one with the substrate named, because
"ran under Renode" and "ran on a board" are different claims and collapsing
them is how a catalogue becomes a promise it cannot keep.

---

## Rules for working on the editor

**A UI test clicks.** Calling the handler through `page.evaluate` is not
testing the path a person takes. This has now caused three separate bugs to
survive a green test — a reset dance that was never dispatched (iterations 24
and 25) and port handles that were drawn, hit-testable and completely inert
(iteration 36, because `svg()` stringified `onclick` into an attribute). The
rule is not "be careful"; it is that the test drives the DOM.

**Every schema field is reachable or deferred in writing.**
`tests/test_editor_reaches_the_schema.py` walks the dataclasses and fails the
build for any field that is neither. A capability nobody can reach is not a
capability, and the register is what stops that being discovered by eye.

**A scenario is a sequence, not a setting.** A scenario could raise one
event name, every step, which is enough for a periodic control law and not
enough for any supervisor that has to be commanded. `event` is now the clock
and `raises` is the schedule. The worked example's own state machine had
never been simulated by `check` because it *could not be*, and nothing said
so until mutation testing reported that every guard in it could be inverted
unobserved.

**Ask the suite, not the check.** Every anti-vacuity rule here judges a
check in isolation -- an empty window, an anchor that never fires, a check
nothing ran, an `eventually` with no deadline. None of them can answer the
question a team actually has, which is whether the suite would notice a wrong
model. `mbsys mutate` asks it directly: change the model, re-run the checks,
and report what nothing caught.

**The equivalent-mutant problem is decidable here, and that is the whole
reason this is buildable.** In general software, a mutant that changes no
observable behaviour cannot be told from one the tests merely missed, and
each is a human adjudication -- the reason mutation testing rarely survives
contact with a real project. A trace is this model's COMPLETE observable
behaviour and the simulator is deterministic, so it is `==` on two dicts of
floats. And the two buckets are not signal and noise, they are two findings
with two different fixes: behaviour changed and nothing went red means write
a check; behaviour identical means write a scenario.

The corollary for what to mutate: **only things whose mutation a user could
act on.** Parameters, machine variable initials and guards, yes. Not
`blockKinds` bodies -- a kind is shared by every instance, so a survivor
names a kind rather than a block. Not the stimulus -- a scenario is the
question being asked, not part of the answer, and "your checks do not notice
a question nobody asked" is not a defect anybody can fix.

**A measuring instrument must not round differently from the thing it
measures.** `single()` rounded to `f32` by packing, which raises past the
range, while Rust's `as f32` saturates to an infinity. The oracle was not
modelling `f32`; it was modelling `f32` plus an exception -- a disagreement
with the generated code in the one direction this project cannot afford, and
it surfaced as a traceback the first time a mutant diverged.

**A diverged run is not evidence.** `x <= 40.0` is true of `-inf`. Without a
rule, a model that blew up reported PASS with `[-inf, 0]` printed beside it
as its evidence. Same family as the empty window and the anchor that never
fires.

**A name that refers to nothing is an error, and the namespace it should
have been checked against is whatever the runtime will actually read.**
`device.compute.inputs` maps a graph input to a field name. When a message
raises the compute, the sources were checked against that message. When a
TIMER raises it -- the ordinary shape of a sensor node -- they were checked
against nothing, because the code took the triggering message's fields and a
timer has none.

The runtime reads `retained.get(source, 0.0)`, so the right namespace is the
union of the fields of every message the device subscribes to. The code
generator knew that namespace, searched it, and raised a bare
`StopIteration` into the verification report when it came up empty. The
validator did not know it.

The reasoning was already written down, one finding away, for a port with no
source at all: *a law with an unbound input computes from a zero nobody
wrote*. A source that names nothing is the same fault spelled differently.

The corollary that keeps catching this project out: **when a rule is right,
apply it to every sibling at once.** `timers[].hz <= 0` was refused and
`baud` and `rate_hz` were not. Duplicate check, scenario, block, channel and
machine ids were refused and requirement ids were not. `compute.inputs` was
checked on one of the two ways a compute can be raised. Each of those was
written once, correctly, and left half-applied — and every gap was silent.

**Where three gates all say yes, ask which of them could have said no.** A
typo here passed `validate`, passed `check` 3/3, and would have passed the
frame comparison as well -- because a scenario drives the block graph
directly and never exercises the device binding, and because the oracle and
the firmware both read the same missing name as the same zero. Agreement
between two halves that are wrong identically is the failure `clamped_in`
already exists to catch; this is a second instance of it, and it means such
faults have to be caught by *inspection* at validate time, never by
comparison downstream.

**The generated crate is a handover, not a listing.** It is read by somebody
holding a board, and the test of it is not whether the code is good but
whether a person who has never seen this project can get it running. Given
that test, cold, the crate answered every hard question -- the framing, the
scheduling, why uptime is counted rather than read from a clock -- and none of
the easy ones: no flashing tool, no offset, the build command only as prose
inside a comment, and no warning that plain `cargo build` fails with eight
errors whose suggested fix corrupts the manifest.

Everything the handover needed was data the generator already held. So the
rule is: **a generated artifact carries what the generator knows and the
reader cannot recover.** The chip table has the target and the flash offset;
the binding has the interface, which decides which cable trap applies; the
message type has the byte offsets; the machine has the state names; and the
device oracle can simply be asked what a healthy board says, so the README's
expected output and the verification's expectation are the same computation.

Nothing in it may be typed twice. An offset written into prose is a second
thing to keep right, and it will be wrong first.

**A capability is worth what its least convenient surface makes it worth.**
The live telemetry view existed in the editor -- decode, tuning, range
tracking -- and the person who has just run `mbsys verify --port` is at a
terminal with a cable in their hand. Reaching the browser version costs them
the service extra, a server process, a secure context, a Chromium-family
browser, a `requestPort()` gesture and loading their document, to read six
numbers; and the page holds the port exclusively, so it is mutually exclusive
with the workflow they are already in. Neither is it scriptable, pipeable, or
assertable in CI. The rule: when a capability exists on one surface, the
question is not whether it is built but whether it is built where the user is
standing.

**Decode in one place.** `mbsys watch` and `/device/live` share `watched()`.
A second implementation would be a second thing to keep right, and the two
would disagree in exactly the cases worth watching.

**Show what the model knows, not what the wire carries.** A telemetry field
carrying the runtime `state` is an index. Printing `1` is printing the wire;
printing `alarm` is printing the model, and is the only reason to watch a
device through this tool rather than through a terminal emulator.

**A gate applies to everything it claims to cover.** `mbsys verify` is the
claim this project rests on -- the generated firmware and the model agree,
frame for frame -- and the suite ran it against exactly one document. The
distributed sensor node, the model that matches an actual devkit, reported
`0/19 telemetry frames match` and had done since timers existed. Nobody saw
it because nothing ran it. Every shipped document with a device binding is
inside the gate now, and a premise test fails if none of them declares a
timer, because a suite that silently stops covering the timer path is the
same defect one level up.

**A measuring instrument may have a clock the harness owns; a device may
not.** The host simulator fired its timers on `Instant::now()`, so how many
ticks landed between two arriving messages was a fact about how fast the
harness happened to run. Nothing can predict that, and comparing a model
against it is not a test.

It has two clocks now. The default is still the wall clock, because a node
that reports without being asked is what a timer is FOR and the live view
depends on it -- making the deterministic one the default broke five tests
that were right. `verify` passes `--clock=stream`, where each timer fires
once per frame delimiter; a lone zero is already an empty frame the decoder
ignores, so a clock pulse costs nothing on the wire. Which clock is running
is the caller's choice and is named at the call site.

That is a real narrowing and the report says so: *the timers fire on the
input stream, so their frames are exact and their PERIOD is not tested*. The
same rule as `NOT COMPARED -- a matrix with one row agrees with itself`. An
instrument that changes what it measures has to change what it claims.

**A model that will not RUN says so, not only one that will not load.** A
two-state machine that no scenario fires validated silently: no error, no
warning, and the failure surfaced later at `check` as *"no signal named
'state:alarm' in the trace"* -- which reads like a misspelling in the check,
the one place the fault is not. An evaluator shipped exactly that model and
came away believing a device timer drove it, having never been contradicted.
Every other dead structure here is reported (terminal states, unreachable
states, unread inputs, guardless rows, unbounded checks); the one that makes
the machine not exist at runtime was the exception. The rule: if a document
describes behaviour that nothing in it will ever cause to happen, say so at
`validate`, where a reader is looking for what is wrong.

With the corollary, learned by getting it wrong within the same hour: a
scenario is not the only thing that fires a machine. The worked example's is
driven by arriving messages on a device input and exercised by `verify`; its
scenarios test only the graph. The first draft warned about it, which would
have been precisely the failure the next rule is about.

**A warning must be true of the command the reader just ran.**
`inputs-never-handed-over` said graph outputs "stay at zero" for a machine
with no device binding. In the firmware, yes. In `check` -- the command they
had just run -- they demonstrably do not, which is how a device-free model
passes checks about its own supervisor. Believing it cost an evaluator six
commands writing `device`, `compute`, `timers` and `channels`, none of which
`check` reads. A warning that is true of a different half of the tool than
the one in front of the reader is a false warning, and it does more damage
than silence because it is acted on.

**The vocabulary knows the shape, so nothing hand-writes it.** Wrong keys
produced a sentence naming the right ones; wrong *types* produced the
loader's exception. `AttributeError: 'str' object has no attribute 'get'`
for `"machines": "BOGUS"` is a sentence about our code, and it misleads --
`.get` reads as "so it wants a mapping", so the next guess is `machines`
keyed by name, which is also wrong. The fix adds no second table: a path is
a list exactly when `SCHEMA` has an entry for its items, and an object
exactly when it has one for the path itself, so the register that keeps the
key vocabulary in step with the loaders keeps the shapes in step too. Leaf
lists remain unchecked -- a scalar where a list of names belongs is a shape
the vocabulary cannot distinguish.

**A document that cannot be loaded is still returned.** The loaders read
required keys with `raw[...]`, and for two years a missing one raised where it
stood — no path, no expectation, nothing a first-time author could act on.
Worse, the raise happened before the key check ran, so the diagnosis that would
have named the real problem was computed on the next line and never reached
(iteration 42; the fourth instance of *designed, documented, unreachable*).

The rule now: `document_from_dict` examines the keys first and never raises.
A document it cannot build comes back as a shell carrying `unreadable`,
`missing_keys` and `unknown_keys`, which `validate_document` turns into
findings like every other problem. A traceback is the one output a model-based
tool cannot ask a systems engineer to debug, because it is about our code
rather than their model.

**Rendering the model must not edit it.** The check row bound its optional
`after` dropdown to `check.after || (check.after = {})`, so opening a document
wrote a key into every check in it. Invisible for as long as nothing examined
that key, and three errors per check the moment something did. A render
function that mutates means looking at a file changes it — which the dirty
indicator, whenever it is built, would have had no way to be right about.
Bind optional sub-objects through an accessor that creates on write.

**The starter is held to the tool's own gate.** `mbsys new` prints a document
that validates clean and passes its own check, and a test runs the real CLI to
prove it after every change. A starting point the tool itself rejects teaches
the first lesson backwards. It is built from stock blocks rather than a
document-defined kind, because the shape of a *connection* is what stops
people, and it closes a loop through a `UnitDelay` because direct feedthrough
is the idea here that a straight line cannot show.

**A check must be able to fail, and the verdict must say what it did not
prove.** `checks.py` was careful about vacuity in three places -- an empty
window fails, an anchor that never fires fails, a check nothing ran is an
error -- and had a hole in the middle of them: `eventually` with no `end`
passes if the condition ever holds before the run stops. Three shipped
examples had it, including the one whose requirement says "within 100 ms".

Two halves, and the second matters more. The warning is easy; what makes the
weakness *visible* is that an `eventually` verdict now leads with **when** it
first held, and says so plainly when nothing bounded the window. A count
cannot show promptness. This is the same discipline `verify` and
`equivalence` already apply by saying what they did not establish, and the
rule is that any result which could be read as stronger than it is must
narrow itself in the same breath.

**An error names the alternatives when it has them.** `bad-field` printed
`unknown variable 'x'; known: filtered, limit, node, seq, state, uptime_ms`
and taught a first-time user the whole namespace; `unknown-signal` said only
that they were wrong, with the candidate set sitting in scope one line
away. Same tool, same class of mistake, ten minutes of somebody's evaluation.
Where a diagnostic knows the valid set, it prints it -- that diagnostic is
also the only schema documentation a user reaches at the moment they need it.

**A warning must be about something wrong.** `ERROR` means a claim in the
model is false; `WARNING` means the model is coherent but incomplete. A fact
about a design belongs in a view, not in the findings panel — see iteration 35,
where four of the five warnings on the worked example were on correct
decisions, and the information they carried already had a better home in the
transition matrix. Every shipped document validates silently, and a test keeps
it so.
