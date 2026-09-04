"""Which of this model's requirements are actually load-bearing.

A check that is green proves nothing on its own. `checks.py` already refuses
the obvious ways of being vacuously green -- an empty window, an anchor that
never fires, a check nothing ran, an `eventually` with no deadline -- but
those are properties of a check read in isolation. They cannot answer the
question a team actually has, which is about the suite: *if the model were
wrong, would anything go red?*

So ask it directly. Change the model, one small deliberate way at a time, and
re-run every check. A mutation nothing notices is a statement about the
checks, not about the mutation.

Three outcomes, and the middle one is the reason this is worth doing here
rather than anywhere else:

  * **killed** -- some check failed. The suite constrains this.
  * **not exercised** -- the trace is byte-identical to the original. No
    scenario tells the mutant from the model at all, so no check could have.
    The fix is a scenario, not a check.
  * **survived** -- the model demonstrably behaves differently and every
    check stayed green. The fix is a check.

In general-purpose mutation testing the middle case is the thing that sinks
it: "equivalent mutants" are undecidable, and each one is a human
adjudication. Here a trace is the model's COMPLETE observable behaviour and
the simulator is deterministic, so telling the two apart is `==` on two dicts
of floats. The problem that makes mutation testing impractical elsewhere is
free here -- and it turns into a second finding rather than noise.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

#: How a parameter or an initial value is moved. Small, deliberate and
#: order-of-magnitude different: the point is not to find the worst value but
#: to find a value the checks cannot tell from the right one.
NUMBERS = (
    ("doubled", lambda v: v * 2.0),
    ("halved", lambda v: v * 0.5),
    ("zeroed", lambda v: 0.0),
    ("negated", lambda v: -v),
    # The one that reproduces a filter coefficient written as `true`: unity
    # gain, which turns a one-pole filter into a pass-through.
    ("set to one", lambda v: 1.0),
)


@dataclass(frozen=True)
class Mutant:
    """One deliberate change, as data so it can cross a process boundary."""

    #: Where in the raw document, as a path of keys and indices.
    path: tuple[Any, ...]
    value: Any
    #: What to call it in a report, in the model's own vocabulary.
    where: str
    how: str
    was: Any

    def describe(self) -> str:
        return f"{self.where}  {_short(self.was)} -> {_short(self.value)}"


def _short(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _at(raw: dict, path: tuple[Any, ...]) -> Any:
    node = raw
    for step in path:
        node = node[step]
    return node


def _apply(raw: dict, mutant: Mutant) -> dict:
    out = copy.deepcopy(raw)
    node = out
    for step in mutant.path[:-1]:
        node = node[step]
    node[mutant.path[-1]] = mutant.value
    return out


def mutations(raw: dict) -> list[Mutant]:
    """Every mutant of a document, in a stable order.

    Deliberately narrow. Block parameters, machine variable initials and
    transition guards are the three places where a small edit is always a
    valid document and usually a different model. `blockKinds` bodies are not
    mutated -- a kind is shared by every instance of it, so a survivor names a
    kind rather than a block and is much less actionable -- and neither is the
    stimulus, because a scenario is the question being asked rather than part
    of the answer, and "your checks do not notice a question nobody asked" is
    not a defect anybody can fix.
    """
    out: list[Mutant] = []

    for index, block in enumerate(raw.get("blocks", {}).get("blocks", [])):
        for name, value in sorted((block.get("params") or {}).items()):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            for how, change in NUMBERS:
                new = change(float(value))
                if new == float(value):
                    continue
                out.append(Mutant(
                    ("blocks", "blocks", index, "params", name), new,
                    f"{block.get('id', index)}.{name}", how, float(value)))

    for m_index, machine in enumerate(raw.get("machines", [])):
        name = machine.get("name", m_index)
        for v_index, variable in enumerate(machine.get("variables", [])):
            value = variable.get("initial")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            for how, change in NUMBERS:
                new = change(float(value))
                if new == float(value):
                    continue
                out.append(Mutant(
                    ("machines", m_index, "variables", v_index, "initial"),
                    new, f"{name}.{variable.get('name', v_index)}",
                    how, float(value)))

        for t_index, transition in enumerate(machine.get("transitions", [])):
            guard = transition.get("guard")
            if not isinstance(guard, str) or not guard.strip():
                continue
            here = ("machines", m_index, "transitions", t_index, "guard")
            label = f"{name}[{t_index}].guard"
            for how, new in _guards(guard):
                out.append(Mutant(here, new, label, how, guard))
    return out


def _guards(guard: str) -> list[tuple[str, str]]:
    """Ways a condition can be wrong that still parse.

    Negation is the one that matters most: a guard the wrong way round is a
    requirement inverted in the model, and it is the mistake a reviewer is
    least likely to see, because the code reads perfectly.
    """
    out = [("always true", "1.0 > 0.0"),
           ("always false", "0.0 > 1.0"),
           ("negated", f"!({guard})")]
    # Off-by-one at the boundary: the classic and the hardest to see.
    for tight, loose in (("<=", "<"), (">=", ">"), ("<", "<="), (">", ">=")):
        if tight in guard and loose not in guard.replace(tight, ""):
            out.append((f"`{tight}` relaxed to `{loose}`",
                        guard.replace(tight, loose)))
            break
    return out


@dataclass
class Outcome:
    mutant: Mutant
    #: "killed" | "survived" | "not exercised"
    verdict: str
    #: The checks that went red, by id. Empty unless the verdict is "killed".
    failed: list[str] = field(default_factory=list)


@dataclass
class Report:
    outcomes: list[Outcome] = field(default_factory=list)
    #: Checks that no mutation of anything could make fail.
    baseline_green: bool = True

    @property
    def killed(self) -> list[Outcome]:
        return [o for o in self.outcomes if o.verdict == "killed"]

    @property
    def survived(self) -> list[Outcome]:
        return [o for o in self.outcomes if o.verdict == "survived"]

    @property
    def unexercised(self) -> list[Outcome]:
        return [o for o in self.outcomes if o.verdict == "not exercised"]

    def never_failed(self, checks) -> list:
        """Checks that no behaviour-changing mutant could make fail.

        The sharpest sentence this command has. A check that stays green
        while the model is changed underneath it in every way the tool knows
        how is not evidence about the model; it is evidence about itself.
        """
        ever = {check for outcome in self.killed for check in outcome.failed}
        moved = self.killed or self.survived
        return [] if not moved else [c for c in checks if c.id not in ever]

    @property
    def score(self) -> float | None:
        """Killed as a share of the mutants that behaved differently.

        Mutants nothing exercises are excluded from the denominator: they are
        a fact about the scenarios and counting them as failures of the checks
        would be blaming the wrong thing.
        """
        moved = len(self.killed) + len(self.survived)
        return None if not moved else len(self.killed) / moved


def _signature(traces: dict[str, Any]) -> str:
    """A run, as one comparable value.

    Every signal at every sample, rounded to the `f32` the model actually
    works in, so that two runs comparing equal really are the same behaviour
    rather than the same behaviour to within a printing precision.
    """
    return json.dumps(
        {name: {signal: [f"{v:.9g}" for v in series]
                for signal, series in sorted(trace.series.items())}
         for name, trace in sorted(traces.items())},
        sort_keys=True)


def judge(raw: dict) -> tuple[dict[tuple[str, str], bool], str, list[str]]:
    """Run every check against a document, as (verdicts, signature, errors)."""
    from model_based.checks import verify
    from model_based.project import _verified_machine, document_from_dict

    document = document_from_dict(raw)
    if document.unreadable:
        return {}, "", [document.unreadable]
    result = verify(
        document.blocks, document.scenarios, document.checks,
        known={s.id for s in document.scenarios},
        machine=_verified_machine(document),
        period=document.control_period(), document=document)
    verdicts = {(scenario, r.id): r.ok
                for scenario, results in result.by_scenario.items()
                for r in results}
    errors = [f.subject for f in result.findings if f.severity == "ERROR"]
    return verdicts, _signature(result.traces), errors


def _one(args: tuple[dict, Mutant, dict, str]) -> Outcome:
    raw, mutant, baseline, signature = args
    try:
        verdicts, mutated_signature, errors = judge(_apply(raw, mutant))
    except Exception:  # noqa: BLE001 - a mutant that will not run is killed
        return Outcome(mutant, "killed")
    if errors or not verdicts:
        # The model stopped being runnable, which is a check noticing in the
        # bluntest possible way.
        return Outcome(mutant, "killed")
    failed = sorted({key[1] for key, ok in verdicts.items()
                     if baseline.get(key, True) and not ok})
    if failed:
        return Outcome(mutant, "killed", failed)
    if mutated_signature == signature:
        return Outcome(mutant, "not exercised")
    return Outcome(mutant, "survived")


def run(raw: dict, jobs: int = 1, limit: int | None = None) -> Report:
    """Every mutant, judged. `jobs` above 1 forks a pool."""
    baseline, signature, errors = judge(raw)
    report = Report(baseline_green=not errors and all(baseline.values()))
    candidates = mutations(raw)
    if limit is not None:
        candidates = candidates[:limit]
    work = [(raw, m, baseline, signature) for m in candidates]
    if jobs > 1 and len(work) > 1:
        import multiprocessing

        with multiprocessing.Pool(jobs) as pool:
            report.outcomes = pool.map(_one, work)
    else:
        report.outcomes = [_one(item) for item in work]
    return report
