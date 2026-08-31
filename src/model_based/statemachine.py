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
    #: The enclosing state, if any. A state with children is COMPOSITE: the
    #: machine is never "in" it alone, it is in one of its leaves, and a
    #: transition declared on it applies to every leaf beneath.
    parent: str | None = None
    #: Which child to enter when this composite is entered directly. Defaults
    #: to the first child declared, which is the convention every statechart
    #: notation uses and the one people expect.
    initial: str | None = None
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
    #: Values the machine reads but does not own -- today, the outputs of the
    #: block graph running on the same part. Without these the two halves of a
    #: model cannot see each other: a control law computes a number and the
    #: supervisor deciding what mode the system is in cannot react to it, so
    #: "if the commanded current exceeds the limit, go to fault" is not
    #: something the model can say.
    inputs: list[str] = field(default_factory=list)
    #: Equations the document declares, so a guard can call one by name
    #: instead of restating it. Derived from the document at load, never
    #: written back: the equations belong to the document, not here.
    equations: tuple = ()
    transitions: list[Transition] = field(default_factory=list)
    initial: str = ""

    def state_names(self) -> list[str]:
        return [s.name for s in self.states]

    # -- hierarchy ------------------------------------------------------
    #
    # A flat machine is the special case where nothing declares a parent, and
    # every method below collapses to what it did before: `leaves()` is every
    # state, `ancestors()` is empty, and an inherited row is just a row.

    def by_name(self) -> dict[str, State]:
        return {s.name: s for s in self.states}

    def children(self, name: str) -> list[str]:
        return [s.name for s in self.states if s.parent == name]

    def is_composite(self, name: str) -> bool:
        return bool(self.children(name))

    def coverage(self) -> list[tuple[str, dict[str, str]]]:
        """What every event does in every state: the classic transition table.

        One row per leaf state, one column per event, and the cell says where
        the machine goes -- a target, `internal` for a row that acts without
        moving, or the empty string for silence. Rows a state inherits from an
        enclosing one count as handled, because at run time they are.
        """
        events = [e.name for e in self.events]
        table: list[tuple[str, dict[str, str]]] = []
        for leaf in self.leaves():
            row: dict[str, str] = {}
            for event in events:
                rows = self.rows_for(leaf, event)
                if not rows:
                    row[event] = ""
                    continue
                targets = [r.target or "internal" for r in rows]
                # Several guarded rows may lead several ways; a reviewer
                # wants all of them, in the order they are tried.
                row[event] = " / ".join(dict.fromkeys(targets))
            table.append((leaf, row))
        return table

    def leaves(self) -> list[str]:
        """The states the machine can actually be IN, in declaration order."""
        return [s.name for s in self.states if not self.is_composite(s.name)]

    def ancestors(self, name: str) -> list[str]:
        """Enclosing states, innermost first. Empty for a top-level state."""
        states = self.by_name()
        out: list[str] = []
        seen = {name}
        current = states[name].parent if name in states else None
        while current is not None and current in states and current not in seen:
            out.append(current)
            seen.add(current)
            current = states[current].parent
        return out

    def path(self, name: str) -> list[str]:
        """Outermost to innermost, ending at ``name``."""
        return [*reversed(self.ancestors(name)), name]

    def depth(self, name: str) -> int:
        return len(self.ancestors(name))

    def common_ancestor(self, left: str, right: str) -> str | None:
        """The innermost state enclosing both, or None if they share no parent.

        This is what decides how much of a transition is a real exit and entry:
        moving between two children of one composite must not run that
        composite's exit and entry actions, or every internal move would tear
        down and rebuild the enclosing context.
        """
        enclosing = set(self.ancestors(left)) | {left}
        for candidate in [right, *self.ancestors(right)]:
            if candidate in enclosing:
                return candidate
        return None

    def initial_leaf(self, name: str) -> str:
        """Entering a composite means entering one of its leaves."""
        states = self.by_name()
        current = name
        seen = {name}
        while self.is_composite(current):
            declared = states[current].initial
            children = self.children(current)
            nxt = declared if declared in children else (children[0] if children else None)
            if nxt is None or nxt in seen:
                return current
            seen.add(nxt)
            current = nxt
        return current

    def initial_state(self) -> str:
        """The leaf the machine starts in."""
        return self.initial_leaf(self.initial) if self.initial else ""

    def event_names(self) -> list[str]:
        return [e.name for e in self.events]

    def variable_names(self) -> list[str]:
        return [v.name for v in self.variables]

    def declared(self) -> dict[str, int]:
        """Each equation's name and how many arguments it takes."""
        from model_based import expr as _expr

        table = {}
        for equation in self.equations:
            names = list(equation.inputs) or _expr.variables(
                _expr.parse(equation.expression))
            table[equation.name] = len(names)
        return table

    def bodies(self) -> dict[str, tuple]:
        from model_based import expr as _expr

        out = {}
        for equation in self.equations:
            body = _expr.parse(equation.expression, self.declared())
            names = tuple(equation.inputs) or tuple(_expr.variables(body))
            out[equation.name] = (names, body)
        return out

    def read(self, source: str):
        """One guard or action expression, in this machine's vocabulary.

        A call to a declared equation is substituted here, so everything
        downstream -- the type checker, the three renderings, the interpreter
        -- sees the arithmetic written out and needs to know nothing about
        equations at all.
        """
        from model_based import expr as _expr

        return _expr.expand(_expr.parse(source, self.declared()), self.bodies())

    def readable_names(self) -> list[str]:
        """Everything a guard or an action expression may mention.

        Inputs are readable and not writable. A machine that could assign to
        one would be overwriting a value the graph computed this same tick,
        and the next read would silently be the machine's own number instead
        of the model's -- a divergence with nothing to notice it.
        """
        return [*self.variable_names(), *self.inputs]

    def rows_for(self, state: str, event: str) -> list[Transition]:
        """The rows tried for one (state, event), most specific first.

        A leaf inherits every transition declared on a state enclosing it, and
        its own rows are tried before those. That ordering IS the override
        rule: a substate handling an event shadows the general case, and an
        event it does not handle falls through to the enclosing state, which is
        the whole reason to nest states at all.
        """
        out = [t for t in self.transitions if t.state == state and t.event == event]
        for ancestor in self.ancestors(state):
            out += [
                t for t in self.transitions
                if t.state == ancestor and t.event == event
            ]
        return out

    def table(self) -> dict[tuple[str, str], list[Transition]]:
        """The dense table: every (state, event) pair, including the empty ones.

        The empty cells are the point. A machine's ignored events are as much
        a design decision as its handled ones, and only a dense table shows
        them.
        """
        return {
            (leaf, e.name): self.rows_for(leaf, e.name)
            for leaf in self.leaves()
            for e in self.events
        }


