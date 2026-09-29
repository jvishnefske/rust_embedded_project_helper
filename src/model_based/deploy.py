"""One function, so the page has one thing to call.

The browser deployment path runs this module inside Pyodide. The page loads a
zip of this package onto `sys.path`, imports this one name, hands it the
document it already has in memory as a plain dict, and gets back everything it
needs to deploy: the payload to send, the digest to check the far end against,
the timers to drive, the exchange script to drive them with, and the imports
the host must answer.

ONE FUNCTION, TWO ARTEFACTS, AND WHY THAT IS NOT A CONTRADICTION. The page
does two different things with a model. "Preview in this page" instantiates it
with `WebAssembly.instantiate`, which takes a bare module and nothing else.
"Deploy" hands it to `PayloadLoader`, which takes a packed payload -- header,
timer table and module -- and would reject a bare one. So the answer carries
`wasm` AND `payload`. Returning only one of them does not simplify anything;
it moves the packing or the unpacking into JavaScript, and the packing is the
one thing in this path that must exist in exactly one place. The surface is
one function because Pyodide should have one entry point; the function returns
two artefacts because preview and deploy consume different bytes.

WHY THE SURFACE IS EXACTLY ONE FUNCTION. Every name the page reaches across
the Python boundary is a name that has to keep working in two runtimes at once
-- CPython on the server and a CPython compiled to WebAssembly in a tab -- and
every one of them is a thing that can be half-ported. A second entry point
would also invite the page to sequence the steps itself: emit, then pack, then
script, then digest. That sequence is a fact about how a payload is built, it
lives in Python, and the moment the page knows it, the page is a second
implementation of it -- written in JavaScript, in a file with no tests, drifting.
So the page asks one question and gets one answer, and `describe_payload` is
the whole API. Adding a second function here should feel like an API change,
because it is one.

WHAT THIS MODULE MAY NOT DO. It must import and run under Pyodide, where there
is no process to fork, no port to open and no filesystem worth the name. So:
no `subprocess`, no `os`, no `pathlib`, no `tempfile`, no sockets, no network,
and nothing read from or written to disk. `tests/test_pyodide.py` asserts that
with `ast` rather than trusting this paragraph, because the failure mode is a
page that loads, runs for a while and then dies on an import somebody added in
good faith six months from now. The collaborating modules are imported inside
the function for the same reason they are elsewhere in this project: they are
landing in parallel, and an import error should be a sentence about what is
missing rather than a traceback at module load that takes the whole page down.

WHAT IT DOES NOT DO. It does not deploy anything. It describes a payload; the
loader protocol, the wire and the far end are somebody else's problem, and
keeping them out of here is what lets this run in a tab at all. It also does
not build: there is no cargo in a browser, so the module it describes comes
from `wasm_emit`, which emits WebAssembly directly from the document.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any


def _emitter() -> tuple[Any, Any]:
    """`wasm_emit` and `payload`, or a sentence saying which one is missing.

    Imported here rather than at module scope so that this module loads in a
    build where they do not exist yet, and so that the page's first call fails
    with something readable instead of the page failing to start.
    """
    try:
        from model_based import payload as payload_module
        from model_based import wasm_emit as wasm_emit_module
    except ImportError as exc:
        raise RuntimeError(
            f"this build cannot emit a payload: {exc}. "
            "`model_based.wasm_emit` turns a document into a WebAssembly "
            "module and `model_based.payload` wraps it for the loader; "
            "without both there is nothing to describe."
        ) from None
    for module, wanted in ((wasm_emit_module, "emit_module"),
                           (payload_module, "pack_payload")):
        if not hasattr(module, wanted):
            raise RuntimeError(
                f"{module.__name__} has no {wanted!r}: this build pairs a "
                "deploy path with an emitter that does not match it."
            )
    return wasm_emit_module, payload_module


def describe_payload(document_dict: dict[str, Any]) -> dict[str, Any]:
    """Everything the page needs to deploy this document, in one dict.

    `document_dict` is the document as JSON, which is what the editor is
    holding anyway -- not a `SystemDocument`, because constructing one of those
    in JavaScript is exactly the boundary this module exists to avoid.

    The answer:

    - ``wasm``       the BARE MODULE, base64. What `WebAssembly.instantiate`
                     takes, and so what the page previews with.
    - ``payload``    the PACKED PAYLOAD, base64: header, timer table and that
                     same module. What `PayloadLoader` takes, and so what the
                     page deploys. A page given only one of the two would have
                     to build the other, and the header layout is precisely
                     what must not be written a second time in JavaScript.
    - ``sha256``     the digest OF THE PACKED PAYLOAD. What the host built and
                     sent, end to end, including the header it wrote.
    - ``module_sha256``
                     the digest OF THE BARE MODULE, and **this is the one the
                     loader's `DIGEST` answers with**. Read the note below
                     before using either.
    - ``size``       the packed payload in bytes -- it is what gets written,
                     so it is what the progress bar and the "will this fit"
                     question are about.
    - ``wasm_size``  the bare module in bytes, so a page can show both figures
                     without decoding base64 to measure one of them.
    - ``timers``     each timer's event name and period, in `tick` index
                     order, which is also the order `push_stream` fires in.
    - ``steps``      the exchange script: the frames to drive the part with
                     and the frames the MODEL says come back. The same
                     `verify.default_script` the command-line verification
                     uses, so the page's comparison is this project's
                     comparison and not a second one that agrees on the easy
                     cases.
    - ``imports``    the functions the host must supply for this module to
                     instantiate. A host missing one produces a link error
                     naming a symbol; this lets the page say which host
                     cannot run this model before it tries.

    TWO DIGESTS, AND WHICH ONE ATTESTS WHAT. `payload.py` uses the word
    "payload" for THE WASM BYTES -- its header's `payload_len` and
    `payload_crc32` are both measured over the module, not over the container
    that carries it. So the loader's `DIGEST`, which reports what the part
    recomputed from its own flash, answers with the digest of the MODULE. That
    is the right thing for it to attest: the container's header is written by
    the device itself at END, from its own constants, so hashing it would be
    the part checking its own arithmetic rather than checking what arrived.

    Both digests are returned because both questions get asked, and a caller
    that had only one would compute the other -- which is how the page ended
    up hashing bytes in JavaScript, and why it could not do it at all outside
    a secure context, `crypto.subtle` being unavailable over plain http. A
    digest stage that reports "not checked" because of the page's URL scheme
    is a verification gap created by an API shape, so the API changed.

    Compare `module_sha256` against `DigestReply.payload_sha256`. Comparing
    `sha256` against it will always fail, and the failure will look like a
    corrupt deploy rather than like a mistake in the comparison.

    Raises `ValueError` for a document that cannot be deployed -- one that will
    not parse, or one with no `device` section -- and `RuntimeError` when this
    build has no emitter. Both are sentences, because the only reader is a
    person looking at a page.
    """
    from model_based import verify
    from model_based.project import document_from_dict

    try:
        document = document_from_dict(document_dict)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"malformed document: {exc}") from None

    binding = document.device
    if binding is None:
        raise ValueError(
            "the document has no `device` section, so there is nothing to "
            "deploy: a payload needs to know which machine runs on the part "
            "and which messages reach it."
        )

    # After the document, so that a request with nothing to deploy is told
    # that rather than being told about a missing emitter it would not have
    # reached anyway.
    wasm_emit, payload = _emitter()

    module = wasm_emit.emit_module(document, binding)
    blob = payload.pack_payload(document, binding, module)

    return {
        "wasm": base64.b64encode(module).decode("ascii"),
        "payload": base64.b64encode(blob).decode("ascii"),
        "sha256": hashlib.sha256(blob).hexdigest(),
        # The one `DIGEST` answers with. See "two digests" above.
        "module_sha256": hashlib.sha256(module).hexdigest(),
        "size": len(blob),
        "wasm_size": len(module),
        "timers": [{"event": timer.event, "period_ms": timer.period_ms}
                   for timer in binding.timers],
        "steps": [step.as_dict() for step in verify.default_script(document, binding)],
        "imports": list(wasm_emit.imported_functions(document, binding)),
    }
