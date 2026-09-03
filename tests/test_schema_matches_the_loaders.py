"""`schema.py` is a hand-written list. This keeps it honest.

The vocabulary exists so that a key nothing reads is an error rather than a
silent deletion. It was written by reading every loader once, which made it
right on the day and does nothing to keep it right: a loader that gains a key
would start reading something the vocabulary calls unknown, and every document
using the new feature would be rejected. A loader that loses one leaves a
vocabulary entry that documents a key with no effect.

Both directions are checkable without running anything, because the loaders
read their keys as string literals. So this is a register in the same sense as
`test_editor_reaches_the_schema`: the build fails until somebody decides, in
writing, what a new key is.

The match is exact today -- every key any `*_from_dict` reads is in the
vocabulary and every vocabulary entry is read by one. That exactness is the
point. An approximate check would drift.
"""

import ast
import unittest
from pathlib import Path

from model_based.schema import SCHEMA

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "model_based"

#: Where the document's own loaders live. Named rather than discovered so that
#: a `*_from_dict` for something that is NOT a system document -- there are
#: two such files in the repository root -- cannot wander in.
MODULES = ("project.py", "checks.py", "simulate.py", "channels.py", "device.py",
           "statemachine.py", "equations.py", "blocks.py", "composite.py")


def keys_read(source: str) -> dict[str, set[str]]:
    """Every string key each `*_from_dict` reads, by function name.

    Both spellings the loaders use: `raw["key"]` for a required one and
    `raw.get("key")` for an optional one.
    """
    out: dict[str, set[str]] = {}
    for function in [n for n in ast.walk(ast.parse(source))
                     if isinstance(n, ast.FunctionDef)
                     and n.name.endswith("_from_dict")]:
        found: set[str] = set()
        for node in ast.walk(function):
            if (isinstance(node, ast.Subscript)
                    and isinstance(node.slice, ast.Constant)
                    and isinstance(node.slice.value, str)):
                found.add(node.slice.value)
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                found.add(node.args[0].value)
        out[function.name] = found
    return out


class TestTheVocabularyAndTheLoadersAgree(unittest.TestCase):
    def setUp(self):
        self.by_function: dict[str, set[str]] = {}
        for name in MODULES:
            for function, keys in keys_read(
                    (PACKAGE / name).read_text(encoding="utf-8")).items():
                self.by_function[f"{name}:{function}"] = keys
        self.read = set().union(*self.by_function.values())
        self.vocabulary = set().union(*SCHEMA.values())

    def test_the_premise_the_loaders_were_found(self):
        """A register that found nothing would pass forever."""
        self.assertGreaterEqual(len(self.by_function), 12, sorted(self.by_function))
        self.assertGreater(len(self.read), 50)

    def test_every_key_a_loader_reads_is_in_the_vocabulary(self):
        """Otherwise a document using the new feature is rejected as unknown."""
        missing = sorted(self.read - self.vocabulary)
        self.assertEqual([], missing, "\n".join(
            f"{key!r} is read by "
            + ", ".join(sorted(where for where, keys in self.by_function.items()
                               if key in keys))
            + " and is in no SCHEMA entry" for key in missing))

    def test_every_key_in_the_vocabulary_is_read_by_a_loader(self):
        """Otherwise the vocabulary documents a key that does nothing."""
        stale = sorted(self.vocabulary - self.read)
        self.assertEqual([], stale, "\n".join(
            f"{key!r} is in SCHEMA at "
            + ", ".join(sorted(path or "the document"
                               for path, keys in SCHEMA.items() if key in keys))
            + " and no loader reads it" for key in stale))


if __name__ == "__main__":
    unittest.main()
