"""A function-level import of a name the module already imports.

This has now shipped twice. `validate_document` re-imported `GraphError`
inside itself, which made the name local to the WHOLE function, so an
`except (BlockError, GraphError)` forty lines above it raised
`UnboundLocalError` instead of catching -- and a graph with an algebraic loop,
which is what a model looks like for the second between unplugging one wire
and plugging in the next, returned 500 from the validator that exists to
report it. `generate_lib_rs` had the same shape, found while adding a `raise`
that Python had quietly made unreachable.

Both were invisible: the shadowed name is bound by the time the import runs,
so every test that reached the import first passed. Only a use ABOVE it fails,
and only at run time.

So it is a build rule rather than a thing to remember. A re-import is flagged
where it is dangerous today, and a module-level import is enough everywhere
else -- the local ones exist to break cycles, and re-importing something
already at the top breaks nothing.
"""

import ast
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "model_based"


def shadowing(tree: ast.Module) -> list[tuple[str, int, str, bool]]:
    """Every function-level re-import of a module-level name.

    Returns `(function, line, name, unbound)` where `unbound` says the name is
    read before the local import runs -- which is the crash.
    """
    top = {alias.asname or alias.name.split(".")[0]
           for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
           for alias in node.names}
    out = []
    for func in [n for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        first: dict[str, int] = {}
        for node in ast.walk(func):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    if name in top:
                        first[name] = min(first.get(name, 1 << 30), node.lineno)
        for name, at in first.items():
            used = any(isinstance(n, ast.Name) and n.id == name
                       and isinstance(n.ctx, ast.Load) and n.lineno < at
                       for n in ast.walk(func))
            out.append((func.name, func.lineno, name, used))
    return out


class TestNoFunctionShadowsAModuleImport(unittest.TestCase):
    def all_shadowing(self):
        found = []
        for path in sorted(PACKAGE.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found += [(path.name, *row) for row in shadowing(tree)]
        return found

    def test_nothing_reads_a_name_it_shadows(self):
        """The crash itself: an UnboundLocalError waiting for the first caller
        to take the branch above the import."""
        unbound = [row for row in self.all_shadowing() if row[-1]]
        self.assertEqual([], unbound, "\n".join(
            f"{f}:{line} {func}() reads {name!r} before re-importing it"
            for f, func, line, name, _ in unbound))

    def test_nothing_shadows_at_all(self):
        """Stricter, and the reason this file exists.

        A shadow that is safe today becomes the crash the moment somebody adds
        a use above the import -- which is exactly how both of these were
        written, by people (me) who could not see the import forty lines down.
        Keeping the count at zero is cheaper than keeping the ordering right.
        """
        shadows = self.all_shadowing()
        self.assertEqual([], shadows, "\n".join(
            f"{f}:{line} {func}() re-imports {name!r}, which {f} already "
            "imports at module level" for f, func, line, name, _ in shadows))


if __name__ == "__main__":
    unittest.main()
