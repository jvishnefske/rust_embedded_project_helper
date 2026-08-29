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