def reachable(machine: StateMachine) -> set[str]:
    """Leaf states reachable from the initial one by any sequence of rows.

    Guards are ignored -- a guard that is never true is a different finding,
    and one this cannot decide without evaluating arbitrary arithmetic.

    Hierarchy enters twice over: a row declared on a composite is reachable
    from every leaf beneath it, and a row TARGETING a composite arrives at that
    composite's initial leaf. Ignoring either reports states as unreachable
    that plainly are.
    """
    if machine.initial not in machine.state_names():
        return set()
    start = machine.initial_state()
    seen = {start}
    frontier = [start]
    while frontier:
        current = frontier.pop()
        for event in machine.event_names():
            for row in machine.rows_for(current, event):
                target = machine.initial_leaf(row.target)
                if target not in seen:
                    seen.add(target)
                    frontier.append(target)
    return seen


#: Comparisons that partition the line between them: whatever the operands
#: are, exactly one of the pair holds. `==`/`!=` is the discrete case.
_COMPLEMENT = {"<": ">=", ">=": "<", ">": "<=", "<=": ">",
               "==": "!=", "!=": "=="}


def _complementary(a, b) -> bool:
    """True when `a` and `b` cannot both be false.

    Syntactic and deliberately narrow. It exists to answer one question --
    "did the author forget the else?" -- soundly enough that a NO is never
    wrong. `pos < 1` beside `pos >= 1` is a total split and reporting a
    missing default there is not advice, it is an error in the tool.
    """
    if isinstance(a, expr.Unary) and a.op == "!":
        return a.operand == b
    if isinstance(b, expr.Unary) and b.op == "!":
        return b.operand == a
    return (isinstance(a, expr.Binary) and isinstance(b, expr.Binary)
            and _COMPLEMENT.get(a.op) == b.op
            and a.left == b.left and a.right == b.right)


