"""A report nobody finishes reading is a report nobody reads.

Every validator here reports one finding per subject, which is right: you need
to know which cells drop an event, and a machine-readable list should stay one
line per place. But a twenty-state machine emits thirty-three copies of the
same advice about guarded rows, and printed flat they bury the nine
unreachable states underneath -- the findings that are actually bugs, and the
reason to look at all.

Grouping is presentation only. The list, and the exit code, are unchanged.
"""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from model_based.findings import Finding, group_findings
from model_based.statemachine import machine_from_dict, validate_machine

ROOT = Path(__file__).resolve().parents[1]


def sparse_machine(states=20, events=10):
    """The size a real supervisor reaches, and the size nothing here tested."""
    transitions = []
    for i in range(states):
        for j in range(events):
            if (i + j) % 3 == 0:
                row = {"state": f"s{i}", "event": f"e{j}",
                       "target": f"s{(i + j + 1) % states}",
                       "actions": ["count = count + 1.0"]}
                if j % 2:
                    row["guard"] = f"count < {j + 1}.0"
                transitions.append(row)
                # A few cells with rows stranded behind an unguarded one. Real
                # machines accumulate these, and they are the case that must
                # NOT collapse: how many rows are dead differs per cell, so a
                # group with one shared message would be lying about most of
                # them.
                if not row.get("guard") and i % 7 == 0:
                    for extra in range(1 + (i // 7) % 2):
                        transitions.append({
                            "state": f"s{i}", "event": f"e{j}",
                            "target": f"s{(i + extra) % states}",
                            "guard": f"count > {extra}.0"})
    return machine_from_dict({
        "name": "big", "initial": "s0",
        "states": [{"name": f"s{i}"} for i in range(states)],
        "events": [{"name": f"e{j}"} for j in range(events)],
        "variables": [{"name": "count", "initial": 0.0}],
        "transitions": transitions,
    })


class TestGrouping(unittest.TestCase):
    def setUp(self):
        self.findings = validate_machine(sparse_machine())

    def test_the_premise_a_real_machine_reports_dozens(self):
        self.assertGreater(len(self.findings), 40)

    def test_dozens_become_a_handful_of_groups(self):
        groups = group_findings(self.findings)
        self.assertEqual(len(groups), 3)
        self.assertEqual(sum(g.count for g in groups), len(self.findings))

    def test_the_findings_that_are_bugs_are_not_buried(self):
        """Nine unreachable states under thirty-three lines of style advice is
        the failure this exists to prevent."""
        codes = [g.code for g in group_findings(self.findings)]
        self.assertIn("unreachable-state", codes)
        self.assertEqual(len(codes), len(set(codes)), "one row per code")

    def test_a_shared_message_is_recognised(self):
        by_code = {g.code: g for g in group_findings(self.findings)}
        self.assertIsNotNone(by_code["unreachable-state"].shared_message)

    def test_a_message_that_differs_per_subject_is_not_collapsed(self):
        """Which event is ignored where is the part worth reading."""
        by_code = {g.code: g for g in group_findings(self.findings)}
        self.assertIsNone(by_code["unreachable-row"].shared_message)

    def test_grouping_keeps_errors_first(self):
        mixed = [
            Finding("WARNING", "b-warn", "x", "m"),
            Finding("ERROR", "z-error", "y", "m"),
            Finding("WARNING", "b-warn", "z", "m"),
        ]
        groups = group_findings(mixed)
        self.assertEqual([g.severity for g in groups], ["ERROR", "WARNING"])
        self.assertEqual(groups[1].count, 2)

    def test_it_is_deterministic(self):
        one = [g.as_dict() for g in group_findings(self.findings)]
        two = [g.as_dict() for g in group_findings(list(reversed(self.findings)))]
        self.assertEqual(one, two)


class TestTheCommandLineReport(unittest.TestCase):
    def report(self, findings):
        from model_based.system_cli import _report

        out = io.StringIO()
        with redirect_stdout(out):
            errors, warnings = _report(findings)
        return out.getvalue(), errors, warnings

    def test_a_flat_report_would_be_one_line_per_finding(self):
        findings = validate_machine(sparse_machine())
        text, errors, warnings = self.report(findings)
        # The tally counts findings, not groups: grouping is presentation, and
        # a report that said "3" here would be hiding forty-four of them.
        self.assertEqual(errors + warnings, len(findings))
        self.assertEqual(errors,
                         sum(1 for f in findings if f.severity == "ERROR"))
        self.assertLess(len(text.splitlines()), len(findings) // 2,
                        "grouping did not shorten the report")

    def test_every_code_is_still_named(self):
        findings = validate_machine(sparse_machine())
        text, _, _ = self.report(findings)
        for code in {f.code for f in findings}:
            self.assertIn(code, text)

    def test_a_long_group_says_how_many_it_did_not_list(self):
        text, _, _ = self.report(validate_machine(sparse_machine()))
        self.assertIn("and 27 more", text)

    def test_the_counts_it_returns_are_unchanged_by_grouping(self):
        """The exit code must not move because the printing changed."""
        findings = [Finding("ERROR", "a", "x", "m"), Finding("WARNING", "a", "y", "m"),
                    Finding("WARNING", "a", "z", "m")]
        _, errors, warnings = self.report(findings)
        self.assertEqual((errors, warnings), (1, 2))
