"""What a change to a model *did* -- the thing a diff cannot tell you.

This is aimed at the worst part of using Simulink in a team. A `.slx` is a
binary blob, so `git diff` says "binary files differ" and the model becomes
the one artefact in the repository that nobody reviews. Teams buy a comparison
tool for this, or they give up and trust the author.

Storing the model as JSON fixes half of that: a diff exists and is legible.
But a textual diff says what TEXT changed, and a reviewer needs to know what
it MEANT. `lo: -1.0 -> -100.0` is one line either way; that it turns
REQ-COMMAND-LIMIT from met into broken is the entire content of the review,
and no diff tool can know it because knowing it requires running the model.

So a review here is two halves:

  - what changed, in the model's own vocabulary rather than the document's;
  - what that did to the verdicts, and to the signals no check was watching.

The second half is what this tool can say and a text diff cannot, and the last
clause of it is the one worth reading: a behaviour that moved with no
requirement noticing is either a missing check or an unintended change, and
either way it is what review is for.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from model_based.checks import applicable, verify
from model_based.checks import watches as _watches
from model_based.findings import Finding
from model_based.project import (
    SystemDocument,
    _verified_machine,
    document_to_dict,
    validate_document,
)
from model_based.simulate import Scenario, run_scenario

#: How a list of objects is identified, so that a reordering is not a rewrite
#: and an edit is not an add plus a remove.
IDENTITY = ("id", "name")

#: Things with no name of their own that are still the same thing after an
#: edit. A transition is identified by where it comes from, what triggers it
#: and where it goes; its guard and its action are its CONTENT, so changing a
#: guard has to read as an edit rather than as deleting one transition and
#: adding another. Two transitions sharing a key (the guard-ordered case) make
#: the key ambiguous, and the set comparison below takes over -- which is
#: honest rather than clever.
COMPOSITE = (("state", "event", "target"),)

#: Sections rendered under a friendlier word than their JSON key.
SECTION = {
    "blockKinds": "block kind",
    "blocks": "block diagram",
    "machines": "machine",
    "equations": "equation",
    "requirements": "requirement",
    "checks": "check",
    "scenarios": "scenario",
    "channels": "channels",
    "device": "device",
}


@dataclass(frozen=True)
class Change:
    """One structural difference, addressed the way a person would say it."""

    verb: str  # added | removed | changed
    path: str
    before: Any = None
    after: Any = None

    def __str__(self) -> str:
        if self.verb == "added":
            return f"+ {self.path}{_inline(self.after)}"
        if self.verb == "removed":
            return f"- {self.path}{_inline(self.before)}"
        return f"~ {self.path}: {_short(self.before)} -> {_short(self.after)}"


@dataclass(frozen=True)
class VerdictChange:
    """One check whose answer is not what it was."""

    scenario: str
    check: str
    verifies: str | None
    before: bool | None
    after: bool | None
    message: str

    @property
    def regressed(self) -> bool:
        """True when this is worse than it was.

        A check that disappeared counts: a requirement stops being verified,
        which is a regression in what the build would catch even though
        nothing turned red.
        """
        return (self.before is not False) and (self.after is not True)

    def __str__(self) -> str:
        def word(state):
            return {True: "met", False: "NOT MET", None: "absent"}[state]
        return (f"{self.scenario}/{self.check}: {word(self.before)} -> "
                f"{word(self.after)}")


@dataclass(frozen=True)
class SignalChange:
    """A signal that moved, whether or not anything was watching it."""

    scenario: str
    signal: str
    peak: float
    watched: bool
    #: True when this signal is a model OUTPUT rather than an internal wire.
    #: A change propagates: on a seventy-block diagram one gain moves fifty
    #: signals, and listing all of them is a wall of text saying "arithmetic
    #: works". What an output does is the model's contract with the rest of
    #: the firmware, and it is the only part that escapes.
    exported: bool = False

    def __str__(self) -> str:
        seen = "" if self.watched else "  (no check watches this)"
        return f"{self.scenario}/{self.signal}: moved by up to {self.peak:.4g}{seen}"


@dataclass
class Review:
    changes: list[Change] = field(default_factory=list)
    verdicts: list[VerdictChange] = field(default_factory=list)
    signals: list[SignalChange] = field(default_factory=list)
    #: Errors the change introduced. An error the document already had is not
    #: this change's fault and saying so would make every review unreadable
    #: until somebody fixed an unrelated thing.
    introduced: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def regressions(self) -> list[VerdictChange]:
        return [v for v in self.verdicts if v.regressed]

    @property
    def unwatched(self) -> list[SignalChange]:
        """Signals that leave the model and that nothing judges.

        Deliberately not every unwatched signal. An internal wire moves
        because the wire feeding it moved, which is arithmetic rather than
        news; an OUTPUT moving with no check on it is a hole in what the
        build would catch, which is the thing a reviewer has to decide about.
        """
        return [s for s in self.signals if s.exported and not s.watched]

    @property
    def reportable(self) -> list[SignalChange]:
        """The signals worth naming: what left the model, and what is judged."""
        return [s for s in self.signals if s.exported or s.watched]

    @property
    def ok(self) -> bool:
        """Whether this change is safe to merge on the evidence available."""
        return not self.regressions and not self.introduced


def review(before: SystemDocument, after: SystemDocument) -> Review:
    """Compare two versions of one model, structurally and behaviourally."""
    result = Review(changes=structural_changes(before, after))

    was = {(f.code, f.subject, f.message) for f in validate_document(before)}
    result.introduced = [f for f in validate_document(after)
                         if f.severity == "ERROR"
                         and (f.code, f.subject, f.message) not in was]

    _behaviour(before, after, result)
    return result


# --------------------------------------------------------------------------
# what changed


def structural_changes(before: SystemDocument, after: SystemDocument) -> list[Change]:
    """Every difference between two documents, in canonical form.

    Walked generically rather than section by section, so that a field added
    to the schema is reviewable the day it exists instead of the day somebody
    remembers to add it here.
    """
    changes: list[Change] = []
    _walk("", document_to_dict(before), document_to_dict(after), changes)
    return changes


def _identity(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    for key in IDENTITY:
        if isinstance(item.get(key), str):
            return item[key]
    for keys in COMPOSITE:
        present = [item[k] for k in keys if isinstance(item.get(k), str)]
        if len(present) >= 2:
            return "/".join(present)
    return None


def _walk(path: str, before: Any, after: Any, out: list[Change]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            here = f"{path}.{key}" if path else _section(key)
            if key not in before:
                out.append(Change("added", here, after=after[key]))
            elif key not in after:
                out.append(Change("removed", here, before=before[key]))
            else:
                _walk(here, before[key], after[key], out)
        return
    if isinstance(before, list) and isinstance(after, list):
        _walk_list(path, before, after, out)
        return
    out.append(Change("changed", path, before, after))


def _walk_list(path: str, before: list, after: list, out: list[Change]) -> None:
    keyed_before = {_identity(i): i for i in before}
    keyed_after = {_identity(i): i for i in after}
    if None in keyed_before or None in keyed_after or len(keyed_before) != len(before):
        # No stable identity -- a connection, or a list of bare names. Present
        # or absent is the only honest thing to say about such an item.
        for item in before:
            if item not in after:
                out.append(Change("removed", path, before=item))
        for item in after:
            if item not in before:
                out.append(Change("added", path, after=item))
        return
    for name in sorted(set(keyed_before) | set(keyed_after)):
        here = f"{path}[{name}]"
        if name not in keyed_before:
            out.append(Change("added", here, after=keyed_after[name]))
        elif name not in keyed_after:
            out.append(Change("removed", here, before=keyed_before[name]))
        else:
            _walk(here, keyed_before[name], keyed_after[name], out)


def _section(key: str) -> str:
    return SECTION.get(key, key)


def _short(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, str):
        return repr(value)
    return str(value)


def _inline(value: Any) -> str:
    if isinstance(value, dict):
        interesting = {k: v for k, v in value.items() if k not in IDENTITY}
        return f"  {interesting}" if interesting else ""
    if isinstance(value, (list, str, int, float, bool)):
        return f"  {_short(value)}"
    return ""


# --------------------------------------------------------------------------
# what it did


def _verdicts(document: SystemDocument) -> dict[tuple[str, str], Any] | None:
    """Every check's answer, by scenario. None when the model cannot be run."""
    if document.blocks is None or not document.blocks.blocks:
        return None
    if not document.checks or not document.scenarios:
        return {}
    try:
        result = verify(
            document.blocks, document.scenarios, document.checks,
            known={s.id for s in document.scenarios},
            machine=_verified_machine(document),
            period=document.control_period(), document=document,
        )
    except Exception:  # noqa: BLE001 - a model that will not run is a note
        return None
    return {(scenario, entry.id): entry
            for scenario, entries in result.by_scenario.items()
            for entry in entries}


