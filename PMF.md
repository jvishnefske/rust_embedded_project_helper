# Product–market fit notes

A running log of what was built, why it should move a real team, and what I
would want a real user to falsify. Kept separate from the README on purpose:
the README says what the tool does, this says what we are betting on.

## Who this is for

An embedded controls team on Simulink/Stateflow. Automotive, aerospace,
robotics, industrial. They are not shopping for features — switching costs are
enormous, their staff are trained, and their certification artefacts assume the
incumbent. **Nobody migrates a working Simulink estate.** So the realistic
wedge is a *new* project inside an existing team, or a team that has decided
their target is Rust.

## What we are betting makes them switch

1. **Models are text that survives code review.** The `.slx` merge problem is
   the complaint that comes up unprompted. Changing a guard here is a one-line
   diff. This is the strongest card and it is real today.
2. **Generated code is legible and auditable.** `no_std`, no allocation, no
   `dyn`, a transition table that is data rather than a nest of branches.
3. **The generated code is checked against the model** — by a compile oracle,
   an interpreter comparison, and on real hardware. Nobody else in this space
   leads with verification.

## What we are betting does NOT matter yet

- Feature parity. It is unreachable and chasing it loses on every axis at once.
- Continuous-time solvers. Real, but the beachhead is discrete control.
- Simulink import. Sounds essential; is probably a trap. It sets the
  expectation of parity and makes the first impression a conversion failure.

---

## Iteration 1 — one-command time-to-first-value (`mbsys demo`)

**What was wrong.** The front door showed the least interesting thing. The
README's first command ran the requirements validator and printed
`5 elements, 4 requirements`. An evaluator arriving from Simulink met a
traceability toy, not "model → verified Rust". Meanwhile the actual wedge — the
one-line reviewable diff — was never put in front of anyone.

**What was built.** `mbsys demo`: no arguments, ~15 seconds, model → validate →
generate → compile → compare, ending by telling the evaluator to change a guard
and `git diff` it. It degrades to "here is what you are missing" without a
compiler rather than failing.

**Why this over the backlog.** Hierarchical states, a node-wire canvas and more
chip targets are all worth doing, and none of them help somebody who closes the
tab in ninety seconds. Time-to-first-value gates every other improvement's
ability to be seen.

**What I want falsified by a real user.**
- Does the demo's ending — "change a guard, watch the diff" — actually land as
  the differentiator, or does it read as a party trick?
- Is `pip install -e .` already too much? Would a single downloadable binary
  change the answer? (That is the honest argument for the Rust port, and it is
  a PMF argument rather than an engineering one.)
- Does "the generated code is verified" register as valuable, or as a claim
  they assume every tool makes?

**Risk I am carrying.** The demo shows *our* example. A team's first real
question is "what does MY system look like", and the answer today involves
hand-writing JSON or using an editor with no block canvas.

---

## Iteration 2 — the zero-install path (hosted, browser-to-board)

**Direction from the user, which changes the bet.** Deployment is a web
server, and the user end is analogous to the ESPHome web installer: open a
page, plug in a board, flash it from the browser. Two consequences:

- **The Rust rewrite is off the table.** Its strongest argument was
  distribution — one binary, no runtime. If the thing is hosted, that argument
  is gone. Python is a fine web server. This closes a question that was open
  for three iterations.
- **Time-to-first-value is no longer `pip install`.** It is a URL. That is a
  far stronger opening than iteration 1 assumed, and it moves the risk from
  "will they install it" to "will it work when they arrive".

**What was wrong.** The hosted path failed in the two ways that end
evaluations, both of them silent until after a click:

1. Web Serial is gated on a secure context. A hosted instance on plain http has
   no `navigator.serial`, and the code said *"this browser has no Web Serial"* —
   blaming Chrome, which was fine. Wrong and unactionable.
2. A deployment without the right toolchain surfaced as a wall of cargo output
   from the `build-firmware` stage.

**What was built.** Capability detection at both ends, reported before the
button rather than after: the editor distinguishes insecure-context from
unsupported-browser from cancelled-chooser, and makes flashing a real board the
*primary* action when one can be reached (ESPHome's lesson: if the point is the
thing on your desk, that has to be the button). `GET /capabilities` reports what
the deployment can build, per chip, with the fix for each gap.

Writing it caught a real inconsistency: this machine advertises `esp32c6` and
`esp32h2` as supported and cannot build either. The catalogue was promising
more than the deployment delivered.

**What I want falsified by a real user.**
- Does the ESPHome comparison hold? Their installer flashes a *prebuilt* image;
  ours builds per-model, which needs a toolchain server-side and is minutes not
  seconds. Is that latency acceptable, or does it need a prebuilt-firmware path
  for the first-run case?
- Is "plug in your board" the right first action, or does an evaluator want to
  see a model run in simulation before touching hardware?
- Web Serial is Chrome/Edge/Opera only. Does that disqualify the tool for teams
  standardised on Firefox, and is the bridge an acceptable answer?

**Still unverified, and I cannot verify it here.** The browser-to-real-board
path has never run against hardware: headless Chromium cannot be driven through
a Web Serial port chooser. The flasher logic is shared with the bridge path,
which is tested, so what is untested is precisely the Web Serial transport.
That needs a person, a browser and a board.

---

## Iteration 3 — latency is the product in an installer-shaped flow

**The question.** In an ESPHome-shaped flow the experience is measured in
seconds between plugging in a board and seeing it run. So before choosing
between a block canvas and a prebuilt-firmware path, I measured what a hosted
visitor actually waits for.

**What the measurement said.** 23 seconds, on an already-warm cargo registry,
for a model the server had never seen. Almost all of it was dependency
compilation the visitor should never pay for: each document had its own target
directory, so every new model rebuilt esp-hal and its graph. That is precisely
the gap between this and an installer that ships prebuilt images.

**What was built.** One shared target directory across all models, with each
document's binaries copied out afterwards -- two documents can carry the same
crate name, so their artefacts would otherwise overwrite each other. Plus
`mbsys warm`, a deploy-time step paying the dependency build once.

    first model on a cold server   21.2s
    every model after it            2.8s, 3.0s
    after `mbsys warm` at deploy    4.1s for the first visitor

**Why this over the canvas.** A canvas helps somebody who has already decided
to model their own system. Latency is paid by everybody, including the person
deciding whether to bother.

**Found while doing it.** Per-model build directories accumulate without bound
and filled this machine's disk -- which cargo reported as a compile error
rather than as a full disk, the confusing way round.

**What I want falsified by a real user.**
- Is 3 seconds enough? ESPHome is nearer 10 *including* the flash and compiles
  nothing. If a team expects instant, the answer is a prebuilt image for the
  unmodified example and a build only once they change something.
- Does serialised building matter? One target directory means concurrent
  visitors queue. Fine for a demo instance, wrong for a shared team server, and
  I do not know which this is meant to be.
- Would they rather wait 20 seconds watching a compile log than 3 seconds
  watching nothing? A visible build is evidence something real is happening.

**Process note.** Iteration 2's documentation was lost: the script that wrote
it built the new README text and never saved the file, and the commit went
through with the code alone. Restored here. Worth recording because the failure
was silent -- the tests passed, because no test reads the README.

---

## Iteration 4 — the control law was dead code

**What I checked before choosing.** My two candidates were a block canvas and a
prebuilt-image path. Before picking, I asked what happens today to a user who
models a control law: it is generated into the firmware crate as `blocks.rs`
and **never called**. `app.rs` does not mention it. The state machine runs on
the device; the dataflow does not.

For the audience that switches from Simulink -- controls engineers -- that is
disqualifying, and it beats the canvas outright: a canvas would only let them
draw something that still would not run.

**What blocked fixing it.** Not the wiring. The oracle. Every other generated
thing in this project is checked against a Python interpretation of the same
model, and block bodies were opaque Rust strings, so a block graph could be
compiled but never predicted. Wiring blocks into the device without that would
have shipped the one part of the system nothing verifies.

**What was built.** The block catalogue now states each kind's arithmetic as an
expression in the model's own language. The same expression is rendered into
Rust and evaluated in Python, and they agree **bit-for-bit on f32 patterns**
across 30 steps of a graph with feedback, an integrator, saturation and two
divided rates. Raw Rust remains an escape hatch, and a graph using one refuses
to be evaluated rather than guessing.

A document with both a block graph and a device now says plainly that nothing
runs the graph, instead of quietly generating dead code.

**Why this over the canvas, restated.** A canvas is worth building the moment
the thing you draw does something. Until then it is a nicer way to author dead
code.

**Second-order win.** A block can now be contributed by somebody who does not
write Rust. For a catalogue meant to be extended by control engineers, that is
the difference between "a project adds a row" and "a project adds a row of
Rust" -- and it was a side effect of needing predictability, not the goal.

**What I want falsified by a real user.**
- Is the expression language rich enough for the blocks they actually need? It
  has no matrices, no lookup tables, no integer types. My guess is lookup
  tables are the first wall.
- Does "your control law is checked against the model" register as valuable, or
  do they assume every tool does it?

**Next.** Wire the graph into the device app so the control law runs on the
board, now that its behaviour can be predicted. That needs one design decision
-- how a graph gets its inputs and where its outputs go -- and I intend to
propose the minimal answer that reuses the existing device vocabulary rather
than inventing scheduling concepts.

---

## Iteration 5 — the control law now runs on the board

**Continuation, not a new pick.** Iteration 4 built the enabler; the value only
exists once the graph executes. A control engineer evaluating this needs to see
their control law run on the part, not compiled next to it.

**The binding.** `compute` says which event runs the graph and where its inputs
come from:

```json
"compute": {"on": "tick", "inputs": {"u": "rate"}}
```

Built from vocabulary the binding already had -- an event, and fields of the
message that raised it -- rather than a new scheduling concept. A control law
is a thing that runs when something arrives, and the binding already knew how
to say that. It is also narrower than the blocks-to-machine coupling question
still open with the user: nothing here lets a graph raise an event or a machine
gate a subsystem, so those designs stay available.

**Order is fixed and stated:** the graph computes from the message, then the
machine reacts, then telemetry is published. That is the only order in which a
published sample is consistent with itself, and both the generated device and
the Python oracle follow it.

**What made the test honest.** Wiring it into the worked example produced ten
matching frames with the control law's contribution reading zero throughout --
because the PI controller's error happens to be zero for that exchange. A zero
matches whether or not the graph ran, so that proves nothing. The real test
uses a gain of 2.5 where the value could not arise any other way, plus a second
test asserting it reads zero when the binding is removed. Guarding the guard,
because the first version of this test would have passed on dead code.

**Model errors reported by three call sites that each knew less.** Wiring this
up surfaced `validate_device` being called from three places without the graph,
each then reporting a missing graph or an unresolvable telemetry field that was
right there. Fixed at all three.

**What I want falsified by a real user.**
- Is one graph per device the right granularity? Real systems have several
  control laws at different rates. The single-rate-per-graph answer exists
  (blocks carry rates) but one `compute` binding does not.
- Does binding graph inputs to *message fields* match how they think? The
  alternative is binding to channels, or to machine variables, and I picked the
  one that reuses existing vocabulary rather than the one they might expect.
- Is "your control law is checked against the model, frame by frame" the thing
  that makes them trust generated code, or do they want a coverage or MISRA
  story first?

---

## Iteration 6 — you can see the control law, and what you see is the schedule

**Who this is for.** A controls engineer evaluating a Simulink replacement. In
iteration 4 I wrote that a canvas is worth building "the moment the thing you
draw does something"; iteration 5 made that true. So I checked rather than
assumed: the example document carries a six-block PI controller that compiles
into firmware and runs on the part, and the editor had no pane that showed any
of it. For the one audience whose daily artifact *is* the block diagram, being
unable to see their own control law is a hard reason to say no — nothing else
in the tool gets evaluated after that.

**Not a canvas.** Drag-and-drop wiring is the obvious read of "block editor"
and I deliberately did not build it. Blocks and connections are tables; the
diagram is generated from them. That ordering is the product argument, not a
shortcut: the model stays text that reviews as a diff, and the picture is a
view of it rather than a second source of truth that has to be kept in sync.
It is also what makes the next claim possible at all.

**The claim: the picture is the schedule.** Column position is depth in the
feedthrough chain, so left-to-right is execution order, and the ordinal in each
block is the line it occupies in the generated `step`. A block holding state
carries two — `1·7` on the integrator — because it occupies two lines. Both
come from `/schedule`, which calls the same functions the generator calls.

To keep that honest rather than merely true today, I lifted the emission order
out of `codegen` into `graph.step_order` and made the generator consume it. One
implementation, and the generated Rust is byte-identical on all three test
graphs — checked against `HEAD`, because a refactor of a generator that changes
output is not a refactor.

**The differentiator is a line style.** A wire touching a stateful block is
dashed and says which way it crosses: `integ.y → ki.u` carries *last tick's
value*; `err.y → integ.u` is *stored now, visible next tick*. That distinction
is invisible on a whiteboard and on Simulink's canvas alike, and it is where
integrator bugs live. If one thing on this pane earns a switch, it is this.

**A real bug found on the way in.** `BlockIn` had no `rate_hz`, so every
`/schedule`, `/generate` and `/compile` call silently dropped declared rates and
answered a multi-rate model as a single-rate one. Nothing errored: the schedule
was a real schedule and the Rust compiled. That is the shape of bug this whole
project exists to argue against, sitting in its own API. Fixed, with tests at
the service layer and one driven through the UI the way a person would hit it.

**What the tests caught that I did not.** Writing the diagram is easy; writing
what makes it trustworthy is where the work was.
- The first ordinal was a single number, which claimed a stateful block runs at
  one point in the step. Precisely the confusion the pane exists to remove.
- `touch()` only re-renders when asked, so typing a gain left the picture
  stale. A wrong diagram is worse than no diagram; it now repaints on every
  edit without taking the caret out of the field being typed into.
- A geometric test that walks every wire and fails if it passes through a block
  it does not connect found two crossings I had not seen, including one hidden
  behind a plausible-looking curve. Non-adjacent wires now route under the
  diagram.
- Visiting the tab wrote an empty `blocks` section into documents that had
  none — a change nobody made, turning up in the next `git diff`, in a tool
  whose pitch is that the model is reviewable text.

**What I want falsified by a real user.**
- Is "the diagram is a view, the tables are the model" acceptable, or does
  read-only wiring read as unfinished no matter how good the picture is? This
  is the iteration's real bet and I would want it tested before building a
  canvas on top.
- Does the two-ordinal notation (`1·7`) land, or does it need spelling out on
  the diagram rather than in the schedule listing beside it?
- Is auto-layout welcome or resented? Simulink users arrange diagrams by hand
  and read meaning into position. Deriving position from the schedule is more
  informative and takes that control away.
- Would they reach for the diagram in review — the "what changed in this PR"
  moment — or only while authoring? If it is review, the next thing is
  rendering the diagram for a document at a given commit, without the editor.

---

## Iteration 7 — a scope, and the reason to believe it

**Who this is for.** The same controls engineer. Iteration 6 let them *see*
their control law; this one lets them *run* it. Edit, run, look, tune is the
loop they actually work in — it is most of what Simulink is for — and until
now the only way to find out whether a control law did anything sensible was
to flash a part. That is a long way round for "is the sign right", and it is
the single biggest thing standing between opening the page and getting value
out of it.

**The pick was not "add simulation".** `BlockRun` already existed, buried as
the oracle that hardware output is checked against. The change is exposing it:
`/simulate`, `mbsys simulate`, and a plot. What that buys is a claim no
Simulink replacement can usually make — the scope and the firmware are the
same arithmetic, at `f32`, in the same schedule order, not two implementations
that agree approximately. "The model and the generated code disagree" is a
sentence embedded engineers say about the tools they have; being immune to it
by construction is worth more than any number of block types.

**The stimulus is part of the model**, written in the same expression language
as the equations with `t` in scope. So it is checked the way an equation is,
it reads the same in a document as in the browser, and `mbsys simulate` with
no flags reproduces the author's plot. A stimulus that lived only in a browser
would make every trace something somebody saw once, which is not something CI
can check. Full-precision CSV for the same reason: a rounded column hides a
bit-level regression in the diff meant to catch it.

**The test that nearly proved nothing.** The bit-exactness test compares the
trace against the compiled crate over 300 steps. My first version drove it
with a unit step — and the controller *saturates at 1.0 for most of that run*,
where `f32` and `f64` accumulation agree exactly. It passed, and it would have
passed with the precision handling removed entirely. The stimulus is now a
small unsaturated step where 268 of 300 samples genuinely differ between the
two precisions, plus a second test that fails if the stimulus ever goes inert
again. Third iteration running where the first green test was worthless; I now
assume it is until shown otherwise.

**A wrong assertion that taught me something about the plot.** I asserted that
editing the stimulus changes the drawn path. It does not: the model is linear
and unsaturated, so doubling the input doubles every signal, and against an
auto-scaled axis the curve is pixel for pixel identical — only the labels
move. The test now asserts on the axis, with a second case using a sine so a
*shape* change is checked too. Worth knowing as a UX fact, not just a test fix.

**Interruption.** The shell died mid-iteration and stayed dead for ~20
minutes. I stopped rather than write the plotting UI blind, which was right:
the four bugs in iteration 6 were all found by tests, not by looking. My
guess at the cause (a full disk, which has bitten this project twice) was
wrong — 40 GB free.

**What I want falsified by a real user.**
- Is a step response against a numeric axis enough, or is the first question
  always "overshoot, rise time, settling time"? Those are cheap to compute and
  I deliberately did not guess.
- Does bit-exactness-with-the-firmware register as remarkable, or as table
  stakes they assume every tool has? The whole pitch rests on it landing.
- Is a stimulus-in-the-document welcome, or does it read as test data
  contaminating the model? The alternative is a sibling scenario file.
- Would they want the trace to become an assertion — "sat must settle within
  2% by t=1.0" — so CI fails on a regression rather than printing numbers at
  it? That is the obvious next step and I would rather hear them ask for it.

---

## Iteration 8 — the half of the pitch that was missing

**What I found by looking instead of guessing.** I had floated "turn traces
into assertions" at the end of iteration 7, and rather than build my own
suggestion I went looking at what the repo already had. The requirements core
-- `model.py`, `requirements.py`, `validate.py`, a `VERIFIES` trace kind, the
thing the project is named after -- is **completely disconnected** from the
half that gets built and flashed. Two worlds, joined by nothing. Nothing has
ever verified anything.

That reframed the pick. An assertion over a trace *is* a verification case, so
one change closes both gaps at once.

**Why this is the highest-value thing left.** Every claim this project makes
is of the form "the code matches the model": generated Rust matches, the image
matches, the device's frames match. That is a strong and unusual claim and it
is only half a pitch, because it says nothing about whether the model is right.
The team that pays for Simulink *and* Simulink Test *and* Design Verifier is
buying requirement-to-evidence, not code generation. Until now this tool could
not compete for that budget at all -- and the gap was not a missing feature so
much as a missing question.

**The design is deliberately small.** A check is an expression in the language
that already exists, over one signal, with `x` and `t` in scope, holding at
every sample in a window. No new notation, no temporal logic, no scenario
format. It reads the same in a document as in the browser, and its whole
output is an exit code.

**The finding that mattered most.** I built the gate, then broke the model the
way a person would -- raised the `Saturate` bound while "tuning" -- and **the
gate did not catch it**. The check was correct; the example's stimulus only
drove the command to 0.065, so a limit of 1 was never approached. A requirement
verified by a run that never exercises it is theatre, and users will write
exactly this. Two responses: the example's stimulus now genuinely reaches the
limit, and *every passing check reports the range its signal covered*, so the
useless case is visible rather than implicit. That second part is the bit I
would not have thought of without breaking it first.

