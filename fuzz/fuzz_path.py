"""Fuzz the confinement of a model document's path to its root.

`mbse PATH` reads PATH, and PATH comes from a command line: `io.confine` is
what stands between it and any file the process can read.

The root is a temporary tree holding a subdirectory, a symlink that points
out of the tree and one that points back in, so the fuzzer can reach every
kind of escape: `..`, an absolute path, a sibling sharing the root's prefix,
and a link.

Oracles:
  * `confine` returns a path or raises ValueError (`OutsideRootError`, or the
    ValueError a path with a NUL byte gets) -- nothing else, since `mbse`
    catches exactly that;
  * a returned path is absolute, fully resolved, and the root itself or
    inside it, judged independently by `pathlib`'s component-wise
    `is_relative_to`;
  * a path refused as outside really resolves outside the root.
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
    from model_based.io import OutsideRootError, confine

_TOP = Path(tempfile.mkdtemp(prefix="fuzz-path-")).resolve()
atexit.register(shutil.rmtree, _TOP, ignore_errors=True)
ROOT = _TOP / "root"
(ROOT / "sub").mkdir(parents=True)
(_TOP / "root-sibling").mkdir()
(_TOP / "outside.json").write_text("{}", encoding="utf-8")
(ROOT / "sub" / "inside.json").write_text("{}", encoding="utf-8")
(ROOT / "out-link").symlink_to(_TOP / "outside.json")
(ROOT / "in-link").symlink_to(ROOT / "sub")


def _resolves_inside(text: str) -> bool:
    return Path(os.path.realpath(ROOT / text)).is_relative_to(ROOT)


def TestOneInput(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    try:
        target = confine(text, ROOT)
    except OutsideRootError:
        assert not _resolves_inside(text), text
        return
    except ValueError:
        assert "\x00" in text, text
        return
    assert target.is_absolute(), (text, target)
    assert Path(os.path.realpath(target)) == target, (text, target)
    assert target == ROOT or target.is_relative_to(ROOT), (text, target)


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
