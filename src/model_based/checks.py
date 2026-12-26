"""Requirements, and the checks that verify them against a trace.

Everything else in this project answers "does the code match the model". None
of it answers "is the model right", and the two are not the same question. A
control law can be generated faithfully, flashed bit-exactly, and confirmed
frame-by-frame against a device, and still overshoot by forty percent.

A check is an expression over a trace, in the model's own language, with `x`
for the sample of the signal it watches and `t` for that sample's time:

    {"id": "settles", "verifies": "REQ-SETTLE", "signal": "sat",
     "start": 0.5, "expect": "abs(x - 0.05) < 0.002"}

A condition may also name any other signal of the model, so that a relation
between two of them is sayable -- which is most of what a real requirement
is. A model input `setpoint` is `in_setpoint` and a machine state `heating` is
`state_heating`, matching the parameter names the generated `step` already
takes; a block or a model output is its own name:

    {"id": "tracks", "verifies": "REQ-TRACK", "signal": "command",
     "expect": "x * (in_setpoint - in_measured) >= 0.0"}

The verdict then reports the range of EVERY signal the condition read, not
just the watched one. One signal's range is not evidence for a condition about
two: a tracking check that held over a run where the setpoint never left zero
is the same theatre as a limit of one verified by a run that never went past a
tenth of it.

It must hold at every sample in its window. That is a deliberately small idea:
it needs no new language, it reads the same in a document as in a browser, and
it produces the one artifact a team evaluating this actually needs -- an exit
code.

A check whose window catches no samples FAILS. Vacuous truth is the most
dangerous result a verification tool can return, because it is indistinguishable
from success in every summary that counts passes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from model_based.expr import CONSTANTS, FUNCTIONS, ExprError, evaluate, parse, typecheck
from model_based.expr import variables as expr_variables
from model_based.findings import Finding


@dataclass(frozen=True)
class Requirement:
    """What the system must do, in the words of whoever wants it."""

    id: str
    text: str


@dataclass(frozen=True)
class Anchor:
    """When a window starts, said as something that happens rather than a clock.

    A window pinned to absolute time detaches from the thing it was written
    about the moment the stimulus changes -- and it detaches quietly. Start
    the thermostat one degree warmer and the heater never turns on; a check
    reading "from 0.85 s, not heating" is then green over a run where nothing
    it was about ever occurred.
    """

    signal: str
    holds: str

    def describe(self) -> str:
        return f"{self.signal} first satisfies `{self.holds}`"


@dataclass(frozen=True)
class Check:
    """One condition over a trace, and the requirement it verifies.

    `signal` is the one bound to `x`, and it chooses the window. A condition
    may also name any other signal of the model directly -- `in_setpoint` for
    a model input, `state_heating` for a machine state, a block by its id --
    which is what makes a relation between two signals sayable at all.