**Two more lies refused**, both found by writing the tests: a window catching
no samples now fails rather than passing vacuously, and window membership has
half a step of grace because `0.3` is not the float the run produced at that
step.

**And one about the UI itself.** The card marked failures with a class that had
no stylesheet rule behind it. "NOT MET" rendered in the body colour, and every
test passed, because they all asserted the element *existed*. Asserting an
element exists is not asserting a person can see it -- there is now a test that
compares computed colours.

**What I want falsified by a real user.**
- Is "must hold at every sample" enough, or is the first real requirement they
  write something this cannot say -- "settles within 200 ms of the step", "no
  more than 5% overshoot", "monotonic while rising"? Those need a notion of
  events and windows relative to them, and I would rather see which one they
  reach for than guess.
- Does reporting the exercised range actually stop the theatre, or do they need
  the tool to refuse a check the stimulus never approaches?
- Is one stimulus per model the limit? Requirements usually need several
  scenarios, and today there is one. This is the most likely thing to break
  first in real use.
- **Open, and a decision I should not make alone:** the standalone MBSE
  requirement format (`mbse`, `io.py`, `RequirementSet`, with REFINES and
  SATISFIES traces) and these in-document requirements are now two ways to say
  the same word. They should probably become one, and which direction that goes
  is an architecture decision with a real migration cost.

---

## Iteration 9 — one scenario is not verification

**Measured before picking, and half my guess was wrong.** I had ended
iteration 8 worried that "must hold at every sample" could not express the
requirements people actually write. I checked: overshoot, rise time and
settling are all expressible today with a window and a literal. That is not
the gap.

The real one was the other thing I flagged: **every check in a document was
verified against exactly one run.** I had built requirement verification that
could only ever run a single test case, which is a demo of verification, not
verification.

**The case that justifies it.** Raise *only* the lower saturation bound —
`lo` from `-1` to `-100`, an asymmetric typo nobody notices — and against the
single positive step this shipped with an hour ago, **every check still
passes**. It is completely invisible. With three scenarios it fails
immediately, in `step-down`, naming the sample. That is the whole argument,
and it is now a test.

It also retroactively explains the range reporting added last iteration: the
`step-down` line reads `sat ranged [-1, 0]`, and the half of a symmetric limit
that a single positive step never touches is now visible as covered.

**A stimulus now lives in a scenario and nowhere else.** It used to sit on the
graph, and I could have left it there as the scope's "working" stimulus with
scenarios beside it. That would have been easier and wrong: a scope playing
with one signal while the checks run against another is how a plot and a
verdict come to disagree, and the disagreement is invisible from both sides.
Documents written before scenarios keep working — their stimulus is read as a
scenario named `default`.

**Two new ways to be vacuous, both refused.** A check naming only scenarios
the document lacks is an ERROR, not a skip, because a check nothing runs looks
exactly like a check that passed. A scenario no check applies to is a warning
for the same reason in reverse.

**And a distinction I got wrong first.** Those rules initially fired when
somebody ran `--scenario step-down`, reporting the deliberately-excluded check
as unrunnable and failing the build. Narrowing a run is a choice; a check that
names a scenario nobody defined is a mistake. `verify` now takes the document's
full scenario set separately from the ones being run, so it can tell them
apart.

**What I want falsified by a real user.**
- Is a scenario a stimulus, or is it a stimulus *plus expected outputs*? I
  built the first. Teams coming from Simulink Test may expect the second, and
  that is a different shape.
- Do they want scenarios to share a base — "same as `step-up` but at 10 Hz" —
  or is copy-paste honest enough at this size?
- Three scenarios per requirement is still somebody choosing three inputs. The
  real question behind all of this is coverage, and nothing here measures it.
  I would want to hear whether "which requirements were exercised, and how
  hard" is the next thing they ask for, before I build a sweep or a fuzzer.
- Still open from iteration 8, still not mine to decide: the standalone MBSE
  requirement format and these in-document requirements are two ways to say
  the same word, and unifying them is an architecture call with migration cost.

---

## Iteration 10 — the two halves of a model can finally see each other

**Looked for breadth, found a seam.** Nine iterations had gone deep on
verification, so I went looking at the model's own expressiveness instead.
`Port` carries a `ty` field that codegen ignores — every signal is `f32` —
which looked like the pick. But checking one level further up found something
worse: the block graph computes a value, stores it on the device, publishes it
in telemetry, and **the state machine cannot read it**.

So a control law and the supervisor deciding what mode the system is in ran on
the same part, blind to each other. The worked example's `fault` state was
reachable only by being *told* `overcurrent` from outside. "If the commanded
current stays against its limit, that is a jam" was unmodellable.

That is not a missing feature, it is the two halves of the product not
composing. Simulink and Stateflow are worth what they are worth *because* they
compose; a tool with a block editor and a state machine editor that cannot
refer to one another is two tools sharing a menu bar.

**This touches a decision I flagged as the user's** — the time↔event interface,
where I listed three shapes (blocks raising events, machine state as a signal,
machine gating a subsystem). I built a fourth that is smaller than all three:
the machine *reads* graph outputs. It adds no scheduling concept, because the
order was fixed when a graph first ran on a part — graph, then machine, then
telemetry — so the only question was whether the machine may look. It
forecloses none of the three. I have reported it rather than treated it as
settled.

**Read, never written.** An action assigning to an input is refused, because it
would overwrite the value the graph computed this same tick and every later
read would be the machine's own number instead of the model's — a divergence
with nothing to notice it. The Python oracle enforces this structurally rather
than by rule: reads see `variables + inputs`, writes land only in `variables`,
so the interpreter cannot express the bug.

**The trap, for the third time in six iterations.** I wired the example's new
fault rule up, ran the full chain against the virtual device, and got 10/10
frames matching. Then I checked whether the rule had *fired*: the generated
exchange sends `open == rate` on every tick, so the error — and the command —
is exactly **zero** throughout. Every frame matches whether or not the
hand-over happens at all. The same all-zeros shape as iteration 5, from the
same script. The real test drives the model somewhere that script never goes
(setpoint 1, measurement 0.25, four ticks) and asserts both that it faults and
that it does *not* fault when the law stays inside its limit.

I now treat a green end-to-end result as unexamined until I have found the
sample that would have been different.

**And a compiled check**, because a generated `pub command` the table never
consulted would pass every string test: a real crate, `m.command = 1.0`,
dispatch, assert the state changed.

**What I want falsified by a real user.**
- Is reading enough, or is the first thing they reach for the other direction
  — a machine state gating part of the graph? That is the shape I deliberately
  did not build.
- Does one machine reading one graph match how they think, or do they expect
  several supervisors over several control laws? Today the device binds one of
  each.
- Is `f32` everywhere the next real blocker? A relay is a bool and a counter is
  an integer, and channels are already typed while blocks are not. I left this
  because the seam mattered more, not because it is fine.

---

## Iteration 11 — became the user, and the tool broke in the first hour

**I stopped guessing and built a second model.** I had flagged `f32`-everywhere
as the next blocker, so I measured it first: a `u32` past 2^24 does lose
precision at the device boundary, but the Python oracle rounds bare variables
to `f32` too, so the model and the device still agree. Silent truncation, not a
divergence — narrower than I had assumed, and not obviously the biggest thing.

So instead of picking a feature I did the honest test: wrote a thermostat from
scratch, using only the vocabulary the editor offers, as an outsider would.
Every worked example, generated crate and end-to-end run in ten iterations had
been the same hatch document, and a tool fitted to one model fails in a way
where every test still passes.

**It broke in about ten minutes**, and on something I shipped three iterations
ago. A machine input names the graph's declared output (`filtered`). A check
watching the same signal had to name `err` — the block that happened to feed
it — because the model's declared outputs did not appear in a trace **at all**.
Two names for one thing, and the one the author wrote down was the one that
did not work.

The confusion is not the cost. The cost is that a requirement written against a
block id keeps passing after the output is rewired to come from somewhere else:
still watching the old block, still green. I rewired the hatch's `command` to
come from the unsaturated sum instead of the limiter — precisely the mistake an
actuator-range requirement exists to catch — and confirmed the old naming could
not see it and the new one does. A block sharing a name with an output is now
refused outright, because every mention of it would be ambiguous.

The scope defaults to the model's interface now too, rather than to whichever
blocks happen to terminate it.

**What the exercise found that I have not fixed.**
- **Checks cannot say anything about states.** "The heater never chatters" is a
  statement about a state machine, and checks run only over block-graph traces.
  The thermostat's requirements are written about its conditioned error
  instead: honest, and not the requirement anyone would have wanted. This is
  now the most obvious hole in the verification story.
- **No units.** My first thermostat compared an error signal near zero against
  an absolute 20 °C. It validated with zero findings and latched on
  permanently. Nothing in the tool could have caught it, and a units-carrying
  signal type would have.
- The `f32` boundary still truncates a large `u32` silently. Consistent between
  model and device, so nothing is *wrong* — but nothing says so either.

**Kept.** `examples/thermostat.json` ships, with a test asserting it is not a
copy of the hatch and that its hysteresis is actually reachable — a supervisor
that never switched state would have passed everything else.

**What I want falsified by a real user.**
- Would they reach for a state check first, or a signal check? I have built
  only the second, and my own second model wanted the first.
- Does "a check names the interface, blocks are for reaching inside" match how
  they think about requirements, or do they expect to point at anything?
- Two models is still two models I wrote. The next real evidence has to come
  from someone modelling a system I have not seen.

---

## Iteration 12 — a requirement can finally be about a state

**The pick came from last iteration's dogfood, not from a guess.** Writing a
second model found that "the heater never chatters" — the thermostat's actual
reason for existing — could not be stated. A scenario ran only the block graph,
so a requirement about what mode the system is in had nothing to attach to, and
I had to write the thermostat's requirements about its conditioned error
instead. Honest, and not the requirement anyone would have wanted.

**The underlying problem was two run concepts.** `run_scenario` drove the graph
alone; `DeviceRun` drove graph *and* machine together and was used only for
hardware verification. Verification ran on the weaker one. Naming an `event`
on a scenario now runs the supervisor alongside the graph, in the same order
the firmware uses — graph, hand-over, dispatch — and the trace carries
`state:<name>` per state plus the machine's variables.

**Why this and not signal types.** A team evaluating a Stateflow replacement is
buying the supervisor. Every requirement they care about is phrased in modes:
never in fault while armed, no chatter, always reaches ready within 200 ms.
Being able to check numbers but not modes means the verification story covers
the half they think of as the easy half. `f32`-everywhere is still real, but it
makes models ugly; this made half of them unverifiable.

**Exercised, not assumed.** A third scenario dithers the reading inside the
deadband, because "never chatters" is a claim about noise and both existing
ramps are monotonic — under them the supervisor switches exactly once whatever
the deadband is, so they could not tell a working deadband from a missing one.
Setting the deadband to zero, the classic chattering bug, now fails at t=0.1
with exit 1. And a separate test asserts the supervisor *does* switch in the
ramp scenarios, because a machine that never left its initial state would
satisfy any check written about that state.

**Kept small.** A scenario with no `event` runs only the graph, exactly as
before. A machine variable sharing a name with a graph signal is refused rather
than resolved by iteration order.

**What I want falsified by a real user.**
- `state:heating` with `x == 0.0` works but reads like a workaround. Would they
  rather write `"state": "heating", "never": true`? I chose the encoding that
  needed no new expression syntax; I am not sure it is the one they would.
- Requirements about *transitions* and timing — "reaches ready within 200 ms of
  arm" — are still not expressible. That needs a notion of when an event
  happened, and it is the obvious next request.
- One machine per document is still assumed: a scenario runs the machine the
  device binds, or the only one there is. A document with several supervisors
  and no device gets nothing rather than a guess, which is right but unhelpful.

---

## Iteration 13 — the differentiator did not survive a real-sized model

**Measured instead of continuing the thread.** Twelve iterations had gone deep
on verification and I could feel the pull to keep going — timing requirements
were the obvious next thing. Instead I asked what I had never tested: **does
any of this work on a model of realistic size?** Every model in the project is
eight blocks or fewer, and a tool that falls over at fifty is a demo whose
small tests all pass.

**The backend was fine** — 71 blocks scheduled in 0.1 ms, generated in 0.5 ms,
200 simulated steps in 96 ms. So the answer was not performance.

**The diagram was not.** The thing I built in iteration 6 as *the*
differentiator produced a 2678 × 1636 canvas that shoved the rest of the page
off the bottom, with a dense unreadable bundle of long dashed wires down the
middle. Not slow. Unusable.

The cause was a rule I had been pleased with. Stateful blocks were pinned to
column 0, on the true and elegant grounds that their output is last tick's
value and therefore depends on nothing. On an eight-block PI controller with
one integrator that reads as insight. On twelve parallel chains with an
integrator half way down each, it drags all twelve against the left edge and
routes every one of their feeds backwards across the entire diagram.

Column now means how far down the chain a block sits; the ordinals and the
dashed wires carry the timing, which is where that information belongs. A wire
running backwards now means what it should — a loop closing — and on this
model there are none. Canvas height 1636 → 844, and the container is capped
and scrolls.

**The lesson is about the shape of the mistake, not the fix.** It was not a bug
and no test could have caught it, because every test was written against a
model small enough for the rule to look good. Elegance that only holds at
demo scale is the most expensive kind, since it survives review.

**Kept.** A seventy-block model is now in the suite, checked for the same
properties as the small one: nothing drawn outside the canvas, no wire crossing
a block it does not touch, stateful blocks in their place, and a bounded
on-page height. Reverting the layout rule fails it, which I checked.

**What I want falsified by a real user.**
- What is a real model? Seventy blocks is my guess at "mid-size". If teams
  arrive with five hundred, none of this layout survives and the answer is
  subsystems — hierarchy in the graph, which does not exist.
- Twelve chains into one mixer still produces a fan of wires on the right that
  no layout rule will fix. Do they expect bus/mux blocks for that, the way
  Simulink has them?
- Eighty-five legend entries in the scope is a lot. It defaults to the model
  interface, which is right, but discovery of the internals is now a scroll.

---

## Iteration 14 — the model was text you could review, except when it wasn't

**Measured the claim rather than a feature.** Iteration 13's habit held: pick
something never tested and go look. This project's pitch against a binary
modelling tool is that the model is text you review in a diff. Nothing had ever
checked that.

**Opening the worked example in the editor and saving it — changing nothing —
rewrote eight lines.** A browser has one number type, so a value that left
Python holding `0.0` comes back holding `0`. A team alternating between the
editor and `mbsys` got that churn on every switch, and a file that changes
because it was *opened* is the worst kind of diff noise: it trains people to
stop reading the diff, which is the whole product.

Then measuring the fix found a second, larger one. The editor now asks the
server for the bytes rather than serialising — one implementation, nothing to
drift — and the round trip got **worse**, 354 lines. The canonical writer and
the shipped file disagreed: the writer emitted every field explicitly,
`"guard": null, "actions": [], "internal": false` on every transition, while
the example had been written by hand.

So the fix was three things, and only the first was the one I set out to do:
serialise on the server; omit fields at their default, the way `check_to_dict`
and `scenario_to_dict` already did; and coerce block parameters to float on the
way in, because they are declared `dict[str, float]` and were passed through
uncoerced. Then the shipped documents were regenerated so a file, `mbsys` and
the editor all agree byte for byte.

**Why this over a feature.** Every iteration since the fifth has been adding
things a team could evaluate. This is about whether they can *live with* it.
Diff noise is not a bug anyone reports — it is a reason a tool feels
untrustworthy that nobody articulates, and it compounds daily. It also costs
almost nothing to hold once pinned: reading and writing a document is now a
fixed point, and a one-gain edit is a two-line diff, both asserted.

**What I want falsified by a real user.**
- Is JSON the right text at all? It reviews acceptably and diffs cleanly now,
  but nobody enjoys reading it. A team might want the model in something
  line-oriented, and that is a format decision with real migration cost.
- Omitting defaults makes documents shorter and diffs smaller, but a reader
  cannot see what a field's default *is* without the docs. That trade may be
  wrong for a safety audience.
- The editor now needs the server to save. That is fine for a hosted tool and
  wrong for a local one, and which this is remains an open question.

---

## Iteration 15 — the other half, at the size that matters

**Same method as the last two, applied to the half I had not measured.**
Iteration 13 took the block diagram to seventy blocks and found it unusable.
The state machine has a (state × event) matrix and every model here is four
states by four events. So: twenty states, ten events, sixty-seven transitions
— the size a real supervisor reaches.

The backend was fine again: validated in 1.4 ms, generated in 2.2 ms. **The
report was not.** Fifty-two findings, of which thirty-three were the same
sentence about guarded rows repeated per cell — and underneath them, nine
unreachable states, which are real bugs and the only reason to have looked.
`mbsys validate` printed fifty-four lines; the editor printed fifty-two rows.

**This is the same failure as iteration 14's diff noise, in a different
place.** Nobody files a bug saying "your warnings are too repetitive". They
just stop reading the panel, and then the tool's best feature — that it tells
you what is wrong before you build — is switched off in the reader's head. It
compounds: the more real the model, the less the report is read.

**The data was right; the presentation was not.** One finding per subject is
correct — you need to know which cells — and a machine-readable list should
stay one line per place. So `group_findings` groups by code for reading only,
and both front ends render the server's grouping rather than each having its
own. Fifty-two findings, nineteen lines, three rows. A code whose message
differs per subject is not collapsed, because which event is ignored where is
the part worth reading.

**What I deliberately did not do.** Rank the groups. Ordering by rarity would
put the interesting ones on top and is a heuristic that would sometimes lie;
once each code is one row instead of thirty-three, nothing is buried and no
ranking is needed. Severity order was already there and is enough.

**What I want falsified by a real user.**
- Nine unreachable states in my generated machine may be an artifact of how I
  generated it rather than something a real model has. If real supervisors
  are mostly reachable, `unreachable-state` matters less than I assumed and
  something else is the finding that should surface first.
- Is `no-default-row` worth reporting at all at this scale? Thirty-three
  guarded cells might be a deliberate style rather than thirty-three
  oversights, in which case the warning is wrong rather than merely noisy.
- Three iterations in a row have found the tool degrading at real size. That
  is a pattern, and the next thing I would want is a real model from someone
  else to point it at rather than another one of mine.

---

## Iteration 16 — a window pinned to the clock is a requirement about nothing

**Measured the thing I had flagged twice.** Timing requirements — "within
200 ms of arm" — were the obvious next request, and I had twice written them
down instead of building them. First I checked whether absolute-time windows
were merely inconvenient or actually unsound.

They are unsound, and in the project's own worst way. The thermostat's
`start: 0.85` was chosen because the supervisor switched at 0.80. Start the
room one degree warmer and **the heater never turns on** — and the whole
document still passes, because "from 0.85 s, not heating" is true of a run
where nothing the requirement is about ever happened. Green, and verified
nothing. That is the fourth member of a family this project already refuses
three times over: an empty window, a check nothing runs, a limit nothing
approaches.

**Two things were needed, and I only saw the first.** An `after` anchor makes
a window start when a condition first holds, with `start`/`end` as offsets;
an anchor that never happens fails rather than passing. I built that, rewrote
the thermostat's checks around it, and the warmer-room stimulus **still
passed** — correctly. "After the error rises past the deadband the heater is
off" is *true* when it never turned on. Anchoring fixes retiming; it cannot
say the run must reach the situation at all.