def exhaustive(guards: list[str]) -> bool:
    """Whether some pair of these guards covers every case between them.

    A fully guarded row set is only suspicious when the guards might all be
    false at once. Two complementary ones mean they cannot be, so there is
    nothing missing and nothing to say. Anything this cannot prove is treated
    as not proven, which keeps the finding.
    """
    try:
        parsed = [expr.parse(g) for g in guards]
    except expr.ExprError:
        return False
    return any(_complementary(a, b)
               for i, a in enumerate(parsed) for b in parsed[i + 1:])


def validate_machine(machine: StateMachine) -> list[Finding]:
    """Every check the table makes answerable by inspection."""
    findings: list[Finding] = []
    states = machine.state_names()
    events = machine.event_names()
    variables = machine.variable_names()
    #: What an expression may mention. Assignment is checked against
    #: `variables` alone, so an input can be read and never written.
    readable = machine.readable_names()

    for shadowed in sorted(set(machine.inputs) & set(variables)):
        findings.append(Finding(
            "ERROR", "input-shadows-variable", shadowed,
            "is both an input and a variable, so a guard mentioning it could "
            "mean either the value the graph computed or the machine's own",
        ))
    for name, items in (("state", states), ("event", events), ("variable", variables),
                        ("input", machine.inputs)):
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
                node = machine.read(t.guard)
                if expr.typecheck(node, readable) != "bool":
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
            findings.extend(_check_action(action, subject, variables, readable,
                                          machine))

    for state in machine.states:
        for phase, actions in (("on_entry", state.on_entry), ("on_exit", state.on_exit)):
            for action in actions:
                findings.extend(
                    _check_action(action, f"{state.name}.{phase}", variables,
                                  readable, machine)
                )

    # --- Hierarchy -----------------------------------------------------
    known = set(states)
    for state in machine.states:
        if state.parent is not None and state.parent not in known:
            findings.append(Finding(
                "ERROR", "unknown-parent", state.name,
                f"is nested inside {state.parent!r}, which is not declared",
            ))
        elif state.parent is not None and state.name in machine.ancestors(state.name):
            findings.append(Finding(
                "ERROR", "parent-cycle", state.name,
                "encloses itself, directly or through its ancestors",
            ))
        if state.initial is not None:
            if not machine.is_composite(state.name):
                findings.append(Finding(
                    "WARNING", "initial-on-leaf", state.name,
                    f"names {state.initial!r} as its initial substate but has no "
                    "substates",
                ))
            elif state.initial not in machine.children(state.name):
                findings.append(Finding(
                    "ERROR", "unknown-initial-substate", state.name,
                    f"names {state.initial!r} as its initial substate, but its "
                    f"children are {', '.join(machine.children(state.name))}",
                ))

    # --- Row order: an unguarded row is a default, so nothing follows it ---
    #
    # Grouped by the state a row is DECLARED on, not by the leaf that inherits
    # it. A leaf's own unguarded row shadowing one inherited from its parent is
    # the override rule working, not dead code.
    declared_cells: dict[tuple[str, str], list[Transition]] = {}
    for row in machine.transitions:
        declared_cells.setdefault((row.state, row.event), []).append(row)
    for (state, event), rows in sorted(declared_cells.items()):
        subject = f"{state}/{event}"
        for position, row in enumerate(rows[:-1]):
            if not row.guard:
                findings.append(Finding(
                    "ERROR", "unreachable-row", subject,
                    f"row {position} has no guard, so it always wins and the "
                    f"{len(rows) - position - 1} row(s) after it can never fire",
                ))
                break
        if rows and all(r.guard for r in rows) and not exhaustive(
                [r.guard for r in rows if r.guard]):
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
    leaves = set(machine.leaves())
    for state in machine.states:
        if state.name not in leaves:
            continue   # a composite is never occupied; its leaves are
        if machine.initial in states and state.name not in live:
            findings.append(Finding(
                "WARNING", "unreachable-state", state.name,
                f"no sequence of transitions reaches it from {machine.initial!r}",
            ))
        if not any(
            machine.rows_for(state.name, event.name) for event in machine.events
        ):
            findings.append(Finding(
                "WARNING", "terminal-state", state.name,
                "no transition leaves it, inherited ones included; the machine "
                "stops here",
            ))
    for event in machine.events:
        handled = [t.state for t in machine.transitions if t.event == event.name]
        if not handled:
            findings.append(Finding(
                "WARNING", "unhandled-event", event.name,
                "no state handles it, so raising it does nothing",
            ))
        # An event handled in some states and not others is not a defect: it
        # is what a state machine IS. Warning about it fired four times on
        # this project's own worked example, every one of them on a correct
        # decision -- you do not reopen an open hatch -- and a panel whose
        # advice is wrong four times out of five is a panel nobody reads,
        # which costs the findings that ARE right. The information is real,
        # so it became `coverage()` and a table, where a reviewer can see the
        # holes and decide, instead of being told they are mistakes.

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
                read |= set(expr.variables(machine.read(t.guard)))
            except expr.ExprError:
                pass
    for source in [a for t in machine.transitions for a in t.actions] + [
        a for s in machine.states for a in (*s.on_entry, *s.on_exit)
    ]:
        try:
            read |= set(expr.variables(machine.read(parse_action(source).expression)))
        except expr.ExprError:
            pass
    for name in machine.inputs:
        if name not in read:
            findings.append(Finding(
                "WARNING", "unread-input", name,
                "nothing reads it, so the machine is being handed a value it "
                "never looks at",
            ))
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