def _behaviour(before: SystemDocument, after: SystemDocument, out: Review) -> None:
    was, now = _verdicts(before), _verdicts(after)
    if was is None or now is None:
        out.notes.append(
            "one of these versions has no runnable model, so this review is "
            "structural only")
        return

    verifies = {c.id: c.verifies for c in after.checks}
    verifies.update({c.id: c.verifies for c in before.checks if c.id not in verifies})
    for key in sorted(set(was) | set(now)):
        scenario, check = key
        old, new = was.get(key), now.get(key)
        if old is not None and new is not None and old.ok == new.ok:
            continue
        out.verdicts.append(VerdictChange(
            scenario=scenario, check=check, verifies=verifies.get(check),
            before=None if old is None else old.ok,
            after=None if new is None else new.ok,
            message=(new or old).message,
        ))

    out.signals.extend(_signal_changes(before, after))


def _signal_changes(before: SystemDocument, after: SystemDocument) -> list[SignalChange]:
    """How far each signal moved, scenario by scenario.

    The point of this is the signals nothing was watching. A verdict that did
    not change tells a reviewer nothing about the parts of the model no
    requirement covers, and "this changed and no check noticed" is either a
    missing check or an unintended change.
    """
    if before.blocks is None or after.blocks is None:
        return []
    exported = set(after.blocks.outputs or ())
    out: list[SignalChange] = []
    shared = {s.id: s for s in before.scenarios}
    for scenario in after.scenarios:
        old = shared.get(scenario.id)
        if old is None:
            continue
        try:
            was = run_scenario(before.blocks, old, kinds=before.catalogue(),
                               period=before.control_period())
            now = run_scenario(after.blocks, scenario, kinds=after.catalogue(),
                               period=after.control_period())
        except Exception:  # noqa: BLE001 - reported by the verdict half
            continue
        # Scenario by scenario: a check scoped to other scenarios is not
        # watching anything here, and counting it would claim coverage this
        # run does not have.
        watched = set()
        for check in after.checks:
            if applicable(check, scenario.id):
                watched |= _watches(check)
        for name in sorted(set(was.series) & set(now.series)):
            a, b = was.series[name], now.series[name]
            peak = max((abs(x - y) for x, y in zip(a, b)), default=0.0)
            if peak > 1e-9:
                out.append(SignalChange(scenario.id, name, peak,
                                        name in watched, name in exported))
    return out


