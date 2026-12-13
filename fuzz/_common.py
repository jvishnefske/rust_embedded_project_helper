"""Shared setup for the atheris harnesses."""
import os
import sys


def setup_environment() -> None:
    """Makes `src/` importable, so a harness runs from a checkout without an install."""
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
    if src not in sys.path:
        sys.path.insert(0, src)
