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
from model_based.findings import Finding


@dataclass(frozen=True)
class Requirement:
    """What the system must do, in the words of whoever wants it."""

    id: str
    text: str


@dataclass(frozen=True)
class Check:
    """One condition over one signal, and the requirement it verifies."""

    id: str
    signal: str
    expect: str
    verifies: str | None = None
    start: float = 0.0
    end: float | None = None

    def window(self) -> str:
        if self.end is None:
            return "from 0 s" if not self.start else f"from {self.start:g} s"
        return f"between {self.start:g} s and {self.end:g} s"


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
    )


def check_to_dict(check: Check) -> dict:
    out = {"id": check.id, "signal": check.signal, "expect": check.expect}
    if check.verifies is not None:
        out["verifies"] = check.verifies
    if check.start:
        out["start"] = check.start
    if check.end is not None:
        out["end"] = check.end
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

    values = trace.series[check.signal]
    seen = 0
    low = high = None
    # Sample times are floats, and a boundary typed as `0.3` is not the float
    # the run produced at that step. Half a step is the natural tie-break:
    # times are multiples of dt, so nothing else can fall inside it, and the
    # sample a person means by "at 0.3 seconds" is included.
    grace = (trace.dt / 2) if trace.dt else 1e-9
    for time, value in zip(trace.t, values):
        if time < check.start - grace:
            continue
        if check.end is not None and time > check.end + grace:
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
        if held is not True and held != 1.0:
            return CheckResult(
                check.id, False, samples=seen, failed_at=time,
                failed_value=value, verifies=check.verifies, signal=check.signal, low=low, high=high,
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

    return CheckResult(
        check.id, True, samples=seen, verifies=check.verifies, signal=check.signal,
        low=low, high=high,
        message=f"holds at all {seen} samples {check.window()}, over which "
                f"{check.signal} ranged [{low:g}, {high:g}]")


def validate_checks(
    requirements: list[Requirement], checks: list[Check], graph=None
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

    verified = {c.verifies for c in checks if c.verifies}
    for requirement in requirements:
        if requirement.id not in verified:
            findings.append(Finding(
                "WARNING", "requirement-unverified", requirement.id,
                "no check verifies this, so nothing in the build would notice "
                "if the system stopped meeting it"))

    if graph is not None:
        for check in checks:
            reachable = ({f"in:{name}" for name in graph.inputs}
                         | {b.id for b in graph.blocks})
            if reachable and check.signal not in reachable:
                findings.append(Finding(
                    "ERROR", "unknown-signal", check.id,
                    f"watches {check.signal!r}, which is not a signal of this "
                    f"graph"))
    return findings