That needed the other half: `mode: "eventually"`, at least one sample rather
than all of them. Written as a requirement in its own right — "the heater
turns on whenever the room is more than a deadband below the setpoint" — it is
what actually catches the warmer room. It is also exactly the quantifier
"reaches ready within 200 ms" needs, which is the request I had been recording.

**What that says about the method.** I have three times now built the fix I
predicted and found it did not catch the case I built it for. Each time the
check was to *re-run the original failure against the fix*, not to reason
about whether it should work. That step is cheap and I would not have found
either gap without it.

**What I want falsified by a real user.**
- Is an anchor on a *level* enough, or do they need edges — "when heating goes
  from on to off"? My first attempt at the thermostat wanted an edge and I
  reached for a level plus a second check instead. That worked and may not
  generalise.
- `always` and `eventually` are the two quantifiers I am confident about.
  "Within 200 ms and then stays" needs both at once, and today that is two
  checks against one requirement, which is honest but wordy.
- Nothing here bounds *how long* the anchoring event may take to arrive. A run
  where it happens at the very last sample passes with one sample checked.
  That is defensible and it is also the next place this family of bug will
  turn up.

---

## Iteration 17 — the biggest reason to say no was not true

**Started by measuring what a model costs.** Every embedded engineer asks how
big the generated code is, and this project had never answered. Adding sixty
blocks to the worked example grew the flashed image by **320 bytes**, 77,872
to 78,192 — essentially all of a 76 KB image is esp-hal and the bootloader,
and the model is a few bytes per block. Reassuring, and marketing rather than
a gap.

**The measurement that mattered was the next one.** The largest remaining
reason to say no is that this only targets ESP32 — a team on STM32 or nRF
cannot use it. Except the generated crate imports nothing but `libm`. The
ESP-specific half is the flasher, the image format and the browser page: the
convenience that gets bytes onto a board, not the code that runs on it.

So the reason to say no was **already false**, and had been for a long time.
It was true by construction, never checked, and never claimed — which for a
prospective user is the same as not being true at all. Everything visible
about the project says ESP32.

**Made it provable rather than plausible.** Both worked examples now build for
`thumbv6m-none-eabi` in the test suite — ARM Cortex-M0, no FPU, no atomics,
about as unlike an Xtensa or RISC-V ESP part as embedded gets. And because
building is not the same as being usable, a third-party consumer module
compiles against the generated API: step the control law, hand the output to
the supervisor, dispatch, encode a message. If any of that had needed the
firmware crate around it, it would not compile. It did not, first try — my
mistake in writing it was guessing a struct name, not a missing capability.

**And made it say so.** Each generated crate now carries a `README.md`
explaining what it needs, that it builds for any `no_std` target, and that the
ESP32 firmware is one caller rather than a layer underneath. The artifact a
team receives may be the only thing they read.

**The lesson.** Three iterations found things that were broken at scale. This
one found something that worked and was invisible, which is a different
failure and cheaper to fix — but only findable by asking "is the thing I
believe about my own project actually checked anywhere?"

**What I want falsified by a real user.**
- Is "generate a crate and wire it into your build" acceptable, or do they
  expect a HAL integration — a `cargo` template per family, embassy or RTIC
  bindings? What I have proven is that nothing stops them; not that it is
  pleasant.
- Nothing generates the *glue*: a timer that calls `step`, a UART that feeds
  `decode`. On ESP32 that is generated; everywhere else it is theirs to write.
  That gap may be the real one and this iteration only makes it visible.
- Would a team on another part even find this? The whole front page is a
  browser flashing an ESP32, and that is a positioning decision I should not
  make alone.

---

## Iteration 18 — the glue was written and unreachable

**Closed the gap iteration 17 opened.** Proving the model builds for Cortex-M0
made a different hole visible: nothing generated the *loop*. The model is
arithmetic and a jump table; something still has to decode a frame, work out
which events it raises, run the graph, dispatch and publish. On ESP32 that is
generated. Everywhere else it was theirs to write — from an example they could
not build.

**Measuring first showed it was already written.** Of the ESP32 firmware
crate, only `src/bin/firmware.rs` (65 lines) and the two manifests mention a
chip. `app.rs` — 116 lines, the whole loop — has zero ESP references, and the
host simulator binary already proved a non-ESP `Sink` works. The piece a team
most needed existed, was portable, and was reachable only through a generator
that also handed them esp-hal.

That is the same shape as iteration 17: not broken, not missing, just not
offered. Twice in a row the blocker turned out to be positioning of something
already built, which makes me suspect the remaining gaps are less about
capability than about what the tool admits it can do.

**Now `mbsys generate` emits it**, when the document says how the model meets
a wire. What is left for a team is one `Sink`, and the suite compiles exactly
that shape for Cortex-M0 — a `Uart` struct, an `App`, `push(byte, &mut uart)`
from their interrupt. The API is byte-at-a-time, which is what a UART hands
you; I guessed a chunked `feed` when writing the test and the compiler
corrected me, which is the sort of thing only building a consumer finds.

A document with no device binding gets exactly what it got before, since a
feature that rewrites models which do not use it is not a feature.

**What I want falsified by a real user.**
- Is `push(byte, sink)` the right shape, or do they arrive with a DMA buffer
  and want `feed(&[u8])`? I declined to add it on speculation; a loop is one
  line, and I would rather hear the ask.
- The `Sink` is output only. Nothing models a *timer* — on ESP32 the tick
  comes from a message, and a team wanting a periodic control law has to
  invent their own cadence. That is the next honest gap and this iteration
  makes it visible rather than closing it.
- Two iterations running have found the answer was "it already does that, and
  never said so". If a third does, the problem is not the tool.

---

## Iteration 19 — the prediction was wrong, which is why it was worth making

**I predicted this would be a third "it already does that".** Two iterations
running had found the blocker was positioning of something already built, and
I wrote that if a third came out the same way the problem was not the tool.
It did not. The gap I had flagged — nothing models a timer — is a real
capability gap, and finding that out took one measurement.

`App` had exactly one way in: `push(byte, sink)`. Everything a device did
arrived as bytes. The worked example's "tick" is a *message* with a non-zero
field, which works because a test harness sends those messages and cannot
express the ordinary shape of embedded control: a law that runs on a period
whether or not anything arrived. A block could already declare `rate_hz` and
the generated schedule already divided down from a base clock — and nothing
connected either to anything that ran.

**A device can now say an event is raised by time.** `timers: [{event, hz}]`
generates `on_<event>(sink)` and a `<EVENT>_HZ` constant, so the period a
caller must honour comes from the model rather than from a comment. The suite
compiles a Cortex-M0 firmware whose control law is driven purely by a timer
interrupt.

**The part I would have got wrong by reasoning.** A timer has no message
behind it, so a timed control law has nothing to read its inputs from. The
answer is what a real device does: retain the last sample that arrived and run
the law on the freshest one there is. I only saw that when generating the code
made the missing operand obvious — and it is generated only when a timer needs
it, so models without one are byte-for-byte unchanged.

**Where it says no.** An event raised by both a timer and a message warns: it
then runs at the period plus whatever arrives, which is rarely meant. The
worked example trips exactly that if you add a timer to its `tick`, which is
how I found the rule was worth having.

**What I want falsified by a real user.**
- Is `hz` on the binding the right home? It is a property of the deployment,
  not the arithmetic, which is why it is here and not on the graph -- but a
  team may expect the graph's `rate_hz` to *drive* it rather than sit beside
  it. Today nothing checks the two agree, and that is the obvious next
  vacuity.
- Retaining the last sample is a choice with a failure mode: a stale sample
  looks exactly like a fresh one. Real systems age them out. Nothing here
  does, and a control law running on a sensor that stopped reporting is a
  worse bug than most this project refuses.
- One timer per event, no jitter, no deadline. Whether that is enough depends
  on how hard their real-time requirements are, and I have no evidence.

---

## Iteration 20 — the plot and the board disagreed about how long a second is

**Took the sharper of the two limits I recorded last time.** Nothing checked
that a device timer's rate agreed with the graph's base clock. Measuring it
found worse than a missing check: a genuine model/device divergence, in the
one place this project claims to be immune.

The scope's dt came from the graph's block rates. The board's period comes
from the timer. A graph divided from 100 Hz, invoked by a 20 Hz timer, runs
the plot five times faster than the part — and the commoner case is worse,
because a graph that declares **no** rates defaults the scope to 100 Hz
regardless of what the device does. Every settling time, every integrator
rate, every anchored timing check from iteration 16 was wrong by the same
factor. Silently, because both halves stay internally consistent and only the
axis moves.

**Two fixes, and the second is the one that matters.** A contradiction is now
an error — one of the two is wrong and nothing downstream can tell which. But
a check alone would have left the commoner case untouched, since a graph with
no rates contradicts nothing. So the deployment's period now *drives* the
trace: a scenario without its own `dt` takes it from the device. The plot is
right by construction rather than by the author remembering to set a number.

A scenario that states `dt` keeps it, because somebody wrote that down on
purpose.

**Why this over the other limit.** The stale-sample problem I also recorded is
real, but it is a runtime hazard a user can model — a timeout is a state
machine with a timer, and timers now exist. This one could not be modelled
around, because it made the tool's own instrument lie.

**What I want falsified by a real user.**
- Is a timer's `hz` the right source of truth, or would they expect the
  graph's `rate_hz` to *be* the clock and the device to inherit it? I chose
  the deployment because only it states a duration; a team may find that
  backwards.
- Nothing yet relates a scenario's `steps` to real time. "Run for two seconds"
  is what someone means, and today they compute step counts by hand — which is
  the same class of arithmetic-by-hand that produced this bug.
- Still open from last time: a retained sample never goes stale, and a control
  law running on a sensor that stopped reporting is a worse bug than most this
  project refuses.

---

## Iteration 21 — the page led with the least interesting thing it does

**Looked at the product surface instead of the code.** Eighteen iterations of
features had landed since anyone last opened the hosted page as a stranger, so
I did. A first visit lands on **Equations**: an expression editor, a function
palette, a parse tree.

That is the least differentiating thing in the whole project. Every calculator
has expressions. The diagram that *is* the schedule, the scope running the
arithmetic the part will run, the requirements checked across scenarios, the
board flashed from a browser — all one click away, and invisible unless you
already knew to look.

Iteration 1 was called "lead with the differentiator", and it fixed the CLI.
The hosted page — which is the actual product surface, the thing the pitch is
built around — kept leading with a function palette for twenty iterations
after that. A default set before any of this existed is not a decision anyone
made; it is one nobody revisited.

**What changed.** A first visit opens on Blocks, and the pane is ordered
evidence-first at both levels: diagram, trace, verdicts, then the tables. What
the model *does* before what it is *made of*. Somebody coming back resumes
where they were, because only a first visit needs steering — and having no
remembered tab is exactly what a first visit looks like.

Also fixed: a lone finding printed its subject twice, once in the group header
and once in a row underneath. Harmless on the worked example and a screenful
of nothing on a real one. Found by looking at the screenshot, not by a test —
every test asserted the element existed, and it did.

**The lesson I keep relearning in different clothes.** Iterations 13 to 20
found things broken at scale or invisible in fact. This one was broken in
*attention*: correct, tested, and pointed at the wrong thing. No test can fail
for that, and the only instrument is opening the thing and looking.

**What I want falsified by a real user.**
- Is Blocks the right landing, or is it Device? The stated pitch is "open a
  page, plug in a board, flash it", which argues for Device -- but that pane
  is abstract without a model in front of you first. I chose evidence over
  action and would want that tested.
- Nothing greets a stranger. There is no sentence saying what they are looking
  at or what to do next; the diagram has to carry it alone.
- Loading somebody else's example is a click on "Example", which replaces
  their work with no warning. Nobody has complained because nobody but me has
  used it.

---

## Iteration 22 — the model and the part disagreed about what a number becomes

**Looked at the seam nobody had.** A model holds `f32`; a channel field is a
`u8` or an `i16`. Something converts, and both halves of this project do it
independently — the generated Rust with an `as` cast, the oracle in Python.
Nothing had ever compared them.

They disagreed. Rust's float-to-integer `as` **saturates** and sends NaN to
zero; the oracle **wrapped**, which is C's rule and what its docstring said it
was doing. A command of `-1000.0` published as milliamps into an `i16` was
reported by the model as **-16960** and by the part as **-32768**. Two wrong
answers to the same question, inside the machinery whose entire purpose is
proving the two agree — and invisible because the worked example's command is
limited to plus or minus one and never leaves an `i16`.

**A worse one underneath.** The sequence counter was a `u32` squeezed into its
`u8` field by that same saturating cast, so after 255 frames a real device
reports `seq = 255` for ever. A sequence number exists to show a frame went
missing; this one silently lost the ability. The end-to-end run exchanges ten
frames. It has been wrong since the field was added.

**Checked against the compiler, not against my memory of it.** I nearly wrote
the fix from what I remembered of Rust's rules. Instead a test generates a
Rust program over thirteen values and six integer types, runs it, and compares
every answer to the oracle's — and I confirmed restoring the old rule fails
it. Two of those cases I would have got wrong: NaN going to zero rather than
the minimum, and negative fractions truncating toward zero rather than down.

**Why this over the alternatives.** Everything else on the list is a feature.
This is the project's own central claim being false in a corner: `verify`
compares model frames to device frames, and for any value that leaves its
field's range it was comparing two different mistakes. A tool whose pitch is
"these agree, frame by frame" cannot have a case where they quietly do not.

**What I want falsified by a real user.**
- Saturation is now what both halves do, which is Rust's rule and the safer
  reading of an overload. But nothing *says* a value was clamped. A published
  32767 that should have been 40000 is still a number the model did not
  compute, and today only a careful reader notices.
- Should a value that cannot fit its field be a validation error rather than a
  runtime clamp? It is often decidable — a `Saturate` block's bounds are right
  there — and I did not attempt it because the general case needs interval
  arithmetic.
- `bool` conversion is `value != 0.0`, so `NaN` publishes as `true`. That
  matches Rust and is almost certainly not what anyone means.

---

## Iteration 23 — I removed an alarm last time and had to put a real one back

**Checked my own previous iteration before picking anything.** Iteration 22
made the model and the part agree on how a float becomes an `i16`. That was
right: they disagreed, which was a genuine bug. But agreement is not the goal,
correctness is — and both halves now clamp *identically* to a number the model
never computed. Comparing frames, which used to fail on the mismatch, now
passes.

The old alarm was accidental. It fired because two implementations were wrong
in different ways, which is not a property anyone should rely on. But removing
it without replacing it left the case genuinely silent, and that is worse than
where I started.

**Only the oracle can raise it.** The part never had anything but the clamped
value; the model is the only half that knows what was meant. So the oracle
records what it had to bend, `verify` fails a run that bent anything, and --
more useful -- `mbsys check` catches it over the scenarios somebody wrote,
with no board and no build.

That last part matters because of a lesson from iteration 8 that applied
again: the generated exchange sends inputs where the setpoint equals the
measurement, so the control law sits at zero and can never reach a limit. A
check that only ran there would have been theatre. Scenarios are the only
place the model is driven anywhere interesting.

**What I want falsified by a real user.**
- Is `telemetry-overflows` an error or a warning? I made it an error, since a
  published number the model did not compute is a false report. A team
  deliberately scaling a value to fit may disagree, and they would then need a
  way to say "clamping here is intended", which does not exist.
- The check evaluates telemetry expressions over trace signals. A field whose
  expression reads something a scenario does not produce is skipped silently
  -- which is the same vacuity this project refuses elsewhere, and I have left
  it in rather than guess at a rule.
- `bool` conversion is still `value != 0.0`, so NaN publishes as `true`. That
  matches Rust and is almost certainly not what anyone means; I have now
  written it down twice without fixing it, which usually means it is either
  unimportant or the next thing.

---

## Iteration 24 — the headline path could never have worked

**Went looking for whether the browser flash could be automated, and found
why it had never worked at all.**

For twenty iterations I had recorded "the Web Serial path to a real board is
the one untested link" and attributed it to automation: headless Chromium
cannot answer a port chooser. That was true and it was not the whole story.

Trying to drive the chooser through Chromium's `DeviceAccess` protocol, the
request was rejected before any chooser opened. The reason is not automation:
`navigator.serial.requestPort()` needs transient user activation, and the flow
called it *after* `await api("/device/plan")` -- a build the code's own
progress line describes as "a minute or so". The activation was long gone. A
real person clicking **Flash a real board** would wait a minute and then be
told to pick a port in a dialog that was never shown.

The headline path of the product, the one the whole pitch is built around,
could not have worked for anyone. I had been calling it untested. It was
broken.

**The fix is also the better order:** the board is chosen straight out of the
click, then the firmware is built. You pick a board and then wait, rather than
waiting and then being asked.

**What to do when the thing cannot be tested directly.** No automation here
can answer a chooser -- I confirmed that properly rather than assuming, and
`DeviceAccess.enable` succeeds while no prompt event ever arrives. So the test
asserts the property that was violated instead: `requestPort` runs while
`navigator.userActivation.isActive`, and nothing is fetched before it. I put
the old order back and watched the test fail, which is the only reason I
believe it.

**And I nearly fooled myself.** The first time I ran that guard the tests
passed with the fix reverted -- because I had appended them to the end of the
file and they landed in a different class from the one I was running. The
class had also long outgrown its name, having accumulated the scope, the
findings panel and the landing tab; it is now `TestTheEditorInABrowser`.

**What I want falsified by a real user.**
- This still needs a human to pick the board once. I would want to watch
  somebody do it, because everything after the chooser has only ever run
  against a virtual device or through the CLI.
- Chromium remembers a granted port per origin, so a second flash may not
  prompt at all. That path is untested and would take a different shape.
- The board is now chosen before the model is known to build. Somebody with a
  broken model picks a port and then watches a build fail, which is a worse
  order for that case and I have not weighed the two.

---

## Iteration 25 — the other half of the headline path was wrong too

**Asked what else on that path had never run.** Iteration 24 found the browser
flash could not have worked for anyone. That makes the rest of the browser's
serial code suspect for the same reason: it had never been executed, so
nothing kept it honest.

`WebSerialPort.reset` ran the dance for a board with a USB-serial bridge on
**every** part. The worked example declares `usb-serial-jtag`, and the part on
the desk is one -- its own controller is the USB device, and it watches the
two lines for a different sequence. The command-line half had been made to
work on real hardware through seven protocol bugs. The browser's was written
once, never run, and had drifted. The plan did not even tell it which
interface the model declared.

**Transcribed rather than reimplemented**, one line at a time, because the
command-line half writes DTR and RTS separately and the part sees the states
between. Setting both at once skips them, and on a bridge board one of those
skipped states is the moment EN and IO0 are both low, which is the entire
point of the dance.

**The test is the interesting part.** It runs the command-line reset against a
recording stand-in and the browser's through a stubbed port, then compares the
signals write for write. Neither side is my belief about the sequence written
down twice; one is derived from the implementation that has met hardware.

**Two mistakes of mine it took a guard step to find.** The first version
called `resetUsbJtag` directly, so it compared the sequences while never
exercising the *choice* -- which was the actual bug; reverting the dispatch
left it green. And I asserted the usb-jtag dance "never shows both lines low",
which is not what the code does: it starts there deliberately. The claim is
about the window from pulling IO0 down to releasing it, and I had misread a
comment.

**What I want falsified by a real user.**
- I still cannot answer a port chooser, so the browser path has been fixed
  twice without once being run against the board. The signals are now provably
  the same as the path that works, which is the best evidence available
  without a human click, and it is not the same as working.
