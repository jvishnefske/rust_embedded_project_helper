"""The deployment path, as it will be run: inside a browser tab.

The page loads Pyodide, fetches `/pyodide/model_based.zip`, unpacks it onto
`sys.path` and calls `model_based.deploy.describe_payload`. Nothing in that
sentence can be checked by running this package the ordinary way, so these
cases check the two halves of it separately and as literally as a test on this
side of the network can.

The archive half: that what the endpoint serves is this package and nothing
else, that it is byte-identical across requests so its ETag means something,
that an ETag offered back gets a 304, and -- the one that would actually catch
a broken archive -- that a Python which has never seen this repository can
extract those bytes and import from them.

The Pyodide half: that `deploy.py` stays runnable in a tab. There is no
filesystem, no process to fork and no socket in that runtime, so the module is
parsed and its imports are checked against a denylist. That is a weaker test
than running it under Pyodide and a much cheaper one, and it catches the thing
that actually happens: somebody six months from now adds a `Path(...)` to a
module whose docstring says it must not have one, every test on the server
passes, and the page dies on import in front of a user.

Skips cleanly when FastAPI is absent, so the suite still runs on a bare Python.
"""

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

try:
    from fastapi.testclient import TestClient

    from model_based.service import app

    CLIENT = TestClient(app)
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    CLIENT = None

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "model_based"
EXAMPLE = PACKAGE / "example-system.json"
ARCHIVE = "/pyodide/model_based.zip"


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestTheArchive(unittest.TestCase):
    """What `/pyodide/model_based.zip` serves, and what it leaves out."""

    def archive(self) -> bytes:
        response = CLIENT.get(ARCHIVE)
        self.assertEqual(200, response.status_code)
        return response.content

    def test_it_is_this_package_and_nothing_around_it(self):
        """A zip is only enough because everything in it is a `.py` file.

        The moment something here needs a compiler, or reaches for a data file
        beside itself, this endpoint stops being a copy of a directory and
        starts being a build system -- so the archive's contents are pinned.
        """
        names = zipfile.ZipFile(io.BytesIO(self.archive())).namelist()
        self.assertIn("model_based/__init__.py", names)
        for name in names:
            with self.subTest(name):
                # The top-level directory is the package, so `sys.path` gains
                # the directory the archive unpacks into and `import
                # model_based` works with no further arrangement.
                self.assertTrue(name.startswith("model_based/"), name)
                self.assertTrue(name.endswith(".py"), name)
                self.assertNotIn("__pycache__", name)
        self.assertNotIn("model_based/editor.html", names)

    def test_it_carries_the_emitter_the_page_deploys_with(self):
        """Which is the only reason the page wants the archive at all."""
        if not (PACKAGE / "wasm_emit.py").exists():
            self.skipTest("wasm_emit is not available yet")
        names = zipfile.ZipFile(io.BytesIO(self.archive())).namelist()
        self.assertIn("model_based/wasm_emit.py", names)
        self.assertIn("model_based/deploy.py", names)

    def test_two_requests_produce_the_same_bytes_and_the_same_etag(self):
        """Or the ETag is noise and every reload refetches a quarter of a MB.

        Nothing about a zip is deterministic by default: member order follows
        whatever the filesystem walk returned, and every entry carries an
        mtime that a fresh checkout or a container rebuild changes. Both are
        pinned, so the digest is a fact about the sources.
        """
        first = CLIENT.get(ARCHIVE)
        second = CLIENT.get(ARCHIVE)
        self.assertEqual(first.content, second.content)
        self.assertEqual(first.headers["ETag"], second.headers["ETag"])
        self.assertTrue(first.headers["ETag"].startswith('"'),
                        "a strong ETag, so the bytes really are interchangeable")

    def test_an_etag_offered_back_gets_a_304_with_no_body(self):
        etag = CLIENT.get(ARCHIVE).headers["ETag"]
        response = CLIENT.get(ARCHIVE, headers={"If-None-Match": etag})
        self.assertEqual(304, response.status_code)
        self.assertEqual(b"", response.content)
        self.assertEqual(etag, response.headers["ETag"])

    def test_a_stale_etag_gets_the_archive(self):
        response = CLIENT.get(ARCHIVE, headers={"If-None-Match": '"not-this-one"'})
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.content)

    def test_what_it_serves_can_actually_be_imported(self):
        """The check the other cases in this class are a proxy for.

        Extracted to a directory of its own and imported by a SUBPROCESS whose
        `sys.path` is that directory and nothing else, so the copy in this
        repository cannot be what answers -- which is exactly the arrangement
        the tab is in. `-S` keeps site-packages out of it too, so an installed
        copy of this project cannot stand in for the archive either.

        This is the one place in the deployment path allowed near a
        filesystem. It is a test, not the Pyodide surface.
        """
        blob = self.archive()
        with tempfile.TemporaryDirectory() as tmp:
            zipfile.ZipFile(io.BytesIO(blob)).extractall(tmp)
            probe = (
                "import model_based, model_based.deploy as d;"
                "print(d.__file__);"
                "print(callable(d.describe_payload))"
            )
            done = subprocess.run(
                [sys.executable, "-S", "-c", probe],
                capture_output=True, text=True, timeout=120,
                cwd=tmp, env={**os.environ, "PYTHONPATH": tmp},
            )
            self.assertEqual(0, done.returncode, done.stderr)
            where, callable_ = done.stdout.splitlines()
            self.assertTrue(Path(where).resolve().is_relative_to(Path(tmp).resolve()),
                            f"{where} is not the extracted copy")
            self.assertEqual("True", callable_)


