"""Fuzz loading a model document.

Oracles:
  * `loads` raises ValueError (ModelError and RequirementError are
    ValueErrors) and nothing else -- `mbse` catches exactly that, so anything
    else is a traceback in a user's terminal;
  * a document that loads survives `dumps` and loads again to the same
    serialisation (the round trip `dumps` documents).
"""
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based.io import dumps, loads


def TestOneInput(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    try:
        model, requirements = loads(text)
    except ValueError:
        return
    once = dumps(model, requirements)
    again = dumps(*loads(once))
    assert once == again, (text, once, again)


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