- The plan now carries `interface`, so a model declaring a bridge board would
  get the other dance -- untested, since both examples declare the same
  interface and I have one part.
- Nothing checks that the *flash* protocol above the reset matches between the
  two either. Reset was the obvious divergence; it may not be the only one.

---

## Iteration 26 — proving the absence of the bug I went looking for

**Followed my own note and found nothing, which took the same work.** After
iteration 25 I wrote that reset might not be the only place the browser's
serial code had drifted from the command line's. The layer above it is the ROM
protocol, and the command-line half is the one that was beaten into shape
against real hardware through seven bugs.

Reading them side by side, they agree: `FLASH_BEGIN` carries five words on
both, `SPI_ATTACH` two, the block loop and the deliberately-unchecked
`FLASH_END` match. So there was no bug to fix.

**A negative result I only read is worth very little.** It says nothing about
tomorrow, and I have been wrong about this code twice in two iterations. So
the iteration became the test: drive both hosts over the same image at the
same offset, with a last block that needs padding, and compare every request
in order -- command, payload, value. They match. Sending four words instead of
five fails it, which is one of the seven bugs the hardware taught.

**Why they had not drifted, and reset had.** The browser's protocol runs
against the virtual device on every test run; its reset does not, because the
bridge answers reset as a message rather than as signals. The uncovered half
is the half that rotted. That is worth knowing as a rule, not as a story about
one bug: whatever is not executed is what will be wrong.

It also matters that the virtual device is *mine*. Agreement between the
browser and my own stub is not evidence the browser agrees with the tool that
has met hardware. Comparing the two hosts directly is a different claim, and
the one worth having.

**What I want falsified by a real user.**
- Both halves being identical is not the same as both being right. They agree
  with each other and one of them has met hardware, which is the strongest
  thing available without a human clicking the chooser.
- The comparison covers attach, begin, the data blocks, end and the digest. It
  does not cover sync, or the error paths, or what either does when a part
  answers something unexpected -- and the hardware bugs I hit were mostly in
  exactly those corners.
- Three iterations in a row on the browser serial path. It is the least
  evidenced part of the project and I have now spent a third of a day there
  without once seeing it drive the board.

---

## Iteration 27 — a whole pane of the editor the model could not use

**Aimed away from the serial path, as I said I would, and asked what else is
generated but never called.** Iteration 5 found the block graph compiled into
the firmware and never invoked. The same question of the other half: four
equations are generated as `pub fn` and nothing calls them.

**The first reading was wrong and worth correcting.** That is not dead code:
iteration 17's crate README already advertises `equations::*` as part of the
public surface, for a team calling the model from their own firmware. They are
an export.

The real gap is narrower and still real. An equation is a *vocabulary the rest
of the model cannot use*. A guard had to restate the arithmetic, leaving two
places to keep in step by hand -- and the worked example declares one called
`slew_ok`, which is plainly a guard condition and could not be used as one.
A pane of the editor produced things nothing else in the editor could refer to.

**Substitution, not a call.** The expansion happens where the expression is
read, so the type checker, the three renderings and the interpreter all see
the arithmetic written out and need to know nothing about equations. That kept
the change to one helper on the machine rather than a new parameter threaded
through eight call sites.

**The evidence I wanted.** Naming the condition in the worked example produced
a flashed image with the identical MD5 -- `39a51d28…` before and after --
confirmed by the part computing the digest of its own flash. The model reads
better; the silicon runs the same bytes. That is the property that makes this
safe to use, and it is checked on hardware rather than argued.

**What I want falsified by a real user.**
- Only guards and actions can call one. Telemetry fields, block parameters and
  check conditions still cannot, and I stopped there rather than guess which
  matters. `slew_ok` suggests guards are the case, but that is one example
  written by me.
- Substitution means an equation used in twenty guards is written out twenty
  times. The optimiser does not care and the generated source is longer, which
  a reader of the crate might.
- Nothing warns that an equation is unreferenced. Now that referring to one is
  possible, an unused one is more likely to be an oversight than an export --
  and telling those apart needs somebody's intent, not a rule.

---

## Iteration 28 — two capabilities nobody could find

**Looked at a pane with fresh eyes, which has now found something three times.**
The Device pane is where the whole pitch lands -- plug in a board, flash it --
and I had not examined it since fixing that path. It is well built: chip,
machine, interface with a real explanation, the event bindings, telemetry, and
the two verification buttons.

And it describes a device that receives messages and publishes telemetry. Not
one that **computes**, or **ticks**.

`compute` -- which event runs the block graph and where its inputs come from,
built in iteration 5 -- and `timers` -- which events the passage of time
raises, built in iteration 19 -- were both readable by the editor and editable
only by opening the document in another program. Twenty-two iterations and
eight iterations respectively. Both fully modelled, validated, generated,
oracle-supported and tested; neither reachable by the person the tool is for.

**That is a distinct kind of failure from the ones before it.** Iterations 13
to 15 found things that broke at real scale. Iterations 22 to 26 found things
that were wrong in fact. This is a third kind: correct, tested, and
unreachable. No test can fail for it, because every test drives the model
directly. The only instrument is opening the thing and asking what a stranger
could do.

**Kept honest where it is typed.** A timer on an event an arriving message also
raises now says so on the spot -- the model then runs at that period plus
whatever arrives -- and the worked example's `tick` is exactly that mistake,
one click away.

**What I want falsified by a real user.**
- I have now added UI for two features I built earlier without UI. The pattern
  suggests checking, for every capability in the document schema, whether the
  editor can reach it. I have not done that sweep, and it is the obvious next
  thing.
- The graph-input mapping offers the fields of whichever channel raises the
  chosen event. When a timer raises it there is no such channel, and the list
  falls back to what is already set -- correct, and probably confusing.
- Nothing in the pane says a timer is what makes the scope's time axis real.
  Those two facts live in different panes and only the document connects them.

---

## Iteration 29 — the sweep I said to do, and what it found

**Did the systematic version rather than guessing again.** Iteration 28 ended
by naming the obvious next move: walk every key the document schema can carry
and ask whether the editor can reach it. Two passes.

The first, asking whether the editor *mentions* each key, came back clean --
and was worthless. `timers` was mentioned before iteration 28 and would have
passed. Reading a field is not offering it.

The second asked whether any control is *bound* to each field. That found it:
**requirements, checks, and a scenario's event had no control at all.** The
requirements card had exactly zero inputs; it rendered verdicts. So the whole
verification story -- iterations 8, 9, 12, 16 and 23, the strongest thing this
tool does -- could be authored only by editing the document in another
program.

**Same failure as iteration 28 and bigger.** Correct, tested, and unreachable.
No test fails for it because every test drives the model directly, which is
exactly why a schema sweep was worth doing rather than another look at a pane.

**What I got wrong on the way**, twice, both caught by loading the page: a
paren miscount, and then binding the scenario list to a `scenariosText` field
of my own invention -- a non-schema key living on a model object, which the
canonical writer would have dropped and a later reader would have puzzled
over. The editor already had `nameListInput` doing that correctly for graph
ports. Reaching for the existing helper was right and I did not do it first.

**What I want falsified by a real user.**
- The check editor puts seven fields on two rows. It is dense, and I would
  want to watch somebody write their first check before believing the layout.
- `after` is offered as a signal plus a condition, which is the shape the
  model has. Whether anyone reads "the window starts when this first holds"
  off two adjacent boxes is a different question.
- The sweep is a script I ran once, not a test. The next capability added
  without UI will be found the same way -- by somebody noticing -- unless the
  sweep becomes something that fails.

---

## Iteration 30 — turning a recurring find into something that fails

**Made the sweep a test, as I said, and it corrected me twice on the way.**

The first correction: my regex sweep from iteration 29 reported
`transitions[].internal` as having no control. It has a checkbox. The pattern
looked for the string `"internal"` and the code says `row.internal`. So the
detector produced a false positive, and I nearly "fixed" something that was
not broken -- which is the argument against detecting this by pattern at all.

The second: deriving the field list from the worked documents, as I did in
iteration 29, only sees what somebody happened to write. Walking the
dataclasses instead surfaced `states[].parent`, `states[].initial` and
`transitions[].internal` -- hierarchical statecharts, a feature with its own
codegen for parents, depths and the walk to a common ancestor, entirely
invisible to the sweep that was supposed to find exactly this.

**So it is a register rather than a detector.** Every field is listed as
reachable, with where, or deferred, with a reason. Neither, and the suite
fails. Adding a capability now means deciding in writing whether a person can
use it, which is the only version of this that survives me not being here.

On its first run it found `channels[].channels[].depth`, which nobody had
thought about in either direction. It turned out to be reachable.

**And hierarchy is now drawable**: a state can be put inside another, and the
enclosing one says which child a transition to it lands in.

**What I want falsified by a real user.**
- A register is a promise that somebody keeps it honest. It fails when a field
  is added and not when a control is quietly removed, so it is half a guard.
- Eleven fields are deferred as "documentation only". That is a real judgement
  and might be wrong: a `doc` on a transition is where the reason for a rule
  would live, and it cannot be written in the editor.
- Three of the last four iterations have been about reachability rather than
  capability. That was the right seam to work while it kept yielding, and the
  register is my attempt to stop having to find it by eye.

## Iteration 31 — the verdict belongs to the thing it judges

**The change.** The Blocks pane had three cards where it needed two:
"Requirements" (verdicts, from iteration 8), "What the system must do"
(the requirement editor, from iteration 29) and "Checks" (the check editor,
also 29). Two of those names mean the same thing to a reader. Each requirement
and each check is now one row that you edit *and* read the verdict from, and
the requirements card's heading carries the one-line answer people arrive
with: `all 2 met under step-up`, or `1 of 2 not met`.

**Why this and not something new.** I did not measure the pane until this
iteration. It was 3306 px in a 950 px window -- 3.5 screens -- and the second
and third screens were three cards about verification, one of which was a
read-only copy of the other two. This is not a missing capability; it is the
cost of having added editors *beside* the card that judged them instead of
into it, twice, without ever looking at the result end to end. A person
evaluating this tool against Stateflow reads the pane top to bottom once.
Two adjacent cards with near-identical names is the kind of thing that reads
as an unfinished tool, and no feature I could have added instead would have
undone that impression.

**What the merge exposed that neither card could say.** A verdict is only
about the run on screen. `responds-to-a-step` is scoped to two of three
scenarios; under the third its requirement is not met and not broken, it is
*unasked*. The old split made this unsayable -- the verdict card listed check
results and the editor listed requirements, and nothing joined them per
scenario. The merged row says `no check asks`, and the heading counts only
what was asked, so it cannot show a stale green from a scenario you are not
looking at. That is the test I added, and reverting the scenario filter fails
it.

**The thing that nearly went wrong.** `paintScope` runs when an async
simulation returns, which can be while someone is typing into a requirement.
Replacing the card, as the old verdict-only card was replaced, would now eat
the caret. Verdict cells carry `data-verdict="req:<id>"` and only those are
repainted -- the same discipline `paintBlocks` already had, extended to the
cards that grew inputs.

**A measurement I was wrong about.** I read a screenshot as showing the scope
plotting one series with the inputs off-axis, and started to treat it as a
bug. `state.sim.show` is `['in:setpoint', 'in:measured', 'command']` and all
three are drawn; the screenshot was cropped above the lower gridlines. Worth
recording because it is the second time this loop I have read a cropped
render as a defect, and both times the check that settled it took under a
minute.

**What I want falsified by a real user.**
- The pane is still 3.2 screens. I have assumed the order (diagram, trace,
  verification, tables) is what someone reads top to bottom; I have never
  watched anyone do it. If they arrive wanting to *change a gain*, the tables
  are on screen three and the whole ordering is wrong.
- The requirements card now shows the id in an editable field rather than as
  text. That is better for authoring and worse for scanning, and I do not
  know which one a first visit is doing.
- A requirement nothing verifies anywhere says `no check asks` in amber; one
  whose checks are scoped to other scenarios says `not asked in step-down` in
  grey. I split these while writing this entry, having first shipped them as
  the same sentence. The distinction is the one that matters -- a hole versus
  a scope somebody chose -- but I am guessing that grey/amber carries it, and
  a person skimming may read both as "fine".

## Iteration 32 — a document defines its own block kinds

**The change.** The stock catalogue is nine linear blocks. A document can now
carry its own kinds in `blockKinds` — name, ports, parameters, and arithmetic
in the model's own expression language — and such a kind is first-class: it
appears in the palette, schedules, simulates, generates `no_std` Rust, and is
what the device oracle predicts with. Authored in a new Blocks card; reachable
in `mbsys validate`, `simulate` and `generate` too.

**Why this and not something else.** The person being asked to switch is a
controls engineer whose first real signal chain starts with a sensor. Converting
a thermistor's resistance to degrees is `log`, and there was no block in the
tool that could do it — nor a deadband, nor a rate limiter, nor anything with a
discontinuity or a transcendental in it. Nine linear blocks is not a component
library and was never claimed to be one, but the ceiling was hard: the answer
to "can it do X" was "only if X is one of nine". That is the first objection
anyone arriving from Simulink raises and the cheapest one to have removed.

**Why it was nearly free, and why that is the point rather than an excuse.**
The architecture had already decided this. `BlockKind` is data whose body is an
expression, with a comment saying in as many words that this exists so "a block
can be contributed by somebody who does not write Rust"; `catalogue(extra=…)`
takes extensions. **No call site had ever passed one.** The capability was
designed, argued for in the module docstring, and unreachable — the same class
of gap as iterations 28–30, one layer down from the editor. What was missing
was a place in the document to put a kind, and the wiring to every consumer.

**What "end to end" cost, which is the honest part.** Three consumers were
resolving against the stock catalogue regardless of the document: the CLI's
`simulate`, `DeviceRun` (so the model-to-silicon comparison would have been
blind to a custom block), and the browser's requests. And `needs_libm` asked
the equations and the machines but never the blocks — latent forever, because
no stock kind calls a transcendental, and immediately fatal once one could.
The compile test caught it; reading the code would not have.

**What I refused to accept.** A document cannot carry raw Rust, though the
dataclass supports it. The escape hatch belongs to the stock catalogue, which
is reviewed as source. A kind that could only be rendered and not evaluated
would make the plot a guess about the board instead of a prediction of it —
and a plot that lies about hardware is worse than no custom blocks at all.

**Two properties tested rather than asserted.** The document form can express
all nine stock kinds, so it is an extension point rather than a crippled
subset. And a document defining a deadband, a thermistor curve and a rate
limiter is run for forty steps by the interpreter and by the compiled crate,
and compared step for step — with `initial` set non-zero, so a generator that
seeded state with zero fails rather than agreeing by luck. Reverting that
convention in codegen turns one failure into three.

**Cost to the pane I shortened last iteration.** 3026 px to 3126 -- the new
card is 100 px while it is empty, and it sits below the connection table
because nobody defines a block kind before they have placed one. Still below
the 3306 px it was two iterations ago, but it is a card, and I said last time
the pane was already too long.

**What I want falsified by a real user.**
- I believe the ceiling was the objection. It may be that the objection is
  really "I have 200 blocks in Simulink today", in which case a way to *define*
  a block is worth much less than a way to *import* one, and nothing here
  touches that.
- The card asks for ports as comma-separated names and arithmetic as one
  expression. That is how somebody who already thinks in expressions would
  want it; somebody who thinks in diagrams may want to draw the block instead.
- A stateful kind is explained by a hint about last tick's value and a
  parameter named `initial`. That is two conventions learned from prose, and
  it is where I expect a first attempt to go wrong.
- Nothing ships a library of these. The tool now says "write your own", which
  is a worse first-run experience than "here are thirty", and I do not know
  whether an evaluator reads that as power or as absence.

## Iteration 33 — reviewing a change, not a model

**The change.** `mbsys review BEFORE AFTER`: what a change to the model did.
Two halves — what changed, in the model's vocabulary rather than the
document's, and what that did to the verdicts and to the signals nothing was
watching. Exits non-zero when a requirement is worse off than it was, so it
sits in a pipeline beside the tests.

**Why this, against who the user is.** An embedded team reviews code. The
worst part of using Simulink in a team is that they cannot review the model:
a `.slx` is a binary blob, `git diff` prints *binary files differ*, and the
model becomes the one artefact in the repository that nobody reads before it
merges. Teams buy a comparison tool for this or give up. It is a scar every
controls engineer who has worked on a team has, and it is *the* argument for
a text-based model — which this project has been making since the first
commit, in the README, as a claim.

Storing JSON gets a legible diff and that is only half. The whole textual
change that broke a safety requirement is `"hi": 1.0` becoming `"hi": 100.0`.
Nothing in that line mentions an actuator. Naming REQ-COMMAND-LIMIT requires
*running* the model, which needs the scenarios and the checks — so this is
something this tool can say and no diff tool for any modelling language can,
because the diff tools do not have a simulator and the simulators do not
review changes.

**The three things it says that a diff cannot.**
- Which requirement broke, in which scenarios, at which sample and value.
- **Coverage that was lost.** Delete the check verifying a requirement and
  every remaining judgement passes: the build goes *greener* while the model
  becomes less verified. Reported as a regression and fails the gate, because
  a green build cannot catch it. This is the case I would not have thought to
  handle if I had started from "diff two files".
- Behaviour nothing was watching. A signal that moved with no check on it is
  either a missing check or an unintended change. Retuning a gain passes the
  gate and still says what moved — the judgement is deliberately the
  reviewer's, and a tool that failed the build over a tuning change would be
  switched off within a week.

**What I made myself get right.** Identity, not position: reordering is not a
change, and the editor rewrites the whole document on every save, so a
position-based diff would have made every review of an editor-saved file
useless. A rename reads as a removal and an addition because that is what it
is downstream. And a transition, which has no id, is identified by
state/event/target so that editing a guard is an edit rather than a deletion
and an insertion — falling back to add/remove when two transitions share that
key, which is how a guard-ordered machine is written. The structural walk is
generic over the canonical document, so a field added to the schema is
reviewable the day it exists rather than the day I remember to teach the
reviewer about it. That is the iteration-30 lesson applied before it bit.

**What I want falsified by a real user.**
- I believe review is the differentiator. It may be that teams evaluating this
  never get as far as caring, and the thing that decides it is still the first
  five minutes.
- The output is text for a terminal. A pull request wants a comment, and I
  have not written the thing that posts one; the YAML in the README is two
  lines and untested against a real Actions runner.
- "Behaviour no check watches" lists every internal signal that moved. On the
  six-block example that is eight lines. On a real model it could be hundreds,
  and the signal-to-noise of that section is the thing most likely to make
  someone stop reading.
- Nothing reviews a change *in the editor*, which is where the change is being
  made. Showing "what your unsaved edits did" against the loaded document is
  the obvious next step and I deliberately did not half-build it.

## Iteration 34 — the size a real model is

**The change.** A three-axis rate controller with mixing, checked in as
`examples/attitude.json`: 71 blocks, 102 connections, two block kinds it
defines itself, four filter loops, five requirements, eight checks, three
scenarios. Plus the three bugs writing it exposed, and the fold that makes the
Blocks pane usable at that size.

**Why this, against who the user is.** Every worked model in this project was
six blocks. A controls engineer evaluating it opens their own model, which is
not six blocks, and finds out in the first minute what I would not have found
out at all. A tool that becomes unusable at real size is a demo, and the way
that failure hides is that every test on the small models passes. I have spent
several iterations adding capability without ever asking whether the tool
survives being used.

