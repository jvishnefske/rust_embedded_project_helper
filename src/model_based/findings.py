"""The one finding type every validator in this project reports.

It lives on its own so that `validate` (models and requirements), `channels`
(pubsub topology) and `statemachine` (transition tables) can all report in the
same shape without depending on each other. A caller that wants the whole
picture concatenates three lists and sorts once.

Severity is a two-value scale on purpose. ERROR means some claim in the model
is false; WARNING means the model is coherent but incomplete, which is the
normal state of a system under design and must not fail a build by default.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Literal

Severity = Literal["ERROR", "WARNING"]

_ORDER: dict[str, int] = {"ERROR": 0, "WARNING": 1}


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    code: str
    subject: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity}: {self.code}: {self.subject}: {self.message}"

    def as_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity,
            "code": self.code,
            "subject": self.subject,
            "message": self.message,
        }


def sort_findings(findings: Iterable[Finding]) -> list[Finding]:
    """ERRORs first, then by code and subject.

    Deterministic so two runs over the same input produce identical output: a
    report you cannot diff is one nobody notices a regression in.
    """
    return sorted(findings, key=lambda f: (_ORDER[f.severity], f.code, f.subject))


@dataclass(frozen=True, slots=True)
class FindingGroup:
    """Every finding sharing a severity and a code, as one thing to read.

    A validator reports one finding per subject, which is right: you need to
    know *which* cells drop an event, and a machine-readable list should stay
    one line per place. But a twenty-state machine produces thirty-three
    copies of the same advice, and printed flat they bury the nine unreachable
    states underneath -- which are real bugs, and the reason to look at all.

    So the list is grouped for reading and left alone for everything else. A
    report nobody finishes reading is a report nobody reads.
    """

    severity: Severity
    code: str
    findings: tuple[Finding, ...]

    @property
    def count(self) -> int:
        return len(self.findings)

    @property
    def subjects(self) -> tuple[str, ...]:
        return tuple(f.subject for f in self.findings)

    @property
    def shared_message(self) -> str | None:
        """The message, when every finding in the group has the same one.

        Some codes say something different per subject -- which event is
        ignored where -- and collapsing those would throw away the part that
        was worth reading.
        """
        first = self.findings[0].message
        return first if all(f.message == first for f in self.findings) else None

    def as_dict(self) -> dict:
        return {
            "severity": self.severity,
            "code": self.code,
            "count": self.count,
            "shared_message": self.shared_message,
            "findings": [f.as_dict() for f in self.findings],
        }


def group_findings(findings: Iterable[Finding]) -> list[FindingGroup]:
    """Grouped by code, in the order `sort_findings` already puts them."""
    ordered = sort_findings(findings)
    groups: list[FindingGroup] = []
    for finding in ordered:
        if groups and groups[-1].code == finding.code \
                and groups[-1].severity == finding.severity:
            groups[-1] = FindingGroup(finding.severity, finding.code,
                                      groups[-1].findings + (finding,))
        else:
            groups.append(FindingGroup(finding.severity, finding.code, (finding,)))
    return groups
