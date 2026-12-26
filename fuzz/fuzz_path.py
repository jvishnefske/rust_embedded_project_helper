"""Fuzz the confinement of a model document's path to its root.

`mbse PATH` reads PATH, and PATH comes from a command line: the check at the
top of `io.load` is what stands between it and any file the process can read.

The root is a temporary tree holding a document, a subdirectory, a symlink
that points out of the tree and one that points back in, beside a sibling
directory that shares the root's name as a prefix -- so the fuzzer can reach
every kind of escape: `..`, an absolute path, the prefix-sharing sibling, and
a link.

Oracles:
  * a path that resolves anywhere but strictly below the root is refused with
    `OutsideRootError`, and never opened;
  * a path that resolves below the root is never refused as outside: it loads,
    or fails as the file it is (missing, a directory, not a model document);
  * nothing escapes but `OSError` and `ValueError` -- the two `mbse` reports.
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["model_based"]):
    from model_based.io import OutsideRootError, load

_TOP = Path(tempfile.mkdtemp(prefix="fuzz-path-")).resolve()
atexit.register(shutil.rmtree, _TOP, ignore_errors=True)
ROOT = _TOP / "root"
(ROOT / "sub").mkdir(parents=True)
(_TOP / "root-sibling").mkdir()
(_TOP / "root-sibling" / "x.json").write_text("{}", encoding="utf-8")
(_TOP / "outside.json").write_text("{}", encoding="utf-8")
(ROOT / "sub" / "inside.json").write_text("{}", encoding="utf-8")
(ROOT / "out-link").symlink_to(_TOP / "outside.json")
(ROOT / "in-link").symlink_to(ROOT / "sub")


def _resolves_below_root(text: str) -> bool:
    resolved = Path(os.path.realpath(ROOT / text))
    return resolved != ROOT and resolved.is_relative_to(ROOT)


def TestOneInput(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    if "\x00" in text:
        # Not a path at all: the OS refuses it before any check could matter.
        try:
            load(text, root=ROOT)
        except ValueError:
            return
        raise AssertionError(f"a path with a NUL byte was accepted: {text!r}")
    below = _resolves_below_root(text)
    try:
        load(text, root=ROOT)
    except OutsideRootError:
        assert not below, f"refused a path below the root: {text!r}"
        return
    except (OSError, ValueError):
        pass
    assert below, f"opened a path outside the root: {text!r}"


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