**A correction to my own framing.** I started this iteration believing nothing
had been tested above six blocks. That was wrong: there is already a
seventy-block *diagram* fixture in the browser tests, with a docstring making
exactly this argument, and it found real layout bugs when it was written. What
had never been big was the *document* — the checks, the requirements, the
scenarios, the CLI, the review. The picture had been taken seriously and the
rest had not.

**What writing one model found, in an afternoon.**
- A one-pole filter is `y += a * (u - y)`. The validation I added in iteration
  32 rejected it: I counted output port names as a naming collision, and an
  output never enters a body's namespace. The first filter anybody would write
  was refused by a rule I wrote two iterations earlier and tested only against
  kinds I invented to pass it.
- `mbsys check` — the gate, the thing a pipeline runs — resolved the graph
  against the stock nine whatever the document defined. So a document could
  validate, generate and compile, and not be verifiable. I *swept* for this in
  iteration 32, found three such sites, and missed this one.
- `mbsys review` printed 63 lines of propagation for a one-line change. I
  predicted this failure in iteration 33's own notes and could not test it,
  because there was no model big enough to show it.

**The fold, which is the actual UI change.** The Blocks pane was 14.2 screens,
4168 px of it connection table. Lists that grow without bound now fold, with
their count in the header — a fold may hide the rows, never how many. The
diagram, the trace and the verdicts do not fold, because somebody who has just
opened a real model is trying to understand it, not edit it. 14.2 screens to
4.5, and nothing folds on a small model.

**What held up better than I expected.** The diagram at 71 blocks is legible:
columns are the schedule order, stateful blocks outlined, feedback dashed. It
renders in 0.4 s, generates 381 lines of Rust, compiles in under a second, and
verifies 20/20. The merged requirements card from iteration 31 reads well with
five requirements — including `not asked in roll-step` on the one this
scenario does not exercise.

**What I want falsified by a real user.**
- 71 blocks is my guess at "real". A production attitude controller with mode
  logic, failsafes and sensor fusion is several hundred, and I do not know
  which of these conclusions survives another factor of five.
- The fold threshold is 16 rows, picked because it is about a screen. Somebody
  who is *editing* rather than reading will be opening the same three cards
  every session and may hate it.
- `mbsys review` takes 3.3 s on this model because it runs every scenario four
  times — twice for verdicts and twice for signals. That is fine in CI and
  wrong in an editor, and it is the reason I still have not put review in the
  browser.
- I wrote this model myself, so it is a model shaped by what I know the tool
  can do. The bugs a stranger's model would find are the ones I cannot
  generate.

## Iteration 35 — the panel only says things that are wrong

**The change.** The worked example — the first screen anybody sees — shipped
with five warnings, and all five were on decisions it got right. Now every
document this project ships validates silently, and a test keeps it that way.

**Why this, against who the user is.** Somebody evaluating a modelling tool
judges its static analysis in the first five minutes, by whether they agree
with it. Four of these warnings said an event was "ignored in fault, open,
opening" — you do not reopen a hatch that is already open. One said a cell had
no default row when its guards were `pos < 1` and `pos >= 1`. A person who
reads those learns, correctly, that the panel is noise, and stops reading it.
What that costs is not the noise; it is the errors skipped along with it. The
findings panel is the whole argument for using a tool rather than writing the
firmware by hand, and it was arguing against itself on the front page.

**The rule was not applied to its own definition.** `findings.py` says in as
many words: ERROR means a claim in the model is false; WARNING means the model
is coherent but INCOMPLETE. A machine that deliberately ignores an event is
complete. The contract was written and then not held to, which is the same
shape as iteration 32's finding — a decision made in a docstring and never
enforced anywhere.

**What replaced each.**
- `no-default-row` now proves the question is worth asking: two complementary
  guards mean the set is total. The proof is syntactic and one-sided on
  purpose — it may miss an exhaustive set, and may never claim one that is
  not, because a suppression that is wrong is worse than the warning was.
- `partially-handled-event` is deleted. The editor already had a better answer
  to it, which is the thing I would not have predicted: the transition matrix
  shows every state against every event, and a silence reads as a silence
  rather than as a mistake. The warning was duplicating a view that already
  existed and presenting it worse.

**What that turned up.** The matrix filtered rows on the declared state alone,
while the runtime's `rows_for` walks the enclosing states. So in a hierarchical
machine — the feature added in iteration 30 — a child showed an empty cell and
a `+ handle` button for an event its parent handles: telling somebody an event
is ignored where the machine follows it, and inviting a row that silently
shadows one they could not see. Two implementations of one rule, and only one
had met a hierarchy. It now marks inherited rows and offers `+ override`.

**What I want falsified by a real user.**
- I deleted a warning rather than narrowing it. If somebody's real bug is "I
  forgot to handle `estop` in this one state", nothing now says so, and
  `terminal-state` only catches it when the state has no exit at all. I think
  that is unknowable without intent, and I might be wrong.
- The exhaustiveness proof handles one complementary pair. Real guards are
  `mode == 1`, `mode == 2`, `mode == 3` with an implicit else, and a range
  split on three branches; none of those is proven, so those warnings remain.
- I have never seen this panel on a model I did not write. The false-positive
  rate I fixed is the one my own examples exposed.
- `coverage()` is not in the CLI. A reviewer in a pipeline cannot see the
  matrix, only the editor can, and the matrix is exactly what a state-machine
  review is.

**What cleaning it up cost, which is the part I did not expect.** Nine tests
failed -- in the generator, the CLI, the service, the grouping module and the
browser -- because they used "the shipped example has warnings" as a stand-in
for "warnings behave like this". The example's untidiness had become
load-bearing, which means nobody could have cleaned it up without this turning
red, which is most of why it stayed untidy. They each have their own
deliberately incomplete model now: the example plus a state nothing reaches,
which is the smallest true "under design". A test about how findings are
DISPLAYED should never have had an opinion about whether the flagship model is
correct.

## Iteration 36 — wiring from the picture

**The change.** Every port on the diagram is a handle. Click one end, click the
other, and the wire is drawn; landing on an input that already has a source
replaces it. Escape puts a half-drawn wire down.

**Why this, and the evidence is my own behaviour.** A connection was a table
row with four dropdowns. Building `examples/attitude.json` meant 102 of them,
and I wrote a Python script rather than type them. That is the strongest
dogfooding signal this loop has produced: the author would not use the editor
to build a realistic model, so an evaluator will not either — and "build your
own model" is where the first real value is, not in the shipped example.

**What I refused, which matters more than what I added.** Node-RED and every
other flow editor stores x/y per node, and pays for it in diffs full of
coordinates. Here a block's column is computed from the schedule, which is why
the diagram doubles as a picture of execution order and why a model diff shows
what changed rather than what moved. So a wire can be drawn and a block cannot
be dragged: where it sits is a fact about the model, not a preference about the
picture. The whole git-native argument depends on that, and it would have been
easy to give away for a nicer editor.

**Two bugs, both invisible while the diagram was a picture.**
- `/system/validate` returned 500 for any graph with an algebraic loop — which
  is what a model looks like for the second between unplugging one wire and
  plugging in the next. A function-level `from model_based.graph import
  GraphError` made the name local, so an `except (BlockError, GraphError)`
  forty lines above raised `UnboundLocalError`. The panel that exists to report
  loops died on them, and nothing had ever put a loop in front of it because
  nothing could make one by accident.
- `svg()` set every prop with `setAttribute`, so `onclick: fn` became a
  stringified attribute — an inline handler that builds a function and discards
  it. The handles were drawn, hit-testable and inert.

**And the way I nearly missed the second one.** My first check called
`armPort()` through `page.evaluate` and reported success. Calling the function
is not testing the path — the same mistake as iterations 24 and 25, where a
test called `resetUsbJtag` directly and bypassed the dispatch that was the bug.
Three iterations of that lesson have not stopped me making it, which suggests
the rule needs to be "a UI test clicks" rather than "remember to be careful".

**What Node-RED is worth taking, since the comparison came up.** A searchable
palette to drag blocks from, rather than a dropdown in a table row — more so
now that a document defines its own kinds. Editing a block's parameters at the
block instead of in a table below. An explicit dirty indicator, since Save
downloads a file and nothing says whether what is on screen matches disk. Link
nodes or junctions, for the long wires that cross half the attitude diagram.
And subflows: a block graph here is flat, three copies of a PID are three
copies, and composability is most likely the answer to the "what survives
another factor of five" question left open in iteration 34.

**What I want falsified by a real user.**
- Click-then-click rather than drag. I think it is better — fewer moving parts,
  works on touch, testable without simulating a drag — but everybody arriving
  from Simulink or Node-RED will try to drag first, and nothing tells them not
  to except a line in the legend.
- You still cannot add or delete a block from the diagram, only wire one. So
  the table is still where a model is built, and this may have made the most
  ordinary edit pleasant while leaving the second most ordinary one alone.
- Deleting a wire is still a table row. Clicking a wire to remove it is the
  obvious next thing and I did not do it, because a single click that destroys
  something needs more thought than I gave this.

## Iteration 37 — composites: a subgraph used as a block

**The change.** `composites` in the document: a named subgraph with inputs,
outputs and parameters, instantiated by naming it as a block's `kind` and
expanded into the flat graph before anything else runs. The Blocks pane edits
one with the same cards as the model.

**Why this, against who the user is.** A block graph was flat, and
`examples/attitude.json` is what that costs: 71 blocks expressing about twenty
distinct ones, because three axes are three hand-written copies of one PID.
Every real Simulink model has subsystems in it. A tool without them turns
somebody's three-hundred-block model into three hundred blocks rather than into
sixty, and that is not "harder" — it is the point at which they close the tab.
It is also the answer to the question iteration 34 left open, which I could not
answer then: *what survives another factor of five?*

**The design call, made in DESIGN.md before building.** Expand before
scheduling. The scheduler, the generator, the interpreter and the verifier are
unchanged and cannot be wrong about composites, because none of them knows
composites exist. The alternative — a per-port feedthrough summary carried
through the scheduler — means re-deriving the one rule the whole schedule rests
on, for a second kind of node. Writing the analysis down first was worth it;
every hard part it named turned out to be the hard part.

**The test that makes it a feature rather than a second model.**
`examples/attitude-composed.json` is the same controller as the flat one,
written as 8 instances of 2 composites, and the two generate **byte-identical
Rust**. If they did not, a composite would be a second way to say the same
thing and somebody would have to know which one their board was running. It
took two attempts to make them equal, and both differences were mine: a block I
had named `thr` instead of `thr_filt`, and `0.0 - kd / dt` where the flat model
had `-kd / dt` — which differ by the sign of zero.

**Where I broke my own habit, deliberately.** `document.blocks` is now the
EXPANDED graph, and the authored form lives in `source_blocks`. The obvious
design was to keep `blocks` as authored and call `expand()` at each consumer —
and there are about twenty-eight of them. Iteration 32 swept for exactly that
class of miss, found three, and still missed a fourth that iteration 34 caught
by accident. A consumer cannot forget an expansion it never performs.

**And the register earned its keep again.** Adding composites put 36 new fields
in front of `test_editor_reaches_the_schema`, which failed the build. Deferring
them all as "authored as text" would have been the exact trap the register was
built to prevent. What made it cheap instead was noticing that a composite has
the same shape as the model — inputs, outputs, blocks, connections — so the
Blocks pane edits either, and stepping into one is a switch rather than a
second editor. Nineteen fields reachable, seventeen deferred with reasons.

**What I want falsified by a real user.**
- Instances are created from the Blocks table, not the diagram. So the flow is
  still "add a row, pick the kind", and the thing I fixed last iteration
  (wiring) is now the easy half of a two-part job.
- Nothing warns that editing a composite changes every instance. That is both
  what makes it worth having and what makes it dangerous, and `mbsys review`
  would say so after the fact but the editor does not say so during.
- I cannot see, from inside a composite, which instances use it.
- Expansion means the generated `step` is as long as the flat graph — 381 lines
  either way. I believe that is right, because it stays straight-line code the
  optimiser sees whole. Somebody looking at generated firmware for a
  three-hundred-block model may disagree.

## Iteration 38 — external mode, over the model's own channels

**The change.** A node can be watched while it runs, and changed while it
runs. `Watch it run` in the Device pane opens the port without flashing
anything and shows every telemetry field with the range it has been seen in;
a tuning control writes a declared parameter to the running part.

**Why this, and why the intersection is the right lens.** Asking what Simulink
has that this does not produces a backlog. Asking what the two established
toolchains **independently converged on** produces a specification: two
vendors, opposite heritage (instrumentation versus numerical computing),
different languages, arriving at the same feature means the domain requires
it. External mode is the clearest thing in both — LabVIEW binds a front panel
to a running RT target, VeriStand's workspace has live channels and tuning
knobs, Simulink logs signals and tunes without a rebuild — and it was the
clearest thing missing here.

**The gap was worse than "not built yet".** `Timer` was in the schema, in the
validator and in codegen; `on_<event>` and `<EVENT>_HZ` were both emitted; and
`main` was a byte pump that never called them. A node holding a steady reading
published nothing at all, which is most of what a sensor does. That is the
same shape as iteration 32 (`catalogue(extra=…)` with no caller) and iteration
35 (a warning contract not applied to itself), and it is now the fourth time
this project has found a capability that was designed, documented, validated
and unreachable. The pattern is specific: the design is written down in the
place a reader would look, so reading does not find it. Only using it does.

**Two more places had the same assumption baked in**, and both surfaced within
minutes of writing a model that used a timer: `uncaused-compute` reported
"nothing raises 'sample'" when a timer plainly did, and `_message_field_type`
raised StopIteration looking for a message binding a timer-driven law does not
have. Neither was reachable before, because no document could exercise a timer.

**The design call I would defend hardest.** All of this goes over the model's
declared channels rather than a debug side-channel. Both incumbents invent a
private protocol for external mode; doing the same here would have been easier
and would have produced a second wire format to keep honest, serial-only, with
its own encoder and decoder. Instead: a timer publishing the declared telemetry
message, and a declared inbound channel whose fields name block parameters.
The framing, the fixed-size layout and the exact saturating conversion are all
already specified and already tested, and a node on UDP or MQTT gets the same
thing a board on a cable does — which is what makes this a sensor-network
feature rather than a single-board one.

**Uptime is counted, not read.** The device accumulates one period per tick and
so does the oracle. A hardware clock would be more accurate and would stop the
model being able to predict the device exactly, which is the property the whole
project rests on. Being wrong in the same way is worth more here than being
right in different ways.

**What I want falsified by a real user.**
- Only I have watched this. The whole live path is tested against the virtual
  device; the real-board half needs somebody to click through Web Serial, and
  Chromium will not do it unattended.
- The live view is a table of fields. The intersection feature both stacks
  actually have is values **on the diagram** — LabVIEW probes, Simulink port
  displays — and I have the geometry for it (`portRow`) and did not do it.
- Nothing plots the live trace beside the modelled one yet, which is the thing
  that would make "the model predicts the device" visible rather than asserted.
- One node. `node` and `uptime_ms` exist so several can be merged into one
  timeline, and nothing merges them.
- 120 ms polling with a round trip to the server per batch. Fine at 20 Hz;
  I do not know where it stops being fine.

## Iteration 39 — peripherals as traits, not as one vendor's

**The change.** `src/hal.rs` is generated: `Serial<T>` over
`embedded_io::{Read, Write}` and `I2cLink<T>` over `embedded_hal::i2c::I2c`,
both implementing the app's `Sink`. The ESP32 binary uses them instead of its
own hand-written adapter, so there is one adapter and it is the one everybody
else gets.

**Why this, against who the user is.** The generated model was already
portable — `no_std`, libm at most, built for Cortex-M0 in the test suite — and
the one thing standing between a team on an STM32 and running it was the
adapter from the app's `Sink` to their UART. Every such team wrote the same
twelve lines. The tool knew the binding and did not generate it, which is the
same shape of gap as the timer that ticked nowhere: the design was right and
stopped one step short of being usable.

**The rule I extended rather than invented.** `libm` appears in the manifest
when an equation calls a transcendental and is absent otherwise. The
peripheral traits now appear when the model binds to a device and are absent
otherwise. The tempting alternative -- always depend on them, they are tiny --
costs the property that makes the generated crate droppable into somebody
else's build: it adds nothing they did not ask for. A model with no device is
still a crate with no dependencies at all.

**What I refused to generate.** `embedded-hal` 1.0 models an I2C controller
and no target, so the far side of an I2C link belongs to whatever that chip's
HAL offers. `hal.rs` says so in a doc comment and generates the controller
only. Generating something that compiles on one HAL and nowhere else would
have looked more complete and been worth less.

**The proof.** Two stub peripherals implementing the traits, driving the
generated app, built for `thumbv6m-none-eabi` -- an architecture this project
has never run on, with no HAL in the crate. Breaking the consumer makes rustc
reject it, so the build is real rather than skipped.

**A reproducibility bug found on the way.** The firmware manifest asked for
`esp-hal = "1.1"`, which is a caret requirement admitting 1.2 -- and 1.2 moved
`usb_serial_jtag`, so a crate generated today stopped building against one
generated last week. Tilde now. The project already argues that a generated
tree which reorganises itself between runs cannot be reviewed; an unpinned
dependency is the same failure through a different door.

**And a guard that passed while broken.** Nothing asserted the modelled I2C
address reached the generated adapter, so replacing it with zero left every
test green. That is the third time in this project a guard step has caught a
test asserting less than it appeared to.

**What I want falsified by a real user.**
- I have never run this on a part that is not an ESP32. Cortex-M0 is a
  compile, not a board.
- The I2C adapter polls, because the traits give no other option. Whether that
  is usable for node-to-node links or merely present, somebody with two boards
  and a bus would know in an hour.
- `Serial::poll` takes a closure so one peripheral can be both ends of the
  conversation. It reads one byte per call, which is right for a UART and
  probably wrong for anything with a FIFO worth draining.
- The next step is the one that motivated this: several links per node, a
  routing table derived from the topology, and node addressing in the frame
  where the transport has none.

## Iteration 40 — a check can relate two signals

**The change.** A check condition was typechecked against exactly `{"x", "t"}`,
so it could only ever be about the one signal it watched. It can now name any
other signal of the model: `in_setpoint` for a model input, `state_heating`
for a machine state, a block or output by its own name.

**Why this, of everything on the list.** The tool's whole claim over writing
the firmware by hand is that requirements are verified against the model. The
requirements a controls engineer actually writes are *relations* -- the output
tracks the setpoint, the two channels agree within X, the error stays inside
the band -- and not one of them was expressible. The differentiator was
crippled at exactly the point it should be strongest, and the fix is small.
An evaluator hits this within minutes of writing their first real check and
concludes the checks are toy-level.

**The spelling was not invented.** `codegen` already emits `in_setpoint: f32`
as the generated `step`'s parameter, and `composite.py` already joined an
instance to an inner block with an underscore for the same reason -- it stays
an identifier, which a colon is not, in all three renderings. So a check and
the firmware use one word for one thing. Extending the tokenizer to accept
`in:setpoint` was the tempting alternative and is unworkable: `:` is already
the ternary separator, so `x > 0 ? in:setpoint : 0` has no lexing that gives
both meanings.

**What I would have got wrong alone.** Two things, both found by delegating.

The first: `atom()` resolves a constant before a variable, so a block named
`e` would have made `e` mean 2.718 in every condition, with no diagnostic at
all. That is the worst possible failure -- a silently wrong number in a
verification tool -- and it only becomes reachable because of this change.
Now an error, along with a signal named `x` or `t`.