def _check_action(
    action: str, subject: str, variables: list[str],
    readable: list[str] | None = None, machine: "StateMachine | None" = None,
) -> list[Finding]:
    try:
        assignment = parse_action(action)
    except expr.ExprError as exc:
        return [Finding("ERROR", "bad-action", subject, str(exc))]
    findings: list[Finding] = []
    readable = variables if readable is None else readable
    if assignment.target not in variables:
        if assignment.target in readable:
            findings.append(Finding(
                "ERROR", "assigns-to-an-input", subject,
                f"action {action!r} assigns to {assignment.target!r}, which is "
                "an input: a value the graph computed this tick. Writing it "
                "would make every later read the machine's own number instead "
                "of the model's, with nothing to notice the difference",
            ))
        else:
            findings.append(Finding(
                "ERROR", "unknown-variable", subject,
                f"action {action!r} assigns to {assignment.target!r}, which is "
                "not a declared variable",
            ))
    try:
        node = (machine.read(assignment.expression) if machine is not None
                else assignment.ast)
        if expr.typecheck(node, readable) != "float":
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
                parent=s.get("parent") if isinstance(s, dict) else None,
                initial=s.get("initial") if isinstance(s, dict) else None,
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
        inputs=list(doc.get("inputs", [])),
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


def _without_defaults(**pairs: Any) -> dict[str, Any]:
    """Only what somebody wrote.

    A transition with no guard carrying `"guard": null` is four characters of
    meaning and a line of review. Documents here are read in diffs, so a field
    at its default is noise -- and `*_from_dict` supplies the same default
    anyway, which is what makes leaving it out safe rather than lossy.
    """
    return {name: value for name, (value, default) in pairs.items()
            if value != default}


def machine_to_dict(machine: StateMachine) -> dict[str, Any]:
    return {
        "name": machine.name,
        "initial": machine.initial,
        "states": [
            {"name": s.name,
             **_without_defaults(on_entry=(list(s.on_entry), []),
                                 on_exit=(list(s.on_exit), []),
                                 parent=(s.parent, None),
                                 initial=(s.initial, None),
                                 doc=(s.doc, ""))}
            for s in machine.states
        ],
        "events": [
            {"name": e.name, **_without_defaults(doc=(e.doc, ""))}
            for e in machine.events
        ],
        "variables": [
            {"name": v.name, "initial": v.initial,
             **_without_defaults(doc=(v.doc, ""))}
            for v in machine.variables
        ],
        **({"inputs": list(machine.inputs)} if machine.inputs else {}),
        "transitions": [
            {"state": t.state, "event": t.event, "target": t.target,
             **_without_defaults(guard=(t.guard, None),
                                 actions=(list(t.actions), []),
                                 internal=(t.internal, False),
                                 doc=(t.doc, ""))}
            for t in machine.transitions
        ],
    }
