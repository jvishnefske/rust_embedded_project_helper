"""``mbse`` -- validate a model document and report its findings."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from model_based.io import load
from model_based.validate import validate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mbse", description="Validate a model-based systems engineering document."
    )
    parser.add_argument(
        "path", type=Path,
        help="model document (JSON), in or below the current directory",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero on WARNINGs too, not just ERRORs (a model under "
        "design normally has warnings, so this is off by default)",
    )
    args = parser.parse_args(argv)

    try:
        model, requirements = load(args.path)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    findings = validate(model, requirements)
    for finding in findings:
        print(finding)

    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = len(findings) - errors
    print(
        f"\n{len(model)} elements, {len(requirements)} requirements: "
        f"{errors} error(s), {warnings} warning(s)"
    )
    if errors:
        return 1
    return 1 if (args.strict and warnings) else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