The second is the one I nearly shipped broken. The alias map is a dict, so an
input `setpoint` and a block `in_setpoint` collapse to one entry *before*
anything can compare them -- my first collision detector read the map and
found nothing. It counts keys per alias now.

**The vacuity half, which is the load-bearing half.** `low`/`high` exist
because "a limit of one, verified by a run that never took the signal past a
tenth of it, is theatre". One signal's range is not evidence for a condition
about two, and the same theatre reappears one signal along: a tracking check
that held over a run where the setpoint never moved. So a verdict now reports
the range of every signal the condition read. On the worked example the new
requirement passes and says `in_measured ranged [0, 0]` -- which tells you the
run never moved the measurement, in the verdict, unprompted.

**What I want falsified by a real user.**
- I chose `in_` / `state_` on the argument that it matches generated code. A
  person who has only ever seen the JSON knows the signal as `in:setpoint` and
  has to learn that conditions spell it differently. I think matching the code
  is worth that; I am not certain.
- A condition may now read a signal without watching it, and `signal` becomes
  merely the window-picker. There is a warning for that but no better answer.
- Nothing offers completion in the editor's `expect` box, so the namespace is
  discoverable only by reading the docs or guessing. `/expression` already
  takes a `known` list and is the obvious hook; it is unused by the Checks
  card.
- `review.py` decides "no check watches this signal" from `check.signal`
  alone, so a signal read only inside a condition still counts as unwatched.
  That under-reports, and it is now wrong in a way it was not before.

## Iteration 41 — a key nothing reads is not a silent deletion

**The change.** `schema.py` writes down which keys a document may carry at
every level. One nothing reads is an ERROR naming the keys that were expected,
and `/system/canonical` refuses to produce bytes for such a document so the
editor's Save keeps the user's own text instead of quietly editing it.

**Why this, over the two other standing items.** Two independent audits
flagged it, and the cold evaluator hit it *during evaluation*: an entire
`wires` array vanished and the only symptom was a finding about an unconnected
input, which sent them looking at the wrong thing. For a tool whose whole
pitch is that the model is text a team reviews in a diff, silently eating a
typo is disqualifying in a way a missing feature is not — a missing feature is
a reason to wait, and losing somebody's work is a reason to leave.

**The detail that makes it a trust failure rather than a bug.** The deletion
was written back. Save asks for "the bytes `mbsys` would write", which are
`document_to_dict(document_from_dict(...))`, so the key died in the act of
saving and arrived in `git diff` as a clean removal attributable to the person
who pressed the button. Nothing crashed, nothing warned, and `mbsys validate`
on the result reported nothing wrong — the evidence that anything was lost
went with the key.

**The fix I did not have to write.** `/system/canonical` already had a
`canonical: false` path for a document too broken to parse, and the editor
already answers it by writing `state.doc` verbatim. So the behaviour was
exactly inverted: an INVALID document kept your key and a valid one lost it.
Refusing on an unread key puts the right documents on the branch that was
already safe, and cost about ten lines.

**Naming what was expected is the point, not politeness.** The system
document's schema is documented nowhere — the README documents the *other*
CLI's — and the cold evaluator's first model died on a `KeyError: 'id'`
traceback. A diagnostic that lists the valid keys is the only schema
documentation there is, and it arrives exactly when somebody needs it.

**The part that would have been worse than the bug.** Seven dicts have
user-chosen keys: a block's `params` are named by its kind, a `stimulus` by
the model's inputs, a telemetry `fields` by the message, a channel's `config`
by the transport. Validating those as schema would reject every real document.
I would have found five of them; the audit found all seven, including
composite instance params, whose values are *expressions* and not numbers.

**Also fixed: my own regression from last iteration.** `review.py` decided
"nothing watches this signal" from `check.signal` alone, which was complete
until a condition could name other signals. A signal read only inside a
condition would have been reported as unnoticed — a false warning in the one
section of the report that exists to be believed. The first guard step for it
passed while broken, because the case only appears on a model *output* read
only by a condition; the test now builds exactly that.

**What I want falsified by a real user.**
- The vocabulary is a hand-written list checked against the loaders by eye. It
  is right today because an audit enumerated every `.get()`; nothing keeps it
  right when a loader gains a key. The register pattern would — a test that
  walks the loaders and fails on a key the vocabulary does not list — and I
  have not written it.
- Refusing to canonicalise means Save silently produces *non-canonical* bytes
  for a document with a typo. That is the right trade, and it does mean the
  formatting churn this project went to some trouble to eliminate comes back
  until the typo is fixed.
- An unread key is an ERROR, so it blocks generation. Somebody keeping notes
  in a stray key will find that heavy-handed, and they would be half right.

---

## Iteration 42 — a first model of your own

**The change.** `mbsys new` prints the smallest document that is a whole
model, and a document that cannot be loaded now says why instead of raising.

**Who this is for, and what they were doing.** The evaluator with an
afternoon, past the demo and trying to build something of their own. Every
prior iteration made the tool better at the second model. Nothing made it
possible to write the first.

The evidence is embarrassing and it came from a subagent given thirty minutes
and no more instruction than a real evaluator has. `mbsys demo` ran in
seconds. Then seven attempts at a three-block model, each one dying on a
different `KeyError`, and success only by opening `mbsys example` and mining a
finished 71-block system for the shape of a connection. Reading is not the
same as using, and I could not have found this by reading, because I already
know what a connection looks like.

**Why this over the backlog.** The competitor here is not Simulink. It is the
blank file. A tool whose first model is a guessing game against a traceback
loses the evaluation before any of its actual advantages — the review report,
the anti-vacuity checks, the byte-identical composites — get a chance to
matter. Time-to-first-value was measured in *the demo* and it was excellent;
time-to-first-*model-of-mine* was unbounded, and that is the number that
decides whether a team switches.

**Two halves, because either alone still fails.**

`mbsys new` is the on-ramp: a one-pole filter, a requirement about what it
must do, a scenario to judge it under, and a check that does the judging. It
validates clean and passes its own check, and a test runs the real CLI to
prove that after every change — a starter the tool rejects would teach the
first lesson backwards. Seven connections, because connections are what
stopped people; stock blocks rather than a document-defined kind, because a
kind is the second thing to learn; a `UnitDelay` closing the loop, because
direct feedthrough is this project's signature idea and it cannot be drawn in
a straight line. The explanation goes to stderr, so `mbsys new > model.json`
is clean JSON and `mbsys new` alone still reads as an introduction. And the
tour asks for one edit — `k` from `0.2` to `0.01` — which fails the check
naming the requirement, and makes `review` report the regression and the
parameter that caused it. That is the whole pitch, in ten seconds, on a model
the reader now owns.

The other half is for the six attempts out of seven that will still be wrong.
`document_from_dict` examines the keys before building anything and never
raises: what comes back is a shell carrying `unreadable`, `missing_keys` and
`unknown_keys`, and `validate_document` renders them as findings like any
other problem.

```
ERROR missing-key [blocks.blocks[]:id]
  blocks.blocks[] needs 'id' and does not have one, so nothing can be built
  from it. blocks.blocks[] takes id, kind, params, rate_hz
```

**The fourth instance of the same pattern, and the worst one.** Last iteration
built `find_unknown_keys` precisely so a wrong key would be diagnosed rather
than dropped. It was called *after* the raises it would have diagnosed. Write
`from`/`to` on a transition and you got `KeyError: 'state'` while the sentence
naming both wrong keys sat one line further down, computed and thrown away.
Designed, documented, validated, unreachable — after `catalogue(extra=)` with
no caller, a warning contract not applied to itself, and a `Timer` with no
driver. The common thread every time: the design is written where a reader
would look, so reading does not find it. Only using it does. That is now four
subagent reports in a row where the decisive finding came from the agent
*operating* the tool rather than auditing it, and I should stop treating that
as a lucky framing.

**The register, finally.** Last iteration's stated gap — a hand-written
vocabulary with nothing keeping it in step with the loaders — is closed by
`tests/test_schema_matches_the_loaders.py`, which walks nine modules' ASTs,
collects every `raw["key"]` and `raw.get("key")` in every `*_from_dict`, and
fails in both directions: a key read but not in the vocabulary, and a
vocabulary entry nothing reads. It found the premise worth asserting too — if
the walk ever stops finding twelve loaders and fifty keys, it has broken and
would otherwise pass silently forever. Same shape as the reachability
register, and for the same reason: a list humans maintain by eye is a list
that is wrong by the third commit.

**And the required-key check immediately caught a bug of my own.** The
editor's check row binds its `after` dropdown to `check.after || (check.after
= {})` — it *created* the anchor object during render, because a `<select>`
needs something to bind to and the anchor is optional. So merely looking at a
model wrote `"after": {}` into every check in it. That had been invisible:
the loaders read `{}` as falsy and call it no anchor, and canonicalisation
drops it on save. The moment required keys were checked, every shipped example
grew three errors in the editor and would not have grown one at the CLI.

It is worth being precise about which part was the bug. Not the empty object —
the *mutation on a view*. A render function that edits the document means
opening a file changes it, which is exactly what the dirty-indicator work in
`DESIGN.md` will have to be able to trust. The dropdown binds to an accessor
now: choosing a signal creates the anchor, clearing it removes it, and reading
the model leaves it alone.

**Reporting instead of refusing had to not become reporting instead of
stopping.** `/system/validate` used to answer 422 with a stringified exception,
which the editor could only render as a toast — the wrong surface, since the
problem is in the document and the findings panel is where a document's
problems are read. It answers 200 with findings now. But `/system/generate`
must still refuse, and the `unreadable-document` finding had to stop leading
with the exception and start saying what actually matters: loading *stopped*,
so nothing after it was examined and the other findings are not the whole
story. A clean-looking rest-of-report on a document that never finished
loading would be the worst outcome of the whole change.

**And the examples had been teaching a schema that is stricter than the real
one.** Canonical form wrote `"unit": ""` on an equation with no unit,
`"inputs": []` on one whose parameters are just its free variables, and
`"when": ""` on a rule that always fires. Harmless to a loader and misleading
to a reader — and the shipped examples are the closest thing the document
schema has to documentation, which is exactly the finding that started this
iteration: the evaluator learned the shape of a connection by mining
`mbsys example`. Anything in those files is being claimed to be necessary. A
test now walks every shipped document and the starter and fails on any key
written with an empty value.

**What I want falsified by a real user.**
- Whether the *filter* is the right first model. It is honest about feedback
  and it is not what most people arrive wanting to build — a thermostat or a
  debounce might teach less and land better. This is a taste call I made from
  inside the project, which is exactly the kind that is usually wrong.
- Whether stderr-for-the-tour is clever or annoying. Piping is a habit of the
  Unix-fluent, and the control engineers this is for may simply not have it,
  in which case half the introduction is invisible in a redirect they were
  told to type.
- Whether an error naming the valid keys is enough schema documentation.
  I claim it is better than a reference page because it arrives when needed;
  a reader who wants to know what is *possible* before writing anything still
  has nowhere to look.
- Degradation is whole-document: one bad block loses the whole load, so a
  document with three problems reveals them one at a time across three
  attempts. Per-item degradation would show all three at once.
- Writing a scalar where a list belongs still corrupts silently —
  `tuple("north")` becomes five one-character entries. Neither the key check
  nor the loaders catch it, because the key is right and the type is not.

---

## Iteration 43 — a check that could not have failed

**The change.** An `eventually` check with no `end` is now warned about, and
an `eventually` verdict leads with *when* it first held rather than how often.

**Who this is for.** The engineer who has to defend the tool to their team
after adopting it — and the staff engineer at a safety-adjacent company who
is looking for a reason to say no. Not the evaluator this time: someone six
months in, whose credibility is now attached to green results.

**How it was found.** A subagent given one hour as a firmware engineer with
Simulink experience built a real sensor node — three states, latching fault,
telemetry, five checks — and then *mutation-tested their own model*, setting
a debounce limit from 3 to 99 so the requirement was flatly violated. The
tool printed:

```
PASS  faults-on-stuck-sensor
      verifies REQ-FAULT: A sensor reading out of range for three consecutive
      samples latches the node into fault.
```

`validate` said `0 error(s), 0 warning(s)`. Their words: *this is the exact
failure mode that discredits MBSE inside a team, and it's the one thing this
tool must not get wrong.*

**Why this over the other four things they found.** Their report also named
the schema cliff (ten minutes of stall), no route from generated crate to
flashed board, and a demo whose closing instruction cannot be followed. Each
is a real cost. But each is a cost paid *once*, in the open, by somebody who
then decides. This one is different in kind: it is paid later, silently, by
somebody who has already decided — and when it surfaces it doesn't cost an
evaluation, it costs the tool's credibility and its champion's. A tool that
is bad at onboarding gets a shrug. A tool that says PASS on a violated
requirement gets removed, and the person who brought it in wears it.

It is also the axis this project claims superiority on. `checks.py` is
careful about vacuity in three places — an empty window fails, an anchor that
never fires fails, a check nothing ran is an error — and the module's own
comments argue the case at length. The hole was in the middle of that.

**Three of the shipped examples had it, including the flagship.** This is the
part I would not have believed without checking. `attitude.json` states
REQ-ROLL-TRACKS as *"A roll rate command is followed within 100 ms"* and its
check bounded nothing at all. Fixing the four checks meant writing the
deadlines down, which is exactly the discipline the warning exists to induce:
two of them became *anchored* as well as bounded — "the heater is on within
0.1 s of the error crossing the deadband" rather than "the heater is on at
some point in this 2.5-second run" — and one requirement's text had to become
specific enough to be checkable. Each is now falsifiable: tripling the
thermostat's deadband makes it fail in both scenarios, which it did not
before.

**The half that does more work than the warning.** A verdict that leads with
*when* makes the weakness visible without reading a finding:

```
first holds at t=0.18, and at 8 of 26 samples between 0 s and 0.25 s
```

against a requirement that says 0.2 s. A count cannot show promptness —
"holds at 37 of 100 samples" reads as substantial evidence and is equally
true of a model that held far too late. And an unbounded pass now narrows
itself in the same breath: *"though the window has no end, so this could not
have failed for being late."* That is the discipline `verify` and
`equivalence` already apply — the same evaluator singled out `NOT COMPARED —
a matrix with one row agrees with itself` as the thing that made them trust
the tool. It was applied everywhere except to the checks, which are the
results a team actually gates on.

**Also: an error that knows the answer now gives it.** `bad-field` printed
`unknown variable 'totally_bogus_name'; known: filtered, limit, node, over,
seq, state, uptime_ms` and, in the evaluator's words, taught them the whole
namespace in one line. `unknown-signal` said only that they were wrong — and
caused the ten-minute stall — with the candidate set sitting in scope one
line above. Same tool, same class of mistake, opposite behaviour. It lists
them now.

**What I want falsified by a real user.**
- Whether a WARNING is enough. It does not block generation, and a team under
  deadline pressure will ship past warnings. The argument for leaving it a
  warning is that an unbounded `eventually` is sometimes what you mean —
  "the node eventually reports at all" — and an ERROR would make that
  unsayable. I am not confident that case is common enough to matter.
- Whether the deadlines I put on the shipped examples are the ones an
  engineer would write. I derived them from the runs, which is backwards: a
  requirement's deadline should come from the system, and mine came from what
  the model already did plus a margin. That is exactly the habit the warning
  is supposed to discourage, and I could not avoid it without domain
  knowledge I do not have about a fictional thermostat.
- Whether `always` deserves a symmetric treatment. `always` with no `end` is
  the stronger reading, so it is not warned about — but `always` over a
  window where the interesting thing never happens is the vacuity the anchor
  mechanism exists for, and nothing warns when a check has neither an anchor
  nor a reason not to.
- The four things this iteration did NOT fix, in the evaluator's priority
  order: no `mbsys` on `$PATH` after the README's own quick start; `mbsys
  demo` ending with an instruction to edit a file that is not in the working
  directory; no reachable schema reference between `mbsys new` and a state
  machine (ten minutes of stall, and the single loudest complaint); and a
  generated crate with no README, no `rust-toolchain.toml` and no flash
  command, so the last mile to a board is still folklore.

---

## Iteration 44 — a model that will not run says so

**The change.** A machine no scenario fires is now reported; a warning that
was false of `check` no longer fires there; and a wrong type is diagnosed
like a wrong key instead of as a Python exception.

**First, the thing the subagent falsified: my plan.** I had a supervisor
starter written and staged — `mbsys new --supervisor`, a second template
carrying a machine — on the theory that the schema cliff from iteration 43's
report was still the wall. It is not. The same task, on HEAD, took **146
seconds and fourteen commands**, without opening the README, the examples, or
the source. Iterations 42 and 43 closed it: `unknown-key` prints every key a
position accepts, and `unknown-signal` prints every signal the model has —
including the synthesised `state:alarm`, which is precisely the thing the
previous evaluator spent ten minutes failing to guess. The starter would have
been a solution to a solved problem, and I would not have known.

Their words, unprompted: *that is a genuinely excellent property and it is
why this took 14 commands instead of 90 minutes of README grep. It is also,
as far as I can tell, undocumented — I found it by accident on my first
probe.* So the cheapest thing this iteration does is say it out loud, in
`new`'s tour and in the README: **the errors are the reference.** There is no
schema document and there does not need to be one, but nobody can use a
property they were never told about.

**What they found instead is worse than the cliff.** They finished with a
green model whose supervisor never ran, and believed a device timer drove it.
`validate` reported `0 error(s), 0 warning(s)` on a fully-formed two-state
machine that no scenario would ever tick. They only discovered it because
they ablated their own document rather than stopping at green — deleting
things one at a time to see what actually mattered. Almost nobody does that.

The failure did surface, eventually, at `check`:

```
no signal named 'state:alarm' in the trace; there is acc, err, filtered, ...
```

which reads as a misspelling in the check — the one place the fault is not.
Every other dead structure in this tool is reported: terminal states,
unreachable states, unread inputs, guardless rows, and as of last iteration
unbounded checks. The one that makes the machine not exist at runtime was the
exception. It is reported now, naming the events the machine does handle,
and the `check` message points at the cause.

**And I made the same mistake I was fixing, in the same hour.** The first
draft warned whenever no scenario fired a machine — and the flagship example
promptly failed eight tests, because *its* machine is driven by arriving
messages on a device input and exercised by `verify` against the firmware,
with scenarios that test only the block graph. "No scenario fires it" is true
of that document and is not a defect in it. That is the identical error to
`inputs-never-handed-over`: a sentence true of one half of the tool, written
as though true everywhere — and I wrote it while writing the paragraph
criticising it. It is two findings now: `checked-machine-never-driven` when a
check watches a state that cannot appear, which is certain, and
`machine-never-driven` when nothing anywhere fires it. A test pins the
example-system case so the false positive cannot come back.

**A warning has to be true of the command the reader just ran.**
`inputs-never-handed-over` told them graph outputs "stay at zero" without a
device `compute` binding. True of the firmware. False of `check`, which is
what they had just run — a model with no device at all passes checks about
its own supervisor, because the simulator hands the values over. They
believed it and spent six commands writing `device`, `compute`, `timers` and
`channels`, none of which `check` reads, to silence a warning about firmware
they had not asked for yet. This is the fifth iteration in a row where the
decisive finding came from a subagent *operating* the tool, and the second
where the defect was a sentence that was true somewhere else.

**A wrong type was the last place a Python exception reached the user.**
Three of their fourteen commands produced one, and the first —
`AttributeError: 'str' object has no attribute 'get'` for `"machines":
"BOGUS"` — actively misled them: `.get` reads as "so it wants a mapping", so
they wrote `machines` keyed by name, which is also wrong. Wrong *keys* had
had beautiful diagnostics since iteration 42; wrong *types* had none. The
repair adds no second table, which is the part I care about: a path is a list
exactly when the vocabulary has an entry for its items, so the register that
keeps the key vocabulary in step with the loaders keeps the shapes in step
too.

**What I want falsified by a real user.**
- Whether "the errors are the reference" is a defensible design or a rhetorical
  dodge. It worked twice now, on people with a terminal and time to probe. A
  team evaluating tools in a procurement process wants a schema document, and
  telling them to guess is not an answer they can put in a comparison matrix.
- Both undriven-machine findings are WARNINGs, so neither blocks generation.
  A machine driven only by a device input and never simulated is legitimate —
  the worked example is exactly that — but it is also the mistaken belief the
  evaluator ended up with. The legitimate case and the misconception have the
  same shape in the document, and the only thing separating them is whether a
  check watches a state. I think that is the right discriminator; I would like
  to see it wrong.
- Leaf lists are still unchecked. A scalar written where a list of names
  belongs still corrupts silently — `tuple("north")` becomes five
  one-character entries — because the vocabulary cannot tell a list of names
  from a list of objects. The evaluator hit the adjacent case
  (`machines[].inputs` as a list of objects) and got `TypeError: cannot use
  'dict' as a set element`, which they only decoded because they read Python.
- `device.compute.inputs` values are unvalidated: `{"reading": "zzz"}`, naming
  nothing in the document, passes `validate` and `check` clean. The key side
  is checked and the value side is not. Found by the same session, not fixed
  here.
- Still untouched, and now the oldest item on the list: the generated crate
  ships no README, no `rust-toolchain.toml` and no flash command, so the last
  mile to a board is folklore.

---

## Iteration 45 — the gate had one document inside it

**The change.** `mbsys verify` now actually verifies a timer-driven device,
and every shipped model with a device binding is inside the gate.

**What the subagent found.** A firmware engineer given forty minutes and a
notional ESP32 on the desk generated the crate for `examples/sensor-node.json`
— the timer-driven, USB-serial-JTAG example, the one that matches a real
devkit — and ran the tool's own verification:

```
FAIL behaviour  0.52s  Device agrees with the model
                       0/19 telemetry frames match the model
