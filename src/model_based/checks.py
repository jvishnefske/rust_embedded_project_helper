"""Requirements, and the checks that verify them against a trace.

Everything else in this project answers "does the code match the model". None
of it answers "is the model right", and the two are not the same question. A
control law can be generated faithfully, flashed bit-exactly, and confirmed
frame-by-frame against a device, and still overshoot by forty percent.

A check is an expression over one signal of a trace, in the model's own
language, with `x` for the sample and `t` for its time:

    {"id": "settles", "verifies": "REQ-SETTLE", "signal": "sat",
     "start": 0.5, "expect": "abs(x - 0.05) < 0.002"}

It must hold at every sample in its window. That is a deliberately small idea:
it needs no new language, it reads the same in a document as in a browser, and
it produces the one artifact a team evaluating this actually needs -- an exit
code.

A check whose window catches no samples FAILS. Vacuous truth is the most
dangerous result a verification tool can return, because it is indistinguishable
from success in every summary that counts passes.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from model_based.expr import ExprError, evaluate, parse, typecheck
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
    """One condition over one signal, and the requirement it verifies."""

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
    #: The signal this watched. A verdict that does not say what it was about
    #: cannot be put next to the trace it came from.
    signal: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "ok": self.ok, "message": self.message,
            "samples": self.samples, "failed_at": self.failed_at,
            "failed_value": self.failed_value, "verifies": self.verifies,
            "low": self.low, "high": self.high, "signal": self.signal,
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
        return CheckResult(
            check.id, False, verifies=check.verifies, signal=check.signal,
            message=f"no signal named {check.signal!r} in the trace; there is "
                    f"{', '.join(sorted(trace.series))}")
    try:
        node = parse(check.expect)
        typecheck(node, {"x", "t"})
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
            typecheck(anchor_node, {"x", "t"})
        except ExprError as exc:
            return CheckResult(
                check.id, False, verifies=check.verifies, signal=check.signal,
                message=f"the window's condition does not parse: {exc}")
        found = None
        for time, value in zip(trace.t, trace.series[check.after.signal]):
            held = evaluate(anchor_node, {"x": value, "t": time}, precision="single")
            if held is True or held == 1.0:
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
    seen = 0
    low = high = None
    matched = 0
    # Sample times are floats, and a boundary typed as `0.3` is not the float
    # the run produced at that step. Half a step is the natural tie-break:
    # times are multiples of dt, so nothing else can fall inside it, and the
    # sample a person means by "at 0.3 seconds" is included.
    grace = (trace.dt / 2) if trace.dt else 1e-9
    begin = origin + check.start
    finish = None if check.end is None else origin + check.end
    for time, value in zip(trace.t, values):
        if time < begin - grace:
            continue
        if finish is not None and time > finish + grace:
            break
        seen += 1
        low = value if low is None else min(low, value)
        high = value if high is None else max(high, value)
        try:
            held = evaluate(node, {"x": value, "t": time}, precision="single")
        except ExprError as exc:
            return CheckResult(check.id, False, verifies=check.verifies, signal=check.signal,
                               samples=seen, failed_at=time, failed_value=value,
                               message=f"the condition could not be evaluated "
                                       f"at t={time:g}: {exc}")
        satisfied = held is True or held == 1.0
        if satisfied:
            matched += 1
        elif check.mode == "always":
            return CheckResult(
                check.id, False, samples=seen, failed_at=time,
                failed_value=value, verifies=check.verifies, signal=check.signal,
                low=low, high=high,
                message=f"{check.signal} = {value!r} at t={time:g}, where "
                        f"`{check.expect}` is false")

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
            signal=check.signal, low=low, high=high,
            message=f"`{check.expect}` never holds in the {seen} samples "
                    f"{check.window()}, over which {check.signal} ranged "
                    f"[{low:g}, {high:g}]")

    if check.mode == "eventually":
        return CheckResult(
            check.id, True, samples=matched, verifies=check.verifies,
            signal=check.signal, low=low, high=high,
            message=f"holds at {matched} of {seen} samples {check.window()}, "
                    f"over which {check.signal} ranged [{low:g}, {high:g}]")

    return CheckResult(
        check.id, True, samples=seen, verifies=check.verifies, signal=check.signal,
        low=low, high=high,
        message=f"holds at all {seen} samples {check.window()}, over which "
                f"{check.signal} ranged [{low:g}, {high:g}]")


def applicable(check: Check, scenario_id: str) -> bool:
    return not check.scenarios or scenario_id in check.scenarios


@dataclass(frozen=True)
class Verification:
    """Every check, under every scenario it applies to."""

    #: scenario id -> results, in document order
    by_scenario: dict[str, list[CheckResult]] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)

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
            ordinals = [next((i for i, c in enumerate(columns) if c[k] == 1.0), 0)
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
    from model_based.expr import ExprError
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
    return Verification(by_scenario, findings)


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
            typecheck(parse(check.expect), {"x", "t"})
        except ExprError as exc:
            findings.append(Finding("ERROR", "bad-condition", check.id, str(exc)))
        if check.mode not in ("always", "eventually"):
            findings.append(Finding(
                "ERROR", "bad-mode", check.id,
                f"{check.mode!r} is not a mode; there is `always` (every sample "
                f"in the window) and `eventually` (at least one)"))
        if check.after is not None:
            try:
                typecheck(parse(check.after.holds), {"x", "t"})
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

    verified = {c.verifies for c in checks if c.verifies}
    for requirement in requirements:
        if requirement.id not in verified:
            findings.append(Finding(
                "WARNING", "requirement-unverified", requirement.id,
                "no check verifies this, so nothing in the build would notice "
                "if the system stopped meeting it"))

    if graph is not None:
        for check in checks:
            # A check may watch the model's own outputs -- which is what a
            # requirement is usually about -- or reach inside for a block.
            reachable = ({f"in:{name}" for name in graph.inputs}
                         | {b.id for b in graph.blocks}
                         | set(graph.outputs))
            if machine is not None:
                reachable |= {f"state:{s}" for s in machine.state_names()}
                reachable |= set(machine.variable_names())
            if check.after is not None and reachable \
                    and check.after.signal not in reachable:
                findings.append(Finding(
                    "ERROR", "unknown-signal", check.id,
                    f"its window starts after {check.after.signal!r}, which is "
                    f"not a signal of this model"))
            if reachable and check.signal not in reachable:
                findings.append(Finding(
                    "ERROR", "unknown-signal", check.id,
                    f"watches {check.signal!r}, which is not a signal of this "
                    f"graph"))
    return findings