"""

    id: str
    signal: str
    expect: str
    #: What the window is relative to. Without one, `start` and `end` are
    #: absolute times; with one they are offsets from when it first holds.
    after: Anchor | None = None
    #: `always` is every sample in the window; `eventually` is at least one,
    #: which is what "reaches ready within 200 ms" means and what a
    #: for-all check cannot say.
    mode: str = "always"
    verifies: str | None = None
    start: float = 0.0
    end: float | None = None
    #: Which scenarios this applies to. Empty means all of them, because a
    #: requirement that only holds under conditions you remembered to list is
    #: not the requirement anyone meant to write.
    scenarios: tuple[str, ...] = ()

    def window(self) -> str:
        if self.after is None:
            if self.end is None:
                return "from 0 s" if not self.start else f"from {self.start:g} s"
            return f"between {self.start:g} s and {self.end:g} s"
        since = f"after {self.after.describe()}"
        if self.end is None:
            return since if not self.start else f"from {self.start:g} s {since}"
        return f"between {self.start:g} s and {self.end:g} s {since}"


#: The two names a condition always has: the sample of the signal it watches,
#: and that sample's time.
SAMPLE = ("x", "t")


def alias_for(key: str) -> str:
    """How a condition spells one trace key.

    A trace names a model input `in:setpoint` and a machine state
    `state:heating`, and a colon is not an identifier -- the expression
    language could not say either, so a condition could only ever be about
    the one signal bound to `x`.

    The underscore spelling is not invented here. `codegen.py` already emits
    `in_setpoint: f32` as the generated `step`'s parameter, so a check and the
    firmware use the same word; and `composite.py` already joined an instance
    to an inner block the same way, for the same reason -- it stays an
    identifier, which is what a name has to be in all three renderings.
    """
    for prefix in ("in:", "state:"):
        if key.startswith(prefix):
            return prefix[:-1] + "_" + key[len(prefix):]
    return key


def namespace(keys) -> dict[str, str]:
    """Expression name -> trace key, for every signal a condition may read."""
    return {alias_for(key): key for key in keys}


def reserved_clash(name: str) -> str:
    """Why a signal of this name could not be referred to, or "" if it can."""
    if name in SAMPLE:
        return ("`x` is the sample of the signal a check watches and `t` is "
                "its time, so a condition naming this would mean the sample")
    if name in CONSTANTS:
        return (f"`{name}` is a constant of the expression language, so a "
                f"condition naming this would silently get its value and "
                f"report nothing wrong")
    if name in FUNCTIONS:
        return f"`{name}` is a function of the expression language"
    return ""


@dataclass(frozen=True)
class CheckResult:
    id: str
    ok: bool
    message: str
    samples: int = 0
    failed_at: float | None = None
    failed_value: float | None = None
    verifies: str | None = None
    #: What the watched signal actually did over the window. A passing check
    #: says nothing on its own -- a limit of one, verified by a run that never
    #: took the signal past a tenth of it, is theatre -- so the range the run
    #: exercised is reported next to the verdict rather than left implicit.
    low: float | None = None
    high: float | None = None
    #: The same, for every signal the condition read. A check that relates two
    #: signals is not evidenced by one of them: "the output tracks the
    #: setpoint" passing over a run where the setpoint never moved is the same
    #: theatre `low`/`high` was written against, one signal along.
    ranges: dict[str, tuple[float, float]] = field(default_factory=dict)
    #: The signal this watched. A verdict that does not say what it was about
    #: cannot be put next to the trace it came from.
    signal: str = ""
    #: When an `eventually` check first held. The requirement behind such a
    #: check almost always names a deadline, and this is the number that
    #: deadline is compared against -- so a report that omits it leaves the
    #: reader to infer promptness from a count that cannot show it.
    first_at: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "ok": self.ok, "message": self.message,
            "samples": self.samples, "failed_at": self.failed_at,
            "failed_value": self.failed_value, "verifies": self.verifies,
            "low": self.low, "high": self.high, "signal": self.signal,
            "first_at": self.first_at,
            "ranges": {name: list(pair) for name, pair in self.ranges.items()},
        }


def check_from_dict(raw: dict) -> Check:
    return Check(
        id=raw["id"], signal=raw["signal"], expect=raw["expect"],
        verifies=raw.get("verifies"),
        start=float(raw.get("start", 0.0)),
        end=None if raw.get("end") is None else float(raw["end"]),
        scenarios=tuple(raw.get("scenarios", ())),
        after=(Anchor(raw["after"]["signal"], raw["after"]["holds"])
               if raw.get("after") else None),
        mode=raw.get("mode", "always"),
    )


def check_to_dict(check: Check) -> dict:
    out = {"id": check.id, "signal": check.signal, "expect": check.expect}
    if check.verifies is not None:
        out["verifies"] = check.verifies
    if check.start:
        out["start"] = check.start
    if check.end is not None:
        out["end"] = check.end
    if check.scenarios:
        out["scenarios"] = list(check.scenarios)
    if check.after is not None:
        out["after"] = {"signal": check.after.signal, "holds": check.after.holds}
    if check.mode != "always":
        out["mode"] = check.mode
    return out


def run_checks(trace, checks: list[Check]) -> list[CheckResult]:
    """Every check against one trace, in order.

    Reports rather than raises, including for a check that cannot be evaluated
    at all: a run that stops at the first broken expression hides every result
    after it, and the whole point is a report someone can read at once.
    """
    return [_run_one(trace, check) for check in checks]


def _run_one(trace, check: Check) -> CheckResult:
    if check.signal not in trace.series:
        # A missing `state:` signal is almost never a typo: it is a machine
        # that did not run, because the scenario fired no event it handles.
        # Reported as a spelling problem it sends the reader to the check,
        # which is the one place the fault is not.
        cause = ("" if not check.signal.startswith("state:")
                 else " -- a `state:` signal exists only once a scenario fires "
                      "an event the machine handles, so this usually means the "
                      "machine never stepped rather than that the name is wrong")
        return CheckResult(
            check.id, False, verifies=check.verifies, signal=check.signal,
            message=f"no signal named {check.signal!r} in the trace; there is "
                    f"{', '.join(sorted(trace.series))}{cause}")
    names = namespace(trace.series)
    try:
        node = parse(check.expect)
        typecheck(node, set(SAMPLE) | set(names))
    except ExprError as exc:
        return CheckResult(check.id, False, verifies=check.verifies, signal=check.signal,
                           message=f"the condition does not parse: {exc}")

    origin = 0.0
    if check.after is not None:
        if check.after.signal not in trace.series:
            return CheckResult(
                check.id, False, verifies=check.verifies, signal=check.signal,
                message=f"the window starts after {check.after.signal!r}, which "
                        f"is not a signal in the trace")
        try:
            anchor_node = parse(check.after.holds)
            typecheck(anchor_node, set(SAMPLE) | set(names))
        except ExprError as exc:
            return CheckResult(
                check.id, False, verifies=check.verifies, signal=check.signal,
                message=f"the window's condition does not parse: {exc}")
        found = None
        anchor_reads = [n for n in expr_variables(anchor_node) if n in names]
        for index, (time, value) in enumerate(
                zip(trace.t, trace.series[check.after.signal])):
            environment = {"x": value, "t": time}
            environment.update(_read(trace, names, anchor_reads, index))
            held = evaluate(anchor_node, environment, precision="single")
            if _held(held):
                found = time
                break
        if found is None:
            # The failure this whole idea exists to turn into a red result.
            # An absolute window over a run where the anchoring event never
            # happened is simply green, having checked nothing.
            return CheckResult(
                check.id, False, verifies=check.verifies, signal=check.signal,
                message=f"{check.after.describe()} never happens in this run, so "
                        f"the window never opens and nothing was checked. A "
                        f"requirement about something that did not occur is not "
                        f"a requirement that was met.")
        origin = found

    values = trace.series[check.signal]
    # Every signal the condition actually reads, so the verdict can report
    # what each of them did rather than only the one `x` is bound to.
    reads = [name for name in expr_variables(node) if name in names]
    spans: dict[str, list[float]] = {}
    seen = 0
    low = high = None
    matched = 0
    first = None
    # Sample times are floats, and a boundary typed as `0.3` is not the float
    # the run produced at that step. Half a step is the natural tie-break:
    # times are multiples of dt, so nothing else can fall inside it, and the
    # sample a person means by "at 0.3 seconds" is included.
    grace = (trace.dt / 2) if trace.dt else 1e-9
    begin = origin + check.start
    finish = None if check.end is None else origin + check.end
    for index, (time, value) in enumerate(zip(trace.t, values)):
        if time < begin - grace:
            continue
        if finish is not None and time > finish + grace:
            break
        seen += 1
        # A model that reached an infinity or a NaN did not compute anything,
        # and a condition over it is arithmetic on a number that is not one.
        # `x <= 40.0` is true of `-inf`, so without this a diverged run
        # reports PASS with `[-inf, 0]` printed beside it as its evidence.
        if not math.isfinite(value):
            return CheckResult(
                check.id, False, samples=seen, failed_at=time,
                failed_value=value, verifies=check.verifies,
                signal=check.signal, low=low, high=high,
                message=f"{check.signal} is {value!r} at t={time:g}: the model "
                        f"diverged, so nothing here is evidence for anything")
        low = value if low is None else min(low, value)
        high = value if high is None else max(high, value)
        also = _read(trace, names, reads, index)
        for name, other in also.items():
            span = spans.setdefault(name, [other, other])
            span[0] = min(span[0], other)
            span[1] = max(span[1], other)
        try:
            held = evaluate(node, {"x": value, "t": time, **also},
                            precision="single")
        except ExprError as exc:
            return CheckResult(check.id, False, verifies=check.verifies, signal=check.signal,
                               samples=seen, failed_at=time, failed_value=value,
                               message=f"the condition could not be evaluated "
                                       f"at t={time:g}: {exc}")
        satisfied = _held(held)
        if satisfied:
            if not matched:
                first = time
            matched += 1
        elif check.mode == "always":
            return CheckResult(
                check.id, False, samples=seen, failed_at=time,
                failed_value=value, verifies=check.verifies, signal=check.signal,
                low=low, high=high, ranges={n: (p[0], p[1]) for n, p in spans.items()},
                message=f"{check.signal} = {value!r} at t={time:g}, where "
                        f"`{check.expect}` is false"
                        + (", with " + ", ".join(
                            f"{n} = {v!r}" for n, v in sorted(also.items()))
                           if also else ""))

    if seen == 0:
        # The dangerous result. A window past the end of the run, or a run too
        # short to reach it, would otherwise report success for a condition
        # nothing was ever tested against.
        return CheckResult(
            check.id, False, verifies=check.verifies, signal=check.signal,
            message=f"no samples {check.window()}: the run ends at "
                    f"t={(trace.t[-1] if trace.t else 0):g}, so this verified "
                    f"nothing. A check nothing ran against is not a pass.")

    if check.mode == "eventually" and matched == 0:
        return CheckResult(
            check.id, False, samples=seen, verifies=check.verifies,
            signal=check.signal, low=low, high=high, ranges={n: (p[0], p[1]) for n, p in spans.items()},
            message=f"`{check.expect}` never holds in the {seen} samples "
                    f"{check.window()}, over which "
                    + _ranged(check.signal, low, high, spans))

    if check.mode == "eventually":
        # WHEN it first held, not how often. An `eventually` check is nearly
        # always standing in for a requirement with a deadline in it -- "within
        # 100 ms", "before the alarm" -- and the time of the first sample that
        # satisfied it is the number that gets compared against that deadline.
        # A count is not: "holds at 37 of 100 samples" reads as substantial
        # evidence and is compatible with holding far too late.
        return CheckResult(
            check.id, True, samples=matched, verifies=check.verifies,
            signal=check.signal, low=low, high=high, first_at=first,
            ranges={n: (p[0], p[1]) for n, p in spans.items()},
            message=f"first holds at t={first:g}, and at {matched} of {seen} "
                    f"samples {check.window()}, over which "
                    + _ranged(check.signal, low, high, spans)
                    + ("" if check.end is not None else
                       " -- though the window has no end, so this could not "
                       "have failed for being late"))

    return CheckResult(
        check.id, True, samples=seen, verifies=check.verifies, signal=check.signal,
        low=low, high=high, ranges={n: (p[0], p[1]) for n, p in spans.items()},
        message=f"holds at all {seen} samples {check.window()}, over which "
                + _ranged(check.signal, low, high, spans))


def _ranged(signal: str, low, high, spans: dict[str, list[float]]) -> str:
    """What each signal the condition read actually did, for the verdict.

    One signal's range is not evidence for a condition about two. A tracking
    check that held over a run where the setpoint never left zero is the same
    theatre as a limit of one verified by a run that never passed a tenth of
    it -- and reporting only the watched signal would hide it exactly as well.
    """
    parts = [f"{signal} ranged [{low:g}, {high:g}]"]
    parts += [f"{name} ranged [{pair[0]:g}, {pair[1]:g}]"
              for name, pair in sorted(spans.items())]
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _held(value: float | bool) -> bool:
    """Whether a condition's value means it held.

    A comparison evaluates to a `bool`, but a conditional over numbers
    (`x > 0 ? 1 : 0`) evaluates to the NUMBER one, and both have always
    counted. The tolerance is `isclose`'s default relative 1e-9, far inside
    the 2**-23 that separates 1.0 from its `f32` neighbours, so for a value
    narrowed to single precision this is exactly "is one".
    """
    if isinstance(value, bool):
        return value
    return math.isclose(value, 1.0)


def _read(trace, names: dict[str, str], wanted, index: int) -> dict[str, float]:
    """The other signals a condition reads, at one step.

    A name whose series is short at this step is left out rather than given a
    zero, and `evaluate` then refuses so the check fails saying so. A tracking
    condition read against a setpoint that silently defaulted to zero passes
    whenever the output is small and reports nothing, which is the failure
    this whole module exists to refuse.

    The length guard is defensive: every series is appended once per step in
    one loop, so a ragged one is not reachable today. A signal that is absent
    ENTIRELY -- a `state_*` in a scenario that raises no event -- is caught
    earlier and better, by the typecheck against the trace's own keys.
    """
    out: dict[str, float] = {}
    for name in wanted:
        series = trace.series.get(names[name], ())
        if index < len(series):
            out[name] = series[index]
    return out


def watches(check: Check) -> set[str]:
    """Every signal this check reads, as a trace keys them.

    Not just `check.signal`. A condition may name other signals directly, and
    one read only inside a condition is watched every bit as much as the one
    bound to `x` -- `mbsys review` decides "this moved and no check noticed"
    from exactly this set, and counting only the watched signal would report a
    signal as unwatched the moment somebody wrote a relation about it.
    """
    out = {check.signal}
    if check.after is not None:
        out.add(check.after.signal)
    sources = [check.expect] + ([check.after.holds] if check.after else [])
    for source in sources:
        try:
            names = expr_variables(parse(source))
        except ExprError:
            continue
        for name in names:
            if name in SAMPLE:
                continue
            # An alias is how a condition spells a trace key; map it back, so
            # the caller gets the names its own series are keyed by.
            for key in (name, f"in:{name[3:]}" if name.startswith("in_") else None,
                        f"state:{name[6:]}" if name.startswith("state_") else None):
                if key:
                    out.add(key)
    return out


def applicable(check: Check, scenario_id: str) -> bool:
    return not check.scenarios or scenario_id in check.scenarios


@dataclass(frozen=True)
class Verification:
    """Every check, under every scenario it applies to."""

    #: scenario id -> results, in document order
    by_scenario: dict[str, list[CheckResult]] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    #: scenario id -> the run the verdicts were reached on. Kept because a
    #: trace is the model's COMPLETE observable behaviour, so two of them
    #: comparing equal is a decision, not an estimate -- which is what makes
    #: "this change to the model made no difference at all" answerable.
    traces: dict[str, Any] = field(default_factory=dict)

    @property
    def failures(self) -> list[tuple[str, CheckResult]]:
        return [(scenario, result)
                for scenario, results in self.by_scenario.items()
                for result in results if not result.ok]

    @property
    def total(self) -> int:
        return sum(len(results) for results in self.by_scenario.values())

    @property
    def ok(self) -> bool:
        return not self.failures and self.total > 0

    def to_dict(self) -> dict:
        return {
            "by_scenario": {name: [r.to_dict() for r in results]
                            for name, results in self.by_scenario.items()},
            "findings": [
                {"severity": f.severity, "code": f.code, "subject": f.subject,
                 "message": f.message}
                for f in self.findings
            ],
        }


def telemetry_overflow(document, trace, machine) -> list[Finding]:
    """Telemetry the model would have to bend to fit the wire.

    A value that does not fit its field is a number the model did not compute.
    The part cannot report it -- it only ever had the clamped one -- and
    comparing frames does not find it, because both halves clamp the same way
    by design and so agree on the wrong answer.

    Checked over the scenarios somebody wrote, which is the only place the
    model is driven anywhere interesting: the generated exchange sends inputs
    that hold the control law at zero, so it would never reach a limit.
    """
    from model_based.device import field_range

    binding = document.device
    if binding is None or binding.telemetry is None or document.channels is None:
        return []
    topics = document.channels.channels_by_name()
    if binding.telemetry.channel not in topics:
        return []
    message = document.channels.types_by_name()[topics[binding.telemetry.channel].type]

    ordinals = None
    if machine is not None:
        names = machine.state_names()
        columns = [trace.series.get(f"state:{n}") for n in names]
        if all(c is not None for c in columns):
            ordinals = [next((i for i, c in enumerate(columns) if c[k] > 0.5), 0)
                        for k in range(len(trace.t))]

    findings: list[Finding] = []
    for field in message.fields:
        if field.ty in ("f32", "f64", "bool"):
            continue
        source = binding.telemetry.fields.get(field.name)
        if not source:
            continue
        try:
            node = parse(source)
            names = set(expr_variables(node))
        except ExprError:
            continue
        # `seq` counts in its own field's width, so it cannot overflow; a
        # field that reads it says nothing about the model.
        if "seq" in names:
            continue
        if "state" in names and ordinals is None:
            continue
        low, high = field_range(field.ty)
        worst = None
        for index in range(len(trace.t)):
            env = {}
            for name in names:
                if name == "state":
                    env[name] = float(ordinals[index])
                elif name in trace.series:
                    env[name] = trace.series[name][index]
                else:
                    env = None
                    break
            if env is None:
                break
            try:
                value = float(evaluate(node, env, precision="single"))
            except ExprError:
                break
            if value < low or value > high:
                if worst is None or abs(value) > abs(worst[0]):
                    worst = (value, trace.t[index])
        if worst is not None:
            findings.append(Finding(
                "ERROR", "telemetry-overflows", field.name,
                f"reaches {worst[0]:g} at t={worst[1]:g}, and an {field.ty} "
                f"carries {low} to {high}. The part would publish the nearest "
                f"value it can hold, and the model would agree with it, so "
                f"nothing comparing frames would notice",
            ))
    return findings


def verify(graph, scenarios, checks, *, known=None, machine=None,
           period=None, document=None, kinds=None) -> Verification:
    """Run every scenario and judge every check that applies to it.

    A check with no applicable scenario is reported rather than skipped: a
    check nobody runs looks exactly like a check that passed in any tally, and
    that is the same vacuity this module already refuses one level down.

    `known` is every scenario id the document defines, which is not the same
    as the ones being run: asking for one scenario deliberately leaves other
    checks out, and that is a choice, not a check that never runs.
    """
    from model_based.blocks import BlockError
    from model_based.graph import GraphError
    from model_based.simulate import run_scenario

    # The document's own block kinds, not just the stock nine. Taken from the
    # document when there is one, so that a caller cannot forget: this is the
    # gate a pipeline runs, and a gate that cannot resolve half the diagram
    # reports every scenario as unrunnable.
    if kinds is None and document is not None:
        kinds = document.catalogue()

    by_scenario: dict[str, list[CheckResult]] = {}
    findings: list[Finding] = []
    traces: dict[str, Any] = {}
    ran: set[str] = set()

    for scenario in scenarios:
        try:
            trace = run_scenario(graph, scenario, machine=machine,
                                 period=period, kinds=kinds)
        except (ExprError, GraphError, BlockError) as exc:
            # Reported, not raised: one unrunnable scenario must not hide the
            # verdicts of every other one.
            findings.append(Finding("ERROR", "scenario-failed", scenario.id,
                                    f"the scenario could not be run: {exc}"))
            by_scenario[scenario.id] = []
            continue
        if document is not None:
            findings += [
                Finding(f.severity, f.code, f"{scenario.id}:{f.subject}", f.message)
                for f in telemetry_overflow(document, trace, machine)
            ]
        traces[scenario.id] = trace
        applies = [c for c in checks if applicable(c, scenario.id)]
        ran.update(c.id for c in applies)
        by_scenario[scenario.id] = run_checks(trace, applies)
        if not applies:
            findings.append(Finding(
                "WARNING", "scenario-unchecked", scenario.id,
                "no check applies to this scenario, so running it proves "
                "nothing"))

    universe = {s.id for s in scenarios} if known is None else set(known)
    for check in checks:
        if check.id in ran:
            continue
        if any(name in universe for name in check.scenarios):
            continue  # left out of this run on purpose, not unrunnable
        if not check.scenarios:
            # It applies to everything and still did not run, which means no
            # scenario ran at all. Saying "applies only to <nothing>" would
            # send somebody hunting a scenarios list that is not the problem.
            findings.append(Finding(
                "ERROR", "check-never-runs", check.id,
                "no scenario ran, so this check was never judged. A check "
                "nothing runs is not a check that passed."))
            continue
        findings.append(Finding(
            "ERROR", "check-never-runs", check.id,
            f"applies only to {', '.join(check.scenarios)}, none of which "
            f"is a scenario in this document, so it never runs. A check "
            f"nothing runs is not a check that passed."))
    return Verification(by_scenario, findings, traces)


def signals_of(graph, machine=None) -> set[str]:
    """Every signal this model produces, spelled the way a trace keys it."""
    reachable = ({f"in:{name}" for name in graph.inputs}
                 | {b.id for b in graph.blocks}
                 | set(graph.outputs))
    if machine is not None:
        reachable |= {f"state:{s}" for s in machine.state_names()}
        reachable |= set(machine.variable_names())
    return reachable


def static_names(graph, machine=None) -> set[str] | None:
    """What a condition may name, known without running anything.

    `None` is `typecheck`'s own "do not check names", and it is the right
    answer here: `validate_checks` takes an OPTIONAL graph, and a caller that
    supplied no model cannot be told which of its names are wrong. An empty
    set would reject every condition instead.
    """
    if graph is None:
        return None
    return set(SAMPLE) | set(namespace(signals_of(graph, machine)))


def _shadowing(reachable: set[str]) -> list[Finding]:
    """Signals a condition could not name, or could name by accident.

    Errors rather than warnings: a name that denotes two things is a claim in
    the model that is false. The worse half is silent -- `atom` resolves a
    constant before a variable, so a block called `e` would make `e` mean
    2.718 in every condition and report nothing at all.
    """
    findings: list[Finding] = []
    by_alias: dict[str, list[str]] = {}
    for key in sorted(reachable):
        by_alias.setdefault(alias_for(key), []).append(key)
    for name, keys in sorted(by_alias.items()):
        why = reserved_clash(name)
        if why:
            for key in keys:
                findings.append(Finding(
                    "ERROR", "signal-shadows-the-language", key,
                    f"a check cannot refer to this signal: {why}"))
        if len(keys) > 1:
            findings.append(Finding(
                "ERROR", "alias-shadows-signal", ", ".join(keys),
                f"a condition spells all of these {name!r}, so one naming it "
                f"could be about any of them. Rename all but one."))
    return findings


def validate_checks(
    requirements: list[Requirement], checks: list[Check], graph=None,
    scenarios=None, machine=None,
) -> list[Finding]:
    """The structural questions, asked without running anything."""
    findings: list[Finding] = []
    known = {r.id for r in requirements}
    seen: set[str] = set()

    for check in checks:
        if check.id in seen:
            findings.append(Finding("ERROR", "duplicate-check", check.id,
                                    "two checks share this id"))
        seen.add(check.id)
        if check.verifies is not None and check.verifies not in known:
            findings.append(Finding(
                "ERROR", "check-verifies-nothing", check.id,
                f"claims to verify {check.verifies!r}, which is not a "
                f"requirement in this document"))
        if check.end is not None and check.end < check.start:
            findings.append(Finding(
                "ERROR", "empty-window", check.id,
                f"ends at {check.end:g} s, before it starts at "
                f"{check.start:g} s, so it can never run"))
        try:
            condition = parse(check.expect)
            typecheck(condition, static_names(graph, machine))
            if "x" not in expr_variables(condition):
                # Legitimate -- `signal` then picks the window and nothing
                # else -- but the evidence beside the verdict is about a
                # signal the condition ignored, so say so rather than let a
                # reader assume the range means something.
                findings.append(Finding(
                    "WARNING", "condition-ignores-its-signal", check.id,
                    f"the condition never mentions `x`, so {check.signal!r} "
                    f"only chooses the window; the range reported next to the "
                    f"verdict will be about a signal the condition did not "
                    f"read"))
        except ExprError as exc:
            findings.append(Finding("ERROR", "bad-condition", check.id, str(exc)))
        if check.mode == "eventually" and check.end is None:
            # The vacuity hole in the middle of a module about vacuity. An
            # `eventually` with no end passes if the condition ever holds
            # before the run stops, so it cannot fail for being late -- and
            # the requirement it verifies is nearly always about being on
            # time. Three of this project's own examples had it, including
            # one whose requirement says "within 100 ms" in words.
            findings.append(Finding(
                "WARNING", "unbounded-eventually", check.id,
                f"passes if `{check.expect}` ever holds before the run ends, "
                f"so it cannot fail for being late"
                + (f", and {check.verifies} is the kind of thing that is "
                   f"usually about being on time" if check.verifies else "")
                + ". Give it an `end` to say by when."))
        if check.mode not in ("always", "eventually"):
            findings.append(Finding(
                "ERROR", "bad-mode", check.id,
                f"{check.mode!r} is not a mode; there is `always` (every sample "
                f"in the window) and `eventually` (at least one)"))
        if check.after is not None:
            try:
                typecheck(parse(check.after.holds),
                          static_names(graph, machine))
            except ExprError as exc:
                findings.append(Finding("ERROR", "bad-window-condition",
                                        check.id, str(exc)))

    if scenarios is not None:
        known_scenarios = {s.id for s in scenarios}
        for check in checks:
            unknown = [s for s in check.scenarios if s not in known_scenarios]
            if unknown:
                findings.append(Finding(
                    "ERROR", "unknown-scenario", check.id,
                    f"names {', '.join(unknown)}, which "
                    f"{'is not a scenario' if len(unknown) == 1 else 'are not scenarios'}"
                    f" in this document"))
        seen_scenarios: set[str] = set()
        for scenario in scenarios:
            if scenario.id in seen_scenarios:
                findings.append(Finding("ERROR", "duplicate-scenario", scenario.id,
                                        "two scenarios share this id"))
            seen_scenarios.add(scenario.id)

    # The classic merge accident: two branches each add REQ-042. The second
    # one silently inherits the first's verification status and vanishes from
    # the coverage count, because everything downstream keys requirements by
    # id. The other half of this project refuses duplicates when a
    # `RequirementSet` is built; the system document did not.
    seen_requirements: set[str] = set()
    for requirement in requirements:
        if requirement.id in seen_requirements:
            findings.append(Finding(
                "ERROR", "duplicate-requirement", requirement.id,
                "two requirements share this id, so a check verifying it "
                "cannot say which, and one of them disappears from the "
                "coverage count"))
        seen_requirements.add(requirement.id)

    verified = {c.verifies for c in checks if c.verifies}
    for requirement in requirements:
        if requirement.id not in verified:
            findings.append(Finding(
                "WARNING", "requirement-unverified", requirement.id,
                "no check verifies this, so nothing in the build would notice "
                "if the system stopped meeting it"))

    if graph is not None:
        reachable = signals_of(graph, machine)
        findings += _shadowing(reachable)
        for check in checks:
            # A check may watch the model's own outputs -- which is what a
            # requirement is usually about -- or reach inside for a block.
            if check.after is not None and reachable \
                    and check.after.signal not in reachable:
                findings.append(Finding(
                    "ERROR", "unknown-signal", check.id,
                    f"its window starts after {check.after.signal!r}, which is "
                    f"not a signal of this model; there is "
                    + ", ".join(sorted(reachable))))
            if reachable and check.signal not in reachable:
                findings.append(Finding(
                    "ERROR", "unknown-signal", check.id,
                    f"watches {check.signal!r}, which is not a signal of this "
                    f"model; there is " + ", ".join(sorted(reachable))))
    return findings