def render(result: Review) -> str:
    """The review as a person reads it, in the order they need it."""
    lines: list[str] = []
    if result.regressions:
        lines.append("REGRESSIONS")
        for verdict in result.regressions:
            lines.append(f"  {verdict}")
            if verdict.verifies:
                lines.append(f"      verifies {verdict.verifies}")
            lines.append(f"      {verdict.message}")
        lines.append("")
    improved = [v for v in result.verdicts if not v.regressed]
    if improved:
        lines.append("IMPROVED")
        lines += [f"  {v}" for v in improved]
        lines.append("")
    if result.introduced:
        lines.append("ERRORS THIS CHANGE INTRODUCES")
        lines += [f"  {f.code}: {f.subject}: {f.message}" for f in result.introduced]
        lines.append("")
    named = result.reportable
    if named:
        lines.append("BEHAVIOUR THAT LEAVES THE MODEL")
        lines += [f"  {s}" for s in named]
        rest = len(result.signals) - len(named)
        if rest:
            lines.append(f"  and {rest} internal signal(s) downstream of these")
        lines.append("")
    elif result.signals:
        lines.append(f"{len(result.signals)} internal signal(s) moved; no "
                     "output and no checked signal did")
        lines.append("")
    if result.changes:
        lines.append("WHAT CHANGED")
        lines += [f"  {c}" for c in result.changes]
        lines.append("")
    else:
        lines.append("Nothing changed.")
    lines += [f"note: {n}" for n in result.notes]
    return "\n".join(lines).rstrip() + "\n"
