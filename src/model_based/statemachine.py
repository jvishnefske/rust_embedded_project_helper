"""Event-triggered, table-based state machines.

TABLE-BASED IS A COMMITMENT, not a code style. A machine written as nested
`if` statements has a control flow you can only understand by reading it, and
questions like "is any state unreachable?" or "which events does `armed`
ignore?" have no answer short of reading every branch. A machine written as
rows -- (state, event, guard) -> (target, actions) -- answers those questions
by inspection, and the generated code is a lookup rather than a search.

EVENT-TRIGGERED is the other half. Nothing is evaluated between events: a
machine at rest costs nothing, and `dispatch` is the only entry point. The
alternative, re-evaluating guards on a tick, turns every guard into a polling
loop and hides the difference between "the condition became true" and "the
condition is true".

The row ordering rule is stated once here because everything depends on it:
rows for one (state, event) pair are tried IN DECLARATION ORDER, and the first
whose guard holds wins. So an unguarded row is a default, and any row after it
is dead -- which is a finding, not a subtlety to be discovered later.

Guards and actions are `expr` expressions, so they carry the same
language-agnostic arithmetic as everything else in the model, and the same
type rule: a guard must be a boolean, an assignment's right-hand side a number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from model_based import expr
from model_based.findings import Finding, sort_findings


class StateMachineError(ValueError):
    """Raised for a malformed machine the model refuses to hold."""


@dataclass(frozen=True, slots=True)
class Assignment:
    """``target = expression``. The only kind of action there is.

    Actions are assignments to the machine's own variables and nothing else --
    no calls out, no side effects the table does not show. An action that can
    do anything makes the table a decoration.
    """

    target: str
    expression: str

    @property
    def ast(self) -> expr.Node:
        return expr.parse(self.expression)

    def __str__(self) -> str:
        return f"{self.target} = {self.expression}"


def parse_action(text: str) -> Assignment:
    """Parses ``x = expr``. The '=' is required; a bare expression does nothing."""
    if "=" not in text:
        raise expr.ExprError(
            f"action {text!r} is not an assignment; write 'variable = expression'"
        )
    target, _, rhs = text.partition("=")
    target = target.strip()
    if not target.isidentifier():
        raise expr.ExprError(f"{target!r} is not a variable name")
    if not rhs.strip():
        raise expr.ExprError(f"action {text!r} assigns nothing")
    return Assignment(target, rhs.strip())


@dataclass(frozen=True, slots=True)
class Variable:
    name: str
    initial: float = 0.0
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise StateMachineError(f"variable {self.name!r} is not an identifier")


@dataclass(frozen=True, slots=True)
class State:
    name: str
    on_entry: tuple[str, ...] = ()
    on_exit: tuple[str, ...] = ()
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise StateMachineError(f"state {self.name!r} is not an identifier")


@dataclass(frozen=True, slots=True)
class Event:
    name: str
    doc: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise StateMachineError(f"event {self.name!r} is not an identifier")


@dataclass(frozen=True, slots=True)
class Transition:
    """One row of the table.

    ``target`` equal to ``state`` is an INTERNAL transition when
    ``internal`` is set: the actions run and entry/exit do not. The distinction
    matters for any state whose entry action is expensive or non-idempotent.
    """

    state: str
    event: str
    target: str
    guard: str | None = None
    actions: tuple[str, ...] = ()
    internal: bool = False
    doc: str = ""

    def label(self) -> str:
        return f"{self.state} --{self.event}--> {self.target}"


@dataclass
class StateMachine:
    name: str = "machine"
    states: list[State] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    variables: list[Variable] = field(default_factory=list)
    transitions: list[Transition] = field(default_factory=list)
    initial: str = ""

    def state_names(self) -> list[str]:
        return [s.name for s in self.states]

    def event_names(self) -> list[str]:
        return [e.name for e in self.events]

    def variable_names(self) -> list[str]:
        return [v.name for v in self.variables]

    def rows_for(self, state: str, event: str) -> list[Transition]:
        """The rows tried for one (state, event), in declaration order."""
        return [t for t in self.transitions if t.state == state and t.event == event]

    def table(self) -> dict[tuple[str, str], list[Transition]]:
        """The dense table: every (state, event) pair, including the empty ones.

        The empty cells are the point. A machine's ignored events are as much
        a design decision as its handled ones, and only a dense table shows
        them.
        """
        return {
            (s.name, e.name): self.rows_for(s.name, e.name)
            for s in self.states
            for e in self.events
        }


def reachable(machine: StateMachine) -> set[str]:
    """States reachable from ``initial`` by any sequence of transitions.

    Guards are ignored -- a guard that is never true is a different finding,
    and one this cannot decide without evaluating arbitrary arithmetic.
    """
    if machine.initial not in machine.state_names():
        return set()
    seen = {machine.initial}
    frontier = [machine.initial]
    while frontier:
        current = frontier.pop()
        for t in machine.transitions:
            if t.state == current and t.target not in seen:
                seen.add(t.target)
                frontier.append(t.target)
    return seen


def validate_machine(machine: StateMachine) -> list[Finding]:
    """Every check the table makes answerable by inspection."""
    findings: list[Finding] = []
    states = machine.state_names()
    events = machine.event_names()
    variables = machine.variable_names()

    for name, items in (("state", states), ("event", events), ("variable", variables)):
        duplicates = sorted({n for n in items if items.count(n) > 1})
        for dup in duplicates:
            findings.append(Finding(
                "ERROR", f"duplicate-{name}", dup, "declared more than once"
            ))

    if not machine.initial:
        findings.append(Finding(
            "ERROR", "no-initial", machine.name,
            "no initial state; the machine has nowhere to start",
        ))
    elif machine.initial not in states:
        findings.append(Finding(
            "ERROR", "unknown-initial", machine.name,
            f"initial state {machine.initial!r} is not declared",
        ))

    # --- Rows: references, guards, actions --------------------------------
    for index, t in enumerate(machine.transitions):
        subject = f"{machine.name}[{index}]"
        for label, value, known in (
            ("state", t.state, states),
            ("target", t.target, states),
            ("event", t.event, events),
        ):
            if value not in known:
                findings.append(Finding(
                    "ERROR", f"unknown-{label}", subject,
                    f"{t.label()}: {label} {value!r} is not declared",
                ))
        if t.internal and t.target != t.state:
            findings.append(Finding(
                "ERROR", "internal-leaves-state", subject,
                f"{t.label()}: an internal transition cannot change state",
            ))
        if t.guard:
            try:
                node = expr.parse(t.guard)
                if expr.typecheck(node, variables) != "bool":
                    findings.append(Finding(
                        "ERROR", "guard-not-boolean", subject,
                        f"guard {t.guard!r} is a number; a guard must be a "
                        "condition (did you mean '==' rather than '='?)",
                    ))
            except expr.ExprError as exc:
                findings.append(Finding(
                    "ERROR", "bad-guard", subject, f"guard {t.guard!r}: {exc}"
                ))
        for action in t.actions:
            findings.extend(_check_action(action, subject, variables))

    for state in machine.states:
        for phase, actions in (("on_entry", state.on_entry), ("on_exit", state.on_exit)):
            for action in actions:
                findings.extend(
                    _check_action(action, f"{state.name}.{phase}", variables)
                )

    # --- Row order: an unguarded row is a default, so nothing follows it ---
    for (state, event), rows in sorted(machine.table().items()):
        subject = f"{state}/{event}"
        for position, row in enumerate(rows[:-1]):
            if not row.guard:
                findings.append(Finding(
                    "ERROR", "unreachable-row", subject,
                    f"row {position} has no guard, so it always wins and the "
                    f"{len(rows) - position - 1} row(s) after it can never fire",
                ))
                break
        if rows and all(r.guard for r in rows):
            findings.append(Finding(
                "WARNING", "no-default-row", subject,
                f"every row is guarded, so the event is silently dropped when "
                "no guard holds; add an unguarded row if that is not intended",
            ))
        duplicate_guards = [
            r.guard for r in rows
            if r.guard and [x.guard for x in rows].count(r.guard) > 1
        ]
        if duplicate_guards:
            findings.append(Finding(
                "WARNING", "shadowed-row", subject,
                f"more than one row carries the guard {duplicate_guards[0]!r}; "
                "only the first can fire",
            ))

    # --- Coverage ---------------------------------------------------------
    live = reachable(machine)
    for state in machine.states:
        if machine.initial in states and state.name not in live:
            findings.append(Finding(
                "WARNING", "unreachable-state", state.name,
                f"no sequence of transitions reaches it from {machine.initial!r}",
            ))
        if not any(t.state == state.name for t in machine.transitions):
            findings.append(Finding(
                "WARNING", "terminal-state", state.name,
                "no transition leaves it; the machine stops here",
            ))
    for event in machine.events:
        handled = [t.state for t in machine.transitions if t.event == event.name]
        if not handled:
            findings.append(Finding(
                "WARNING", "unhandled-event", event.name,
                "no state handles it, so raising it does nothing",
            ))
        else:
            ignored = [s for s in states if s not in handled and s in live]
            if ignored and len(ignored) < len(states):
                findings.append(Finding(
                    "WARNING", "partially-handled-event", event.name,
                    f"ignored in {', '.join(sorted(ignored))}",
                ))

    written = {
        parse_action(a).target
        for t in machine.transitions for a in t.actions
        if "=" in a
    } | {
        parse_action(a).target
        for s in machine.states for a in (*s.on_entry, *s.on_exit)
        if "=" in a
    }
    read: set[str] = set()
    for t in machine.transitions:
        if t.guard:
            try:
                read |= set(expr.variables(expr.parse(t.guard)))
            except expr.ExprError:
                pass
    for source in [a for t in machine.transitions for a in t.actions] + [
        a for s in machine.states for a in (*s.on_entry, *s.on_exit)
    ]:
        try:
            read |= set(expr.variables(parse_action(source).ast))
        except expr.ExprError:
            pass
    for variable in machine.variables:
        if variable.name not in read:
            findings.append(Finding(
                "WARNING", "unread-variable", variable.name,
                "nothing reads it; it is state the machine does not use",
            ))
        elif variable.name not in written and variable.initial == 0.0:
            findings.append(Finding(
                "WARNING", "constant-variable", variable.name,
                "read but never written, and initialised to zero",
            ))

    return sort_findings(findings)


def _check_action(action: str, subject: str, variables: list[str]) -> list[Finding]:
    try:
        assignment = parse_action(action)
    except expr.ExprError as exc:
        return [Finding("ERROR", "bad-action", subject, str(exc))]
    findings: list[Finding] = []
    if assignment.target not in variables:
        findings.append(Finding(
            "ERROR", "unknown-variable", subject,
            f"action {action!r} assigns to {assignment.target!r}, which is not "
            "a declared variable",
        ))
    try:
        if expr.typecheck(assignment.ast, variables) != "float":
            findings.append(Finding(
                "ERROR", "action-not-numeric", subject,
                f"action {action!r} assigns a boolean to a number",
            ))
    except expr.ExprError as exc:
        findings.append(Finding("ERROR", "bad-action", subject, f"{action!r}: {exc}"))
    return findings


# --------------------------------------------------------------------------
# JSON
# --------------------------------------------------------------------------


def machine_from_dict(doc: dict[str, Any]) -> StateMachine:
    return StateMachine(
        name=doc.get("name", "machine"),
        initial=doc.get("initial", ""),
        states=[
            State(
                name=s["name"] if isinstance(s, dict) else s,
                on_entry=tuple(s.get("on_entry", [])) if isinstance(s, dict) else (),
                on_exit=tuple(s.get("on_exit", [])) if isinstance(s, dict) else (),
                doc=s.get("doc", "") if isinstance(s, dict) else "",
            )
            for s in doc.get("states", [])
        ],
        events=[
            Event(e["name"] if isinstance(e, dict) else e,
                  e.get("doc", "") if isinstance(e, dict) else "")
            for e in doc.get("events", [])
        ],
        variables=[
            Variable(v["name"], float(v.get("initial", 0.0)), v.get("doc", ""))
            for v in doc.get("variables", [])
        ],
        transitions=[
            Transition(
                state=t["state"],
                event=t["event"],
                target=t.get("target", t["state"]),
                guard=t.get("guard") or None,
                actions=tuple(t.get("actions", [])),
                internal=bool(t.get("internal", False)),
                doc=t.get("doc", ""),
            )
            for t in doc.get("transitions", [])
        ],
    )


def machine_to_dict(machine: StateMachine) -> dict[str, Any]:
    return {
        "name": machine.name,
        "initial": machine.initial,
        "states": [
            {"name": s.name, "on_entry": list(s.on_entry),
             "on_exit": list(s.on_exit), "doc": s.doc}
            for s in machine.states
        ],
        "events": [{"name": e.name, "doc": e.doc} for e in machine.events],
        "variables": [
            {"name": v.name, "initial": v.initial, "doc": v.doc}
            for v in machine.variables
        ],
        "transitions": [
            {"state": t.state, "event": t.event, "target": t.target,
             "guard": t.guard, "actions": list(t.actions),
             "internal": t.internal, "doc": t.doc}
            for t in machine.transitions
        ],
    }