NOT VERIFIED (virtual device)
```

Zero of nineteen. Exit 1. On a shipped example, of the exact use case this
project chose to be about. Their remark: *I would have flashed a board and
stared at garbage.*

**Why this over the documentation gaps they also found.** Their report is
full of real omissions — the flash offset exists only in the stdout of a
command you must already have run, `cargo build` with no arguments fails with
cargo suggesting exactly the wrong fix, there is no way to watch a running
board, the generated firmware crate has no README. Every one of those costs a
newcomer time. None of them is a claim that is false.

This one is. The sentence the whole project rests on — *the generated Rust
and the model agree, frame for frame* — could not be demonstrated for any
model with a timer, which is every distributed sensor node, which is the case
the tool was pointed at. Documentation gaps lose an afternoon. A verification
gate that fails on the vendor's own example loses the argument.

**Two causes, and the first is this project's signature bug, for the fifth
time.** `DeviceRun.tick` — the oracle's model of a timer expiry, written when
timers were, carefully documented, covered by six tests in
`test_external_mode.py` — **had no caller in `verify.py`.** The script
delivered messages and never advanced the clock, so every frame the device's
timer produced was a frame the model had not predicted. Designed, documented,
tested in isolation, unreachable from the path that matters: after
`catalogue(extra=)` (32), the warning contract (35), `Timer` with no driver
(38), `find_unknown_keys` after the raises (42), and `DeviceRun.tick` now.

The second cause is subtler and I think more interesting. The host simulator
fired its timers on `Instant::now()`. So the number of ticks between two
arriving messages was a fact about how fast the harness happened to run —
unpredictable in principle, not merely unpredicted. Even with the oracle
ticking, the comparison could not have been exact. The simulator's UART was already
replaced by a pipe; its clock could be too.

**And making that the only clock was wrong, which five tests said immediately.**
A node that reports without being asked is what a timer is *for*, and the
browser's live view depends on exactly that — `test_it_reports_without_being_
asked_anything` failed, correctly. So the simulator has two clocks: the wall
clock by default, and `--clock=stream` when the caller needs the frame
sequence to be a function of the input. `verify` asks for the second; the live
view keeps the first. A lone zero is an empty frame the decoder already
ignores, so a clock pulse costs nothing on the wire and needs no second
protocol.

16/16 frames now, and all four shipped documents with a device binding
verify.

**What it cost, said out loud.** Replacing the clock buys an exact comparison
and gives up the one question a timer exists to answer. The boot stage now
reads *"the timers fire on the input stream, so their frames are exact and
their PERIOD is not tested"* — the same discipline as `NOT COMPARED — a
matrix with one row agrees with itself`, which the previous evaluator singled
out as the thing that made them trust the tool. An instrument that changes
what it measures has to change what it claims.

**The test that would have caught it.** `test_verify.py` ran the chain
against `example-system.json` and nothing else. Every shipped document with a
device is inside it now, plus a premise test that fails if none of them
declares a timer — because a suite that quietly stops covering the timer path
is the same defect one level up.

**What I want falsified by a real user.**
- Whether replacing the clock is honest enough. I believe the frames are the
  interesting content and the period is a hardware question, but somebody
  whose requirement is "the node reports at 20 Hz ± 1%" will read
  `VERIFIED (virtual device)` and want more than a footnote saying period is
  untested.
- `verify --port` against real silicon. Working through this I realised the
  change makes the real-board comparison *worse-founded*, not better: the
  harness's delimiters now imply a tick count, and a board's own timer fires
  as well, so the frame sequences cannot line up. They never could — before
  this iteration the same run mismatched for the opposite reason — but the
  tool used to report that as a confident `FAIL`. It now refuses: `NOT
  COMPARED (real device)`, non-zero exit, with the reason. That is the honest
  state of the art and it is also an admission that **the timer path is not
  verified on hardware at all**, only in simulation. Solving it properly
  means the harness reading the board's own uptime out of the frames and
  aligning on that, which is a real piece of work and not this iteration's.
  This is the thing I would most want a board pointed at.
- The documentation gaps the same session found and this iteration did not
  touch, in their priority order: no way to watch a running board (`mbsys
  monitor` does not exist, and the wire is COBS binary so a terminal is
  useless — while the generated crate contains a complete decoder no binary
  exposes); the generated firmware crate has no README, so the target triple,
  the `rustup target add` line, the build command and the flash offset are
  each somewhere else or nowhere; bare `cargo build` fails with cargo
  suggesting `cargo add esp_hal`, which would corrupt the crate; and
  `src/blocks.rs` is the one generated file with no header saying what it is.

---

## Iteration 46 — a board running your model, and a way to see it

**The change.** `mbsys watch` decodes what a running part is saying, through
the model — and `mbsys equivalence` stopped saying DISAGREE on a shipped
example, because last iteration's new option had reached one of its three
callers.

**Who this is for.** The person who has just run `mbsys verify --port`. They
are at a terminal with a cable in their hand, the board is flashed and
running, and the tool has closed the only handle on it and exited. Since last
iteration that is *worse*: `verify --port` on any model with a timer now
honestly refuses the comparison and exits non-zero, and every shipped example
has a timer. The tool leaves you in exactly the place a viewer is for.

**The finding, and it is the sixth of these.** The decoder existed. It was
written, tested, shipped, and reachable only over HTTP — `service.py`'s
`/device/live`, whose own docstring says it answers *"what is the part doing,
which is the question somebody watching a node actually has"*. The command
line never called it. The editor's **Watch it run** card had offered this for
several iterations, and the string "Watch it run" appears nowhere in the
README or in any Python file: nothing in the CLI, the quick start, or `mbsys
firmware`'s output had ever told anybody it was there.

So this is not a missing capability. It is a capability on the wrong surface,
which is this project's signature bug in its most literal form yet:
`catalogue(extra=)` (32), the warning contract (35), `Timer` with no driver
(38), `find_unknown_keys` after the raises (42), `DeviceRun.tick` with no
caller (45), and now a decoder behind a route.

**Why the browser did not already solve it.** Reaching the live view from a
terminal costs the service extra, a server process, a secure context, a
Chromium-family browser, a `requestPort()` gesture, and loading the document —
six preconditions to read six numbers — and the page then holds the port
exclusively, so it is mutually exclusive with the workflow the user is in. It
is also not pipeable, not loggable over ssh on a bench machine, and not
assertable in CI. A capability is worth what its least convenient surface
makes it worth.

**The part that is actually the product.** `state=nominal`, not `state=1`. A
telemetry field carrying the runtime variable `state` is an index; the
document knows the index is called `nominal`. Decoding alone is table stakes
— any script with the wire format can do it. Naming the value is the thing
only the model can do, and it is the entire argument for watching a device
through this tool rather than through `screen /dev/ttyUSB0`, which in any
case shows COBS-framed binary. Both surfaces share one decoder and both name
the states now.

It works with no board: without `--port` it listens to a host build of the
same firmware, which is what makes it demonstrable to somebody deciding
whether to buy hardware at all, and testable here.

**And I had half-wired my own last iteration.** `mbsys equivalence
examples/sensor-node.json` reported DISAGREE — the host substrate ran the
simulator on its wall clock and the browser substrate flashed over a bridge
that did the same, while the oracle ticked per frame. Iteration 45 gave the
simulator a deterministic clock and passed the flag in `verify` only; it has
three callers. All four realisations agree now, on all four shipped
documents. To be accurate about the history: this was not a regression I
introduced — at `HEAD~1` it was a three-way disagreement and my change made
one more row agree — but it was mine to finish and I did not.

**What I want falsified by a real user.**
- Whether `--format fields` is the right default. I chose a flat
  `name=value` line because it greps and eyeballs; a redrawn table is
  prettier and unpipeable, and I would rather be wrong about prettiness.
- Whether people will find `watch` now. `firmware` and `verify` print it,
  `demo` lists it, and it is in `--help`. That is four signposts for a
  command whose absence nobody complained about, because you do not miss what
  you never knew to look for.
- `--port` is untested against real hardware. The virtual path is exercised
  end to end; `SerialLink` open, `reset(into_bootloader=False)` and read are
  not. This is the second iteration running where the hardware half is
  reasoned about rather than run.
- Still untouched from the same session: the generated firmware crate has no
  README, so the target triple, `rustup target add`, the build command and
  the flash offset are each somewhere else or nowhere; bare `cargo build`
  fails with cargo suggesting `cargo add esp_hal`, which would corrupt the
  crate; `src/blocks.rs` is the only generated file with no header saying
  what it is; and README:1789 claims a `rust-toolchain.toml` that RISC-V
  parts do not get.

---

## Iteration 47 — the crate is a handover, not a listing

**The change.** The generated firmware crate now carries a `README.md`, a
cargo `runner`, and a header on the one file that lacked one.

**The experiment.** Previous iterations sent evaluators at the *tool*. This
one sent one at the *artifact*: `mbsys firmware examples/sensor-node.json -o
/tmp/handover/fw`, then a hard rule — no reading this repository, no README,
no source, no running the generator again — and one instruction, "get it on a
board." That is what actually happens when somebody generates a crate and
hands it to a colleague, and nobody had ever tested it.

Their verdict is the whole iteration:

> this crate documents its own concurrency, numerics, framing and failure
> modes better than most production firmware, and then says nothing
> whatsoever about how to put it on a chip. Every hard question I had was
> answered except the easy ones.

**What that looks like in practice.** The first thing anyone types produced
eight errors headed `cannot find module or crate esp_hal` — and cargo's own
help suggested `cargo add esp_hal`, which would move the dependency out of the
target-gated table and destroy the exact property a manifest comment two lines
away exists to protect. A junior engineer follows that advice and then spends
an hour watching esp-hal fail to compile for x86_64. The second error,
`unwinding panics are not supported without std`, points at nightly and
`-Zbuild-std`, none of which is the problem. **The word "target" appears
nowhere in the failure.**

The build command existed only as prose inside a comment, with the triple
written `<chip>` and never substituted. The flash offset was nowhere. And
`.cargo/config.toml` — six lines, configuring the target — omitted the single
line that would have turned the entire exercise into `cargo run`.

**Why this is a PMF item and not a documentation chore.** The person who
receives this crate is not the evaluator. It is the colleague, the CI job, the
engineer who inherits the project — the people who decide whether a tool
*stays* adopted. The evaluator can always ask the tool. They cannot.

**The rule I took from it.** A generated artifact carries what the generator
knows and the reader cannot recover. Every line of the new README is data that
was already in hand and being discarded: the target and offset from the chip
table, the cable trap chosen by the model's `interface`, the byte offsets from
the message type, the state names from the machine. Nothing is typed twice —
an offset written into prose is a second thing to keep right and it will be
wrong first.

**The nicest part, and it was free.** "What a healthy board looks like" is
three frames produced by asking the same device oracle that `verify` compares
the real part against. The README's expected output and the verification's
expectation are one computation. The evaluator had worked that signature out
by hand and called it *"exactly what you need to tell working from hung in the
first 30 seconds"*.

**And one trap that deserved naming.** `state = 2` looks completely
reasonable: the machine has two states so `STATE_COUNT` is 2, `node` is
hardcoded to 2, and `node` sits one byte earlier. Off-by-one on the
channel-index prefix therefore yields a *plausible* wrong answer rather than
an obvious one. No document listed offsets including that prefix. The table
now does, and says outright that there is no state 2.

**What I want falsified by a real user.**
- The whole README is generated and therefore untested against reality. I have
  no board, so `cargo run` → espflash → a part is a path I have reasoned about
  and not walked. If espflash's argument order or the two-socket advice is
  wrong, the README is confidently wrong, which is worse than silent.
- Naming `espflash` in `.cargo/config.toml` is the first time this project
  puts a specific external tool into a generated file. It is consistent with
  the rule that the ESP firmware crate may be ESP-specific, and it is still a
  dependency on somebody else's CLI staying stable.
- The evaluator also found that `src/channels.rs` documents UDP ports and
  participants this build does not implement, and spent real time hunting for
  a Wi-Fi bring-up that is not there. The README now says to ignore it; the
  honest fix is for the generated comment to scope itself to what the binary
  actually does, and I did not do that.
- `hal.rs::I2cLink` is generated and instantiated by neither binary. Nothing
  explains why it is there.
- Still open: `mbsys demo`'s closing instruction names a file that is not in
  the working directory; sub-command `--help` has no descriptions;
  `device.compute.inputs` values are unvalidated; leaf lists are untyped.

**A note on the session.** This iteration was researched, then blocked for a
turn: the shell died session-wide, including in a subagent with a fresh one.
The cause was `EDQUOT` — a filesystem quota exhausted, largely by cargo build
trees I had left in the scratchpad across earlier iterations. Freed 2.2 GB of
my own leavings and it recovered. Worth recording because the failure looked
like a broken tool and was in fact my own housekeeping.

---

## Iteration 48 — a name that refers to nothing

**The change.** Six rules, all one idea: a string in the document that names
something must resolve, and a number that means a rate must be one.

**Who this is for.** The team six months in, not the evaluator. Everything
here is invisible until it is expensive.

**How it started.** `device.compute.inputs` maps a graph input to a field it
reads. Misspell one and:

```
$ mbsys validate node.json
0 error(s), 0 warning(s)
$ mbsys check node.json
3/3 judgement(s) passed across 2 scenario(s)
$ mbsys verify node.json
FAIL generate   generator raised StopIteration
```

Three gates; the only one that noticed said `StopIteration`. The sources
*were* checked — against the fields of the message that raises the compute.
When a **timer** raises it, which is what a sensor node does, there is no
such message, so the check was skipped. The runtime reads
`retained.get(source, 0.0)`, so the right namespace is the union of the
fields of every message the device subscribes to — a namespace the code
generator knew and searched, and the validator did not.

**Then a subagent swept for the same shape and found a worse one.**
`device.tuning` was validated **nowhere**. A misspelled channel emits no
handler; a misspelled field key matches nothing; a target without a dot is
dropped by `targets()`. The device accepts the channel, publishes it,
documents it, and ignores every frame written to it. Somebody turns a knob on
a running fleet and nothing moves.

That one is worse than the one I set out to fix in a specific way: it is
invisible to `verify` **against real hardware**. `DeviceRun.apply_tuning`
uses the same channel guard, the same `targets()` and the same silent skip,
so the oracle and the generated Rust are wrong identically and the frames
agree. The project's central claim — the generated code is checked against
the model rather than trusted — is structurally unable to see it. That is the
second instance of the shape `clamped_in` exists for, and it means faults
where both halves read the same unvalidated string can only ever be caught by
inspection, never by comparison.

**Why I widened the iteration rather than shipping one rule.** Fixing
`compute.inputs` and leaving `tuning` unvalidated would have been precisely
the half-application I have spent five iterations criticising. And that is
the pattern, stated plainly: `timers[].hz <= 0` was refused while `baud` and
`rate_hz` were not; duplicate check, scenario, block, channel and machine ids
were refused while requirement ids were not; `compute.inputs` was checked on
one of the two ways a compute can be raised. Each rule was written once,
correctly, and left unapplied to its siblings — and every gap was silent.

**What I asked the sweep and what it answered.** I asked specifically whether
validating leaf-list element types would help, since that has been on the
standing list for four iterations. The answer was a useful no: of thirteen
silent findings it would fix **one**. Everything else in that class is
already loud — just humiliating, because a string where a list of names
belongs produces `publishes to 's'`, `publishes to 'e'`, `publishes to 'n'`
and eleven more. So it is a message-quality job, not a soundness one, and I
have stopped calling it the latter.

**What I did not fix, and it is the more interesting half.** The sweep's
remaining findings are about the *semantics of checks*, and I do not think
they have clean answers:

- `"a": true` on a filter coefficient makes `y += 1.0 * (u - y)` — the
  low-pass is gone — and the check named `smoothed`, verifying a requirement
  whose text is *"The reported value is smoothed, not raw"*, reports PASS
  with the raw signal's own range beside it. Green, false, and false in
  exactly the sentence the requirement states.
- A check may be narrowed to the one scenario where the interesting thing
  cannot happen. `hot` is then covered by nothing and the tool says nothing.
  It already knows how to say "a check nothing ran is not a check that
  passed"; it has no way to say "a scenario nothing checks is not a scenario
  that passed."
- `x == x` passes. `condition-ignores-its-signal` fires only when `x` is
  absent, so a tautology slips through the middle of it.
- A telemetry field can silently saturate: `state` is a `u8` fed
  `uptime_ms`, generating `as u8`, which pins at 255 after a quarter of a
  second. Caught only at runtime by `clamped`, so a CI job running
  `validate` + `check` never sees it. The shipped example already maps an
  unbounded counter into a `u16` that saturates after 55 minutes.

**What I want falsified by a real user.**
- Whether `unknown-node` should be an ERROR. It is the strictest thing here:
  a document with a `node` that is not in `channels.nodes` may be someone
  mid-edit, and I have made that unbuildable rather than merely warned about.
- Whether the tuning rules are too strict for a document that binds a device
  before the graph exists. Every shipped example survives, which is the only
  evidence I have.
- The hardware-unverified pile has not shrunk and now has a fourth entry:
  `mbsys watch --port`, the timer path on a board, the generated README's
  flashing advice, and now the claim that a *correct* tuning binding actually
  moves a parameter on a running part. Every one of those is reasoned about
  and not run. I raised this with the user directly at the end of iteration
  47; it remains the largest single risk in the project and I cannot retire
  any of it myself.

---

## Iteration 49 — which of your requirements are load-bearing

**The change.** `mbsys mutate`: change the model on purpose, one small way at
a time, and report which checks noticed.

**Who this is for, and why it is different from the last seven iterations.**
Everything since 42 has been defensive — closing ways the tool could be
silently wrong. This is the first one that is an *argument for switching*
rather than the removal of a reason not to. A team on Simulink has coverage
tools; MathWorks ships Simulink Coverage, Design Verifier and a Model Testing
Dashboard. None of them asks whether your assessments would catch a mutated
model. Model-level mutation for Simulink exists essentially only in academia.
At the code level teams do pay for this — Razorcat TESSY sells it as reducing
review labour for functional safety, Synopsys Certitude has sold it into chip
verification for a decade — and ISO 26262's fault-injection definition
explicitly includes "introducing code mutation".

**Why it is buildable here and not elsewhere.** I would not have started this
without the subagent's assessment, and the decisive point was one I had not
thought of. Mutation testing usually dies on *equivalent mutants*: a mutant
that changes no observable behaviour cannot be distinguished from one the
tests merely missed, and each one is a human adjudication. The measured rate
on the 71-block model here is 37%, at the high end of what the literature
reports for real code. That would normally be fatal.

It is free here. A trace is the model's **complete** observable behaviour and
the simulator is deterministic, so "did this change anything" is `==` on two
dicts of floats. And the two buckets are not signal and noise — they are two
findings with two different fixes:

- **survived** — behaviour changed, everything stayed green. Write a check.
- **not exercised** — the trace is byte-identical. Write a *scenario*.

The 80 unexercised mutants on `attitude.json` say that no scenario ever
drives the deadbands or reaches the integrator clamps, so `REQ-NO-WINDUP` is
verified by runs that never wind up. That is a true and useful thing to be
told, and it falls out of the triage rather than being a separate feature.

**It found two real faults in a shipped example on its first run.** The check
named `smoothed`, verifying *"The reported value is smoothed, not raw"*, was
`x <= 40.0` on a signal peaking at 20 — a bound the **raw** signal satisfies.
And negating the alarm's guard, so the alarm rises when the reading is
*below* the limit, left every check green: `REQ-ALARM` said when the alarm
must rise and never that it must stay down. Both are now fixed, the second by
writing the requirement the tool said was missing. 50% → 62% → 75%.

**What I checked before believing the cheap answer.** I asked the assessment
to argue the other side, and it did, with measurements. Cone-of-influence
coverage on `attitude.json` says **100%** — every block is upstream of a
watched signal — while the suite constrains 16% of the design. A cheaper
proxy I would have been tempted by, per-check "headroom" over the existing
trace, scores the weak `smoothed` check as *excellent* in the `hot` scenario,
because a pass-through asymptotes to 40 exactly as the filter does. Static
analysis of the condition cannot substitute for perturbing the model.

**Three prerequisites, each a bug in its own right.** `single()` rounded to
`f32` by packing, which *raises* past the range, so a diverging model gave an
`OverflowError` traceback — while Rust's `as f32` saturates to an infinity.
The oracle was not modelling `f32`, it was modelling `f32` plus an exception:
a disagreement with the generated code in the one direction this project
cannot afford. Then `x <= 40.0` is true of `-inf`, so a diverged run reported
PASS with `[-inf, 0]` as its evidence. And a parameter written `true` became
`1.0` — `float(True)` is — which on a one-pole filter is a pass-through, so
the filter was gone and the document did not say so.

**What I want falsified by a real user.**
- Whether 16% on `attitude.json` reads as "this tool is telling me something"
  or as "this tool is calling my work bad." The assessment was clear that
  teams buy this framed as evidence for an auditor and resent it framed as an
  indictment, and I have made no attempt at that framing beyond the word
  "advisory" and defaulting `--fail-under` off.
- The mutation operators are a guess. Doubling, halving, zeroing, negating
  and setting to one are what I would try by hand; whether they are the
  perturbations that correspond to real modelling mistakes is exactly the
  thing I cannot know from here.
- 16 s for 250 mutants with `--jobs 8` is fine before a PR and much too slow
  on save. There is no caching and no incremental re-run.
- I strengthened two shipped checks because mutation said they were weak.
  That is the tool working, and it also means the example now scores better
  partly because I tuned to the metric. A real user's model is the only
  honest test of whether the score means anything.
- The hardware-unverified pile is unchanged at four items and remains the
  largest single risk. Raised with the user after iteration 47.

---

## Iteration 50 — the supervisor no scenario could reach

**The change.** A scenario can schedule events (`raises`), not just repeat
one — and the worked example gained the five requirements it was missing.

**How it started.** I pointed last iteration's `mbsys mutate` at every shipped
example. The spread: thermostat 81%, mesh 100%, sensor-node 75%, attitude
16%, and **the worked example 28%** — the model `mbsys demo` runs and `mbsys
example` prints, the first thing anyone sees. Its proportional gain could be
**zeroed** and its integral gain **negated** with every check green.

Reading the survivors made the gap obvious in a sentence: the example's three
requirements are a safety envelope (`|command| <= 1`, guaranteed by the
`Saturate` block, so no gain change can break it), a sign check, and "produces
*a* command". **It verified that the controller is safe and never that it
controls.** Two requirements fixed that — an immediate proportional response,
and a standing error being integrated past what proportional action alone
gives — and the score went 28% → 72%.

**Then the interesting part.** Every remaining unexercised mutant was the
state machine. All four guards could be forced true, forced false, negated or
relaxed, and no run distinguished any of it. I assumed the example was lazy.
It was not: **a scenario could name exactly one event**, raised every step,
and `hatch` starts `closed`, needs `cmd_open` to reach `opening`, then needs
tick after tick to travel. There was no way to write that scenario. The half
of this tool that competes with Stateflow was structurally unreachable from
`check`, and had been for fifty iterations.

So `event` is now the clock and `raises` is the operator pressing a button.
Two scenarios follow immediately: commanding the hatch open, and commanding
it open while the control law is pinned against its limit — which is the jam
the supervisor exists to detect, and which no run had ever reached. Three
requirements went with them, including the converse nobody writes: *a hatch
that is moving normally is never faulted*. 28% → 72% → 83%, and unexercised
mutants fell from 19 to 3.

**One of my own new checks was immediately too tight, and `mbsys review`
said so.** The first `integral-term-acts` demanded the command exceed 0.9
within 0.4 s, which conflates proportional and integral contribution: retuning
the gain by 4% — the most ordinary edit there is — broke it, and the review
gate went red on a change no reviewer would question. The fix was to test the
thing only integral action can do, reach the actuator's limit, over a window
wide enough to survive a retune and narrow enough to catch the integral being
halved. A check that fails on ordinary edits is a check a team turns off.

**What I want to be honest about.** I tuned to my own metric. The score
improved because I wrote checks aimed at the mutants that survived, which is
the intended workflow but is also exactly how a metric stops meaning
anything. Two defences: every requirement I added is one a reviewer would say
was missing without ever seeing the score, and the capability gap — a
supervisor that cannot be exercised — is real whatever number you attach to
it. A third-party model is still the only honest test.

**And the editor got it too.** The reachability register failed the build the
moment `raises` existed, which is what it is for. Deferring would have put
the capability on the CLI only — the "capability on the wrong surface" bug I
named in iteration 46 — so the scenario card has a Raises table.

**What I did not do.** `attitude.json` is untouched at 16%. The subagent I
sent to review it as a control engineer stalled without reporting — the third
stall this session — and I am not going to invent flight-control requirements
without domain review. Its 80 unexercised mutants still say no scenario drives
the deadbands or reaches the integrator clamps, so `REQ-NO-WINDUP` remains
verified by runs that never wind up. That is now a documented, reproducible
finding rather than a hidden one, which is worth something but is not a fix.

**What I want falsified by a real user.**
- Whether `raises` is the right shape. A list of `(time, event)` is the
  simplest thing that works; a real test sequence may want conditions
  ("when `pos > 0.5`, command close") rather than times, and I have no
  evidence either way.
- Scheduled events fire before the periodic one, which is the order a device
  sees. I could not make that observable in this model — `dispatch` fires at
  most one transition, so a command and a tick in the same period do not
  compose — so the comment states the order without claiming a consequence,
  and the test asserts only the timing. If a machine exists where it matters,
  the semantics deserve a decision rather than an implementation detail.
- The hardware-unverified pile is unchanged at four items.

---

## Iteration 51 — three deliverables, and two answers from the user

The user settled two questions that had been open for several iterations:
invest in real requirements for `attitude.json` rather than labelling it a
demo, and yes, there is a board, so write the bring-up script. Both were done
with subagents, alongside an unrelated third task.

### `attitude.json`: 16% → 100%

A subagent working as a flight-control engineer added 17 requirements, 10
scenarios and 72 checks. Verified: 296 judgements across 13 scenarios, and
every mutant that changes behaviour is now caught.

The number is not the point. Writing the requirements found things wrong with
the **model** that no amount of checking the existing ones could have:

- **The anti-windup is not anti-windup.** The `Saturate` sits *downstream* of
  the `Integrator`, so the accumulator state is unbounded — measured at 8.0
  against a clamp of 0.3 and growing with hold time. It leaves a permanent
  +0.027 motor bias after the stick is centred, and 0.712 s of stuck integral
  after a full reversal. The old `REQ-NO-WINDUP`'s only check was
  `fabs(roll_iclamp) <= 0.3` on a block that *is* a `Saturate(-0.3, 0.3)` —
  the check restated the block's own parameter and was structurally incapable
  of failing.
- **The mixer has no desaturation.** With throttle 1.0, roll and yaw hard
  over and **pitch commanded exactly zero**, a full-scale pitch differential
  appears. Each motor is clipped independently, so at the rail the achieved
  moments are not the commanded ones.
- **`yaw_d.k` is `-0.0`.** The whole yaw derivative path is dead code, and it
  is the root cause of all six mutants still not killed. No scenario or check
  can fix that; either delete the path or give it a gain.
- **There is no plant.** `roll_gyro` is an exogenous input, so the loop is
  open. A 100% mutation score here is not airworthiness evidence and the
  document now says so.

The mixer matrix itself is correct and textbook — the four (roll, pitch) sign
pairs are the four distinct corners, the yaw column is constant on each
diagonal, and the columns are orthogonal and sum to zero. But the layout it
implies (m1 rear-left, m2 rear-right, m3 front-right, m4 front-left) matches
**none** of Betaflight, PX4 or ArduPilot's numbering, and the document states
no frame convention at all. So the signs cannot be certified: they are right
for exactly one layout, and that layout is undocumented and unusual. That is
recorded as a finding rather than papered over.

**And I immediately tuned too tight, twice, which is worth recording.** The
first settled-demand envelopes were three significant figures of the model's
current output, so a 10% retune of a gain broke two review tests — the same
mistake as iteration 50's `integral-term-acts`, one iteration later. Widening
them to a real tolerance band cost six mutants, which turned out to be the
*integral* gains: `roll-integral-authority` is an upper bound and cannot see a
gain **reduced**. Bracketing it from below restored 100% while keeping the
band wide enough for an ordinary retune. The lesson that keeps recurring: a
bound in one direction is half a requirement.

### The hardware bring-up script

`HARDWARE.md` — nine steps, about twenty minutes, testing all four
never-verified claims on one `sensor-node.json`, which happens to exercise
every one of them at once (esp32c3, USB-serial-JTAG, a 20 Hz timer, and a
tuning binding). Every expected output is quoted from a real virtual run, and
the two steps that are *supposed* to look like failures say so up front.

**It found a bug by reading, before anyone plugged anything in.** `mbsys
watch --port` built its `SerialLink` exactly as the flasher does and then
called `reset(into_bootloader=False)`. Opening a serial port asserts DTR and
RTS by default; on a bridge board that pair is wired to IO0 and EN so opening
it *is* a reset, and on a native USB-serial-JTAG part the reset takes the
whole USB device down and kills the handle `watch` is holding. A listener must
do neither. It now opens with the control lines deasserted and resets nothing.

And a second: `mbsys verify --port /dev/does-not-exist --no-build` printed
`VERIFIED (none device)` and exited **0**, two lines above "Nothing was
connected, so nothing ran". A run that never reached a device compared
nothing; it now says `NOT COMPARED` and exits 1. That is the same vacuity
rule this project enforces everywhere else, missing from the one command
whose whole job is to be believed.

### What I want falsified

- The whole attitude requirement set is a subagent's control-engineering
  judgement that I am not equipped to referee. Several thresholds are
  descriptive rather than prescriptive and say so in their own text, but a
  real flight-control engineer should read `REQ-WINDUP-RECOVER` in particular
  — its 0.75 s is the measured behaviour of a design the same review calls
  broken.
- The bring-up script is written against a board I do not have. If the two
  fixes above are right, step 5 passes; if they are not, step 5 is the thing
  that says so.
- The hardware-unverified pile is unchanged in substance until somebody runs
  the script. What has changed is that running it is now a twenty-minute
  copy-paste rather than a research project.

## Iteration 52 — the strongest card is not the one being played, and the check behind it did not check

Run as a product–market-fit review rather than a feature: six parallel agents
(a sceptical newcomer, a scope inventory, a Simulink-shop controls engineer, a
competitive sweep, and two builders), then reproduction of every claim before
acting on it.

Three findings. The first invalidates a bet, the second falsifies a claim, the
third is the one that would have lost a deal.

### 1. "Models are text that survives review" does not differentiate

This document has called it "the strongest card and it is real today" since
iteration zero. The competitive sweep says it is real and it is not a card.

- **SCADE** ships `.xscade` (XML, one file per operator), an editable textual
  `.scade`, and a semantic Diff Analyzer. **Scade One is all-text.**
- **ASCET** stores `.esdl`/`.bd`/`.app` as text **with layout in a separate
  file** — precisely the invariant `DESIGN.md` argues for. A shipping
  commercial product independently reached this project's most load-bearing
  design decision, which is worth citing *as validation* rather than treating
  as a gap in the field.
- Modelica and Dyad are text too.

So the `.slx` merge complaint is real and the answer to it is not scarce.
Worse, no case study could be found of any team leaving Simulink *over* merge
pain specifically. The wedge as written rests on a complaint nobody has been
observed acting on.

**What is actually scarce**, from the same sweep: nobody generates Rust.
Rhapsody, Sparx, PTC Modeler, itemis CREATE and Cameo emit C/C++/Java/Ada/C#
and no Rust. The single commercial statechart tool that emits Rust —
SinelaboreRT — carries its own caveat that the backend is work-in-progress and
never mentions `no_std`. There is no qualified Rust code generator from anyone,
at any price.

And the reason that matters is structural rather than a gap somebody will
close next quarter:

> Every major vendor converged on the same answer — generate C, wrap it in
> Rust. MathWorks shipped FFI bindings in R2026a. Ansys published a position
> paper arguing SCADE and Rust are complementary. AUTOSAR's Rust bindings are
> manual by design. **But in that architecture SCADE Design Verifier treats
> imported code as free variables with types collapsed to int64/uint64/
> float64, and SLDV reasons about the Simulink model rather than the imported
> code.** The proof stops exactly at the Rust boundary — over precisely the
> code you chose Rust for.

Ferrocene has held ISO 26262 ASIL D since November 2023. The stated blocker
was "no qualified Rust toolchain"; the prerequisite arrived, and the industry's
response was an FFI seam its own verification tools cannot see across.

**Positioning to use:** *this is SIL/PIL for Rust, and the only thing that
keeps the proof when the language changes.* **Positioning to delete:** "your
model is text you can diff."

### 2. `verify` did not verify the control law

The headline claim — "the code generated from it is checked against the model
rather than trusted" — was false for the block diagram, which is the half a
control engineer comes for. Reproduced twice, independently:

    untouched generated code   -> 10/10 frames match, verdict=PASS
    [every Gain -> 999.0, subtraction reversed]
    SABOTAGED generated code   -> 10/10 frames match, verdict=PASS

`verify` synthesises its own stimulus in `default_script`/`_satisfy`. For the
worked example that drives `current_ma` — the one telemetry field carrying the
graph's output — to **0 in all ten compared frames**. The document's own
`scenarios`, the ones every requirement is judged over, were never fed to the
generated code at all. Ten frames of zero matched ten frames of zero.

It held for the state machine and the channel codecs. It was false, and
plausible-looking, for the arithmetic.

Two smaller instances of the same species, found alongside:

- `_is_repeatable` has a five-line docstring describing a condition and a body
  of `return True`.
- `mbsys mutate` printed `100% ... were caught` directly above a `SURVIVED`
  entry. `{score:.0%}` rounding 244/245, in a tool whose pitch is that nothing
  passes quietly.

**Fixed:** `differential.py` + `mbsys check --against-generated` drives the
compiled crate with the document's own scenarios and compares **f32 bit
patterns**. On `attitude.json`: 13 scenarios, 6600 steps, 7 signals, exact.
Sign-flipping all 21 `Gain` constants in the generated Rust now fails 10 of 13
scenarios and names the divergence — `roll-step step 25: roll_demand expected
3d8f5c29, got bd8f5c29`, the sign bit. A run where nothing moved fails too,
because agreement over a flat line is exactly the defect that shipped.

### 3. The product was unreachable

The newcomer never got in. `pip install -e .` — the first command in the
README — fails on NixOS, on pipx-only setups and under PEP 668, and `mbsys` is
then not on PATH for the line after it. The working invocation was at line 458
of 2901. The demo's own closing instruction pointed at a file not in the
working tree. The documented bare-interpreter test run **errored**, under a
paragraph claiming nothing here fails when a dependency is absent. The README
said 652 tests; there were 952.

Underneath all of that, first value is genuinely good: 4.2 s warm, 28.8 s cold,
and the two best artefacts in the repo — `review`, which diffs *behaviour* and
names the requirement a change broke, and `equivalence` — were one-line rows in
a table.

### What was cut

`multi-target-rs`, a 2,134-line Rust project scaffolder sharing the tree: zero
importers, zero README lines, 8 of 77 commits — and the only thing `make
coverage` measured, so the project published a coverage artefact for code that
was not the product. It also owned two of four CI jobs. Removed, along with the
`model`/`requirements`/`validate`/`io`/`cli` core that `checks.py` superseded:
requirements there are judged over scenarios that actually run.

Also added the `LICENSE` file that `pyproject.toml` and the README had both
been claiming for 77 commits. An MIT claim with no text to point at is not a
licence, and it is the first thing a team's legal review asks for.

### What I want falsified

- **The repositioning.** It rests on one sweep whose web-search budget ran out
  mid-research, so every "could not find" means *not found by these routes*.
  The claim that SCADE DV and SLDV go blind across an FFI boundary is from
  vendor documentation and deserves a practitioner's contradiction.
- **Whether `--against-generated` should be the default.** It is a flag today
  because `check` is the model's gate and should not need a toolchain. But a
  gate nobody turns on is the state this iteration exists to fix, and the
  argument that made it a flag is the same shape as the one that left the old
  check unable to fail.
- **The block catalogue is the adoption blocker, not verification.** The
  controls engineer would not ship on it: no block can have state *and* direct
  feedthrough (`blocks.py:105-115`, `graph.py:472` evaluates `output_expr`
  against an empty input dict), so no rate limiter, no hysteresis, no IIR with
  a non-zero direct term. One output per block. No arrays, so no lookup table.
  No fixed-point. Verification was the credibility bug; this is the one that
  decides whether anyone can use it, and it is untouched.
