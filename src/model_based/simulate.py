"""Runs a block graph over a stimulus, and says what every signal did.

This is a scope, and it is the same arithmetic the part will execute. The
interpreter underneath is `BlockRun` -- the one already used as the oracle
that hardware output is checked against, frame by frame, at `f32` and in the
generated schedule's order. So a trace here is not an approximation of the
firmware that has to be re-validated on the bench: it is what the firmware
computes, and the test that says so compiles the crate and compares bit
patterns rather than printed decimals.

That is the whole point of running the model at all. A simulation that agrees
with the generated code only approximately is a simulation you have to stop
trusting exactly when it matters, which is why "the model and the code
disagree" is a sentence embedded engineers say about the tools they already
have.

The stimulus is written in the model's own expression language, with `t` in
scope -- `t < 0.1 ? 0.0 : 1.0` is a step, `sin(6.28318 * t)` a tone. Reusing
the language means a stimulus is checked the way an equation is, reads the
same in a document as it does here, and cannot express something the model
could not.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from model_based.blocks import BlockKind, catalogue
from model_based.expr import ExprError, evaluate, parse, single, typecheck
from model_based.graph import BlockGraph, BlockRun, GraphError, resolve
from model_based.findings import Finding


@dataclass(frozen=True)
class Scenario:
    """One set of conditions to run the model under, and judge it against.

    A requirement is almost never about one run. "The commanded value never
    leaves the actuator's range" is a claim about every input the thing will
    ever see, and verifying it against a single step response is the same
    mistake as a limit check on a run that never approaches the limit: not
    wrong, just much smaller than it looks.

    So a stimulus lives in a named scenario rather than on the graph, and
    there can be as many as the requirements need. There is exactly one place
    a stimulus can live, on purpose -- a scope playing with one signal while
    the checks run against another is how a plot and a verdict come to
    disagree.
    """

    id: str
    stimulus: dict[str, str] = field(default_factory=dict)
    steps: int = 200
    dt: float | None = None
    doc: str = ""
    #: The event to raise on the machine each step, if the machine should run
    #: at all. Without it a scenario exercises only the block graph, and a
    #: requirement about what mode the system is in has nothing to attach to.
    event: str | None = None
    #: Events raised once, at a time, as `[{"at": 0.05, "event": "cmd_open"}]`.
    #:
    #: `event` is the clock -- what happens every period. This is the operator
    #: pressing a button. Without it a scenario could raise exactly one event
    #: name, repeatedly, so a machine needing a command and THEN a sequence of
    #: ticks could never leave its initial state. The worked example's
    #: supervisor was structurally impossible to exercise from `check`, and
    #: mutation testing found it by reporting that every guard in it could be
    #: inverted with nothing noticing.
    raises: tuple[tuple[float, str], ...] = ()


def scenario_from_dict(raw: dict) -> Scenario:
    return Scenario(
        id=raw["id"],
        stimulus=dict(raw.get("stimulus", {})),
        steps=int(raw.get("steps", 200)),
        dt=None if raw.get("dt") is None else float(raw["dt"]),
        doc=raw.get("doc", ""),
        event=raw.get("event"),
        raises=tuple((float(r["at"]), r["event"])
                     for r in raw.get("raises", [])),
    )


def scenario_to_dict(scenario: Scenario) -> dict:
    out: dict = {"id": scenario.id, "stimulus": dict(scenario.stimulus)}
    if scenario.steps != 200:
        out["steps"] = scenario.steps
    if scenario.dt is not None:
        out["dt"] = scenario.dt
    if scenario.doc:
        out["doc"] = scenario.doc
    if scenario.event is not None:
        out["event"] = scenario.event
    if scenario.raises:
        out["raises"] = [{"at": at, "event": name}
                         for at, name in scenario.raises]
    return out


def run_scenario(graph: BlockGraph, scenario: Scenario, *, period: float | None = None,
                 **kwargs) -> "Trace":
    """`period` is what the deployment says a step lasts.

    A scenario that states its own `dt` wins -- somebody wrote it down on
    purpose. Otherwise the device's control period is used before the graph's
    base clock, because only the device states a duration.
    """
    return run(graph, dict(scenario.stimulus), steps=scenario.steps,
               dt=scenario.dt if scenario.dt is not None else period,
               event=scenario.event, raises=scenario.raises, **kwargs)


@dataclass(frozen=True)
class Trace:
    """One run. `series` is keyed the way `BlockRun.last` is keyed."""

    t: list[float]
    series: dict[str, list[float]]
    dt: float
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "t": self.t,
            "series": self.series,
            "dt": self.dt,
            "findings": [
                {"severity": f.severity, "code": f.code, "subject": f.subject,
                 "message": f.message}
                for f in self.findings
            ],
        }


def default_dt(graph: BlockGraph, kinds: dict[str, BlockKind]) -> float:
    """The base clock's period, when the model states one.

    A model that declares rates has already said how fast it runs, and making
    someone restate it as a simulation setting is how the two drift apart.
    """
    from model_based.graph import decimation

    try:
        _, base_rate, _ = decimation(graph, kinds)
    except GraphError:
        base_rate = None
    return 1.0 / base_rate if base_rate else 0.01


def run(
    graph: BlockGraph,
    stimulus: dict[str, str],
    *,
    steps: int = 200,
    dt: float | None = None,
    kinds: dict[str, BlockKind] | None = None,
    machine=None,
    event: str | None = None,
    raises: tuple[tuple[float, str], ...] = (),
) -> Trace:
    """Steps the graph `steps` times, recording every signal.

    With a `machine` and an `event`, the machine runs too: the graph computes,
    its outputs are handed over, the event is dispatched -- the same order the
    generated firmware follows. The trace then carries `state:<name>`, one for
    each state, and the machine's variables, so a requirement can be about
    what mode the system is in rather than only about a number.

    Raises `GraphError` for a graph that cannot run and `ExprError` for a
    stimulus that cannot be evaluated -- the caller decides which is a 4xx.
    """
    if steps < 1:
        raise GraphError("a trace of no steps says nothing; ask for at least one")
    if steps > MAX_STEPS:
        raise GraphError(
            f"{steps} steps is more than this will return in one go "
            f"(limit {MAX_STEPS}); lower the rate or shorten the run"
        )

    resolved = resolve(graph, kinds or catalogue())
    period = default_dt(graph, resolved) if dt is None else float(dt)
    if not period > 0:
        raise GraphError("dt must be positive: a trace needs time to pass")

    missing = [name for name in graph.inputs if name not in stimulus]
    findings = [
        Finding("WARNING", "undriven-input", name,
                "no stimulus given, so it is held at zero for the whole run")
        for name in missing
    ]

    # Parsed once, not once per step: a thousand steps of a five-input model is
    # five thousand parses, and the stimulus does not change between them.
    programs = {}
    for name, source in stimulus.items():
        if name not in graph.inputs:
            raise ExprError(f"{name!r} is not an input of this graph")
        node = parse(source)
        typecheck(node, {"t"})
        programs[name] = node

    run = BlockRun(graph, resolved)
    stepper = None
    if machine is not None and (event is not None or raises):
        from model_based.device import MachineRun

        for name in ([event] if event is not None else []) + [n for _, n in raises]:
            if name not in machine.event_names():
                raise ExprError(
                    f"{name!r} is not an event of {machine.name!r}; there is "
                    f"{', '.join(machine.event_names())}")
        stepper = MachineRun(machine)
        stepper.start() if hasattr(stepper, "start") else None
    elif machine is not None or event is not None or raises:
        findings.append(Finding(
            "WARNING", "machine-not-run",
            machine.name if machine is not None else str(event),
            "a scenario runs the machine only when it names an event to raise, "
            "so nothing here is about what mode the system is in"))

    times: list[float] = []
    series: dict[str, list[float]] = {}
    for index in range(steps):
        now = single(index * period)
        times.append(now)
        inputs = {
            name: float(evaluate(node, {"t": now}, precision="single"))
            for name, node in programs.items()
        }
        for name in missing:
            inputs[name] = 0.0
        run.step(**inputs)
        for key, value in run.last.items():
            series.setdefault(key, []).append(value)
        if stepper is not None:
            # Graph, then hand-over, then dispatch: the order the device
            # follows, so a trace and a board cannot disagree about it.
            for name in machine.inputs:
                stepper.inputs[name] = float(run.last.get(name, 0.0))
            # Scheduled events go first, which is the order a device sees:
            # a byte lands, and then the period elapses. Whether that is
            # observable depends on the machine -- `dispatch` fires at most
            # one transition, so a command and a tick in the same period do
            # not compose into two moves.
            for at, name in raises:
                if abs(now - at) < period / 2:
                    stepper.dispatch(name)
            if event is not None:
                stepper.dispatch(event)
            for state in machine.state_names():
                series.setdefault(f"state:{state}", []).append(
                    1.0 if stepper.state == state else 0.0)
            for name, value in stepper.variables.items():
                series.setdefault(name, []).append(value)
    return Trace(t=times, series=series, dt=period, findings=findings)


#: Enough for twenty seconds at 100 Hz. A cap stated here rather than a
#: browser that stops responding and a server that is still evaluating.
MAX_STEPS = 5000
