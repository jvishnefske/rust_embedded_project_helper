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