class TestTheSurfaceRunsInABrowser(unittest.TestCase):
    """`deploy.py` has to import and run under Pyodide, which has no OS.

    Read off the source rather than off a running Pyodide, deliberately: this
    suite must pass on a bare interpreter with nothing installed, and a case
    that needed a browser would be a case that never gates a merge.
    """

    #: What Pyodide either does not have or cannot honour. `subprocess` is the
    #: sharpest of them -- it imports in a tab and then fails at the call, so
    #: nothing catches it until somebody presses Deploy.
    DENIED = ("os", "pathlib", "subprocess", "shutil", "tempfile", "socket", "urllib")

    def tree(self) -> ast.Module:
        return ast.parse((PACKAGE / "deploy.py").read_text(encoding="utf-8"))

    def test_it_imports_nothing_a_tab_does_not_have(self):
        for node in ast.walk(self.tree()):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                with self.subTest(name=name, line=node.lineno):
                    self.assertNotIn(name.split(".")[0], self.DENIED)

    def test_it_never_opens_a_file(self):
        """There is nothing to open: the document arrives as an argument."""
        for node in ast.walk(self.tree()):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotEqual("open", node.func.id, f"line {node.lineno}")

    def test_the_surface_really_is_one_function(self):
        """The claim the module docstring makes, checked rather than trusted.

        A second public entry point is the page learning how a payload is
        built, which is the page becoming a second implementation of it.
        """
        public = [node.name for node in self.tree().body
                  if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and not node.name.startswith("_")]
        self.assertEqual(["describe_payload"], public)


class TestDescribingAPayload(unittest.TestCase):
    """The one function, over the document the editor opens with."""

    def test_it_describes_the_worked_example(self):
        if not (PACKAGE / "wasm_emit.py").exists():
            self.skipTest("wasm_emit is not available yet")
        import base64
        import hashlib

        from model_based.deploy import describe_payload

        described = describe_payload(json.loads(EXAMPLE.read_text(encoding="utf-8")))
        blob = base64.b64decode(described["payload"])
        self.assertEqual(len(blob), described["size"])
        # The digest is of the PAYLOAD and not of the module, because that is
        # what the loader recomputes from the part's flash. Getting this the
        # other way round would produce a mismatch on every successful deploy.
        self.assertEqual(hashlib.sha256(blob).hexdigest(), described["sha256"])
        # The frames to drive with and the frames the model predicts. Without
        # them the page can deploy and has nothing to say about what it got.
        self.assertTrue(described["steps"])
        for step in described["steps"]:
            self.assertIn("frame_hex", step)
            self.assertIn("expected", step)
        for timer in described["timers"]:
            self.assertIn("event", timer)
            self.assertIn("period_ms", timer)
        self.assertIsInstance(described["imports"], list)

    def test_the_two_artefacts_are_the_two_different_things_they_claim(self):
        """Preview takes the module; deploy takes the payload.

        `WebAssembly.instantiate` will not accept a packed payload and
        `PayloadLoader` will not accept a bare module, so a page handed the
        wrong one of the two fails at the far end of whichever button was
        pressed -- and the bug reads as a broken model. Nothing in the shapes
        of the two base64 strings stops them being swapped, so the magic at
        the front of each is asserted, and the payload is unpacked to check
        that the module inside it really is the module handed out beside it.
        """
        if not (PACKAGE / "wasm_emit.py").exists():
            self.skipTest("wasm_emit is not available yet")
        import base64

        from model_based.deploy import describe_payload
        from model_based.payload import MAGIC, parse_payload

        described = describe_payload(json.loads(EXAMPLE.read_text(encoding="utf-8")))
        module = base64.b64decode(described["wasm"])
        blob = base64.b64decode(described["payload"])
        self.assertEqual(b"\x00asm\x01\x00\x00\x00", module[:8])
        self.assertEqual(MAGIC, blob[:4])
        self.assertEqual(len(module), described["wasm_size"])
        self.assertLess(described["wasm_size"], described["size"],
                        "the payload wraps the module, so it cannot be smaller")
        _header, carried = parse_payload(blob)
        self.assertEqual(module, carried)

    def test_a_document_with_no_device_says_so(self):
        """Rather than emitting a payload for a part nobody named."""
        from model_based.deploy import describe_payload

        with self.assertRaises(ValueError) as caught:
            describe_payload({"name": "nothing-to-flash"})
        self.assertIn("device", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
