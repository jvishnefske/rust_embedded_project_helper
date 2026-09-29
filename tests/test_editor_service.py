"""The endpoints the editor is built on.

The status-code split is the design decision worth pinning. A half-typed
expression is 200 with ``ok: false`` and a character offset, because the editor
calls that endpoint on every keystroke and incomplete input is the normal case.
A document with model ERRORs is a 422, because generating from it would emit
Rust whose diagnostics point at generated lines instead of at the model.

Skips cleanly when FastAPI is absent, so the suite still runs on a bare Python.
"""

import unittest

try:
    from fastapi.testclient import TestClient

    from model_based.service import app

    CLIENT = TestClient(app)
except Exception:  # pragma: no cover - exercised only on a bare interpreter
    CLIENT = None


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestLanguage(unittest.TestCase):
    def test_the_palette_carries_all_three_spellings(self):
        body = CLIENT.get("/language").json()
        by_name = {fn["name"]: fn for fn in body["functions"]}
        self.assertEqual(by_name["tgamma"]["python"], "math.gamma({})")
        self.assertEqual(by_name["sqrt"]["rust"], "libm::sqrtf({})")

    def test_the_exclusions_are_served_with_their_reasons(self):
        excluded = {item["name"]: item["reason"] for item in CLIENT.get("/language").json()["excluded"]}
        self.assertIn("%", excluded)
        self.assertIn("fmod", excluded["%"])

    def test_transports_expose_capabilities_not_just_names(self):
        body = CLIENT.get("/transports").json()
        self.assertEqual(body["can"]["max_payload"], 8)
        self.assertFalse(body["udp"]["reliable"])
        self.assertIsNone(body["inproc"]["max_payload"])


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestExpression(unittest.TestCase):
    def test_a_valid_expression_renders_three_ways_and_evaluates(self):
        body = CLIENT.post("/expression", json={
            "expression": "sqrt(x) + 1", "variables": {"x": 4},
        }).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["rust"], "libm::sqrtf(x) + 1.0")
        self.assertEqual(body["c"], "sqrt(x) + 1.0")
        self.assertEqual(body["python"], "math.sqrt(x) + 1.0")
        self.assertEqual(body["value"], 3.0)
        self.assertTrue(body["needs_libm"])

    def test_half_typed_input_is_an_answer_rather_than_an_error(self):
        response = CLIENT.post("/expression", json={"expression": "sqrt(x"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["ok"])

    def test_a_refused_operator_explains_itself(self):
        body = CLIENT.post("/expression", json={"expression": "x ^ 2"}).json()
        self.assertIn("pow(x, y)", body["error"])
        self.assertEqual(body["position"], 2)

    def test_known_variables_restrict_what_may_be_referenced(self):
        body = CLIENT.post("/expression", json={
            "expression": "pos + speed", "known": ["pos"],
        }).json()
        self.assertFalse(body["ok"])
        self.assertIn("speed", body["error"])

    def test_the_parse_tree_is_returned_for_display(self):
        body = CLIENT.post("/expression", json={"expression": "a + b * c"}).json()
        self.assertEqual(body["ast"]["label"], "+")
        self.assertEqual(body["ast"]["children"][1]["label"], "*")


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestSystem(unittest.TestCase):
    def document(self) -> dict:
        return CLIENT.get("/example").json()

    def test_the_editor_page_is_served(self):
        for path in ("/", "/editor"):
            response = CLIENT.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("model-based", response.text)

    def test_the_example_validates_silently(self):
        """It is the first screen anybody sees."""
        body = CLIENT.post("/system/validate", json=self.document()).json()
        self.assertEqual(body["errors"], 0)
        self.assertEqual(body["warnings"], 0, body["findings"])

    def test_a_model_still_under_design_does_report(self):
        document = self.document()
        document["machines"][0]["states"].append({"name": "orphan"})
        body = CLIENT.post("/system/validate", json=document).json()
        self.assertEqual(body["errors"], 0)
        self.assertGreater(body["warnings"], 0)

    def test_a_finding_names_the_section_that_can_fix_it(self):
        document = self.document()
        document["channels"]["channels"][0]["transport"] = "udp"
        body = CLIENT.post("/system/validate", json=document).json()
        subjects = [f["subject"] for f in body["findings"]]
        self.assertTrue(any(s.startswith("channels:") for s in subjects), subjects)

    def test_generate_returns_the_whole_crate(self):
        body = CLIENT.post("/system/generate", json=self.document()).json()
        self.assertIn("Cargo.toml", body["sources"])
        self.assertIn("#![no_std]", body["sources"]["src/lib.rs"])

    def test_generation_is_refused_for_a_document_with_errors(self):
        document = self.document()
        document["equations"].append({"name": "broken", "expression": "x / 0"})
        response = CLIENT.post("/system/generate", json=document)
        self.assertEqual(response.status_code, 422)
        self.assertIn("division-by-zero", response.json()["detail"])

    def test_a_document_the_parser_cannot_read_is_a_finding(self):
        """A row with no `state` names nothing; there is no default to pick.

        This used to be a 422 with a stringified exception, which the editor
        could only show as a toast -- and a toast is the wrong place, because
        the problem is in the document and the findings panel is where the
        document's problems are read. It is diagnosed like every other
        problem now, naming the key and what the row accepts.
        """
        broken = {"machines": [{"name": "m", "transitions": [{"event": "e"}]}]}
        response = CLIENT.post("/system/validate", json=broken)
        self.assertEqual(response.status_code, 200)
        findings = response.json()["findings"]
        missing = [f for f in findings if f["code"] == "missing-key"]
        self.assertTrue(missing, findings)
        self.assertEqual("ERROR", missing[0]["severity"])
        self.assertIn("'state'", missing[0]["message"])
        self.assertIn("machines[].transitions[]", missing[0]["message"])
        # And it says loading stopped, so the reader knows the rest of the
        # document was never examined.
        stopped = [f for f in findings if f["code"] == "unreadable-document"]
        self.assertTrue(stopped, findings)
        self.assertIn("not the whole story", stopped[0]["message"])
        self.assertNotIn("Traceback", response.text)

    def test_a_document_the_parser_cannot_read_still_generates_nothing(self):
        """Reporting it rather than refusing the request must not mean the
        unreadable document quietly reaches the generator."""
        broken = {"machines": [{"name": "m", "transitions": [{"event": "e"}]}]}
        response = CLIENT.post("/system/generate", json=broken)
        self.assertEqual(response.status_code, 422)
        self.assertIn("missing-key", response.json()["detail"])

    def test_an_empty_machine_is_reported_rather_than_refused(self):
        """Absent sections are the normal state of a model under construction,
        so they are findings; only unreadable input is a parse error."""
        body = CLIENT.post("/system/validate", json={"machines": [{"name": "m"}]}).json()
        self.assertIn("no-initial", [f["code"] for f in body["findings"]])


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestCapabilities(unittest.TestCase):
    """What a hosted deployment can actually do, as opposed to what the tool
    knows how to do. The two differ, and the difference is operational."""

    def test_it_reports_every_chip_in_the_catalogue(self):
        from model_based.device import CHIPS

        body = CLIENT.get("/capabilities").json()
        self.assertEqual(set(body["chips"]), set(CHIPS))

    def test_an_unbuildable_chip_says_what_is_missing(self):
        """And names something a person can actually go and install.

        This was a substring check for "rustup" or "espup", which passes for a
        reason that mentions rustup and names nothing to run, and passes for a
        reason naming a tool nobody here has heard of. `service.INSTALLABLE` is
        the list of names that qualify, so adding a family means adding its
        installer there on purpose.
        """
        from model_based.service import INSTALLABLE

        body = CLIENT.get("/capabilities").json()
        for name, info in body["chips"].items():
            with self.subTest(name):
                if not info["buildable"]:
                    self.assertTrue(info["missing"], "unbuildable but no reason given")
                    for reason in info["missing"]:
                        self.assertTrue(
                            any(tool in reason for tool in INSTALLABLE),
                            f"{name}: {reason!r} names none of {INSTALLABLE}",
                        )

    def test_every_installable_tool_is_one_this_project_actually_uses(self):
        """Or the list becomes a place reasons go to be waved through.

        Each name has to appear in the code that would tell somebody to
        install it, which is the only thing that keeps the two in step.
        """
        import inspect

        from model_based import service, verify
        from model_based.service import INSTALLABLE

        sources = inspect.getsource(service) + inspect.getsource(verify)
        for tool in INSTALLABLE:
            with self.subTest(tool):
                self.assertIn(tool, sources)

    def test_the_wasm_block_greys_the_button_out_before_it_is_pressed(self):
        """The same treatment Web Serial gets, for the same reason.

        The alternative is a person waiting through a build to be shown a wall
        of cargo output whose first line was the only one that mattered.
        """
        from model_based.codegen_wasm import WASM_TARGET
        from model_based.service import INSTALLABLE

        body = CLIENT.get("/capabilities").json()
        self.assertIn("wasm", body)
        self.assertEqual(WASM_TARGET, body["wasm"]["target"])
        # Never a vendor's fork: a browser artefact must not need one, and the
        # `esp` toolchain ships no wasm32 std anyway.
        self.assertEqual("stable", body["wasm"]["toolchain"])
        self.assertEqual(bool(body["wasm"]["missing"]),
                         not body["wasm"]["buildable"])
        for reason in body["wasm"]["missing"]:
            self.assertTrue(any(tool in reason for tool in INSTALLABLE), reason)

    def test_it_names_the_secure_context_requirement(self):
        """The commonest deployment mistake, next to the rest of the answer."""
        note = CLIENT.get("/capabilities").json()["note"]
        self.assertIn("https", note)
        self.assertIn("secure context", note)

    def test_the_page_is_told_which_pyodide_to_load(self):
        """A pinned one, and never `latest`.

        A floating version is an untested runtime arriving in somebody's
        browser without a commit: the day it moves, the Python running the
        deployment path changes underneath a deployment nobody touched, and
        the bug report that follows is filed against a model.
        """
        from model_based.service import PYODIDE_VERSION

        pyodide = CLIENT.get("/capabilities").json()["pyodide"]
        self.assertEqual(PYODIDE_VERSION, pyodide["version"])
        self.assertNotIn("latest", pyodide["url"])
        self.assertIn(PYODIDE_VERSION, pyodide["url"])
        self.assertEqual("/pyodide/model_based.zip", pyodide["archive"])

    def test_an_air_gapped_deployment_can_point_it_somewhere_else(self):
        """The CDN is a default, not a requirement.

        A network that cannot reach jsdelivr -- or a browser whose policy will
        not load from it -- serves the same release from wherever it can, and
        the page follows without a rebuild.
        """
        import os
        import unittest.mock

        mirror = "https://mirror.example.internal/pyodide/v0.26.4/full/"
        with unittest.mock.patch.dict(os.environ, {"MBSE_PYODIDE_URL": mirror}):
            self.assertEqual(mirror,
                             CLIENT.get("/capabilities").json()["pyodide"]["url"])
        # And the override is read per request, not frozen at import: an
        # operator who sets it restarts the process, but a test that passed
        # only because of import order would be worthless.
        self.assertNotEqual(mirror,
                            CLIENT.get("/capabilities").json()["pyodide"]["url"])

    def test_an_unavailable_host_says_what_is_missing(self):
        """Same discipline as the chips: name a thing somebody can install.

        `/device/serial?target=` can put three different things on a socket,
        and two of them need something this machine may not have. Learning
        that from a bridge that connects and then says nothing is the most
        expensive way to learn it, so it is said here first.
        """
        from model_based.service import INSTALLABLE, SERIAL_TARGETS

        hosts = CLIENT.get("/capabilities").json()["hosts"]
        self.assertEqual({"virtual-host", "renode"}, set(hosts))
        for name in hosts:
            self.assertIn(name, SERIAL_TARGETS)
        for name, info in hosts.items():
            with self.subTest(name):
                self.assertEqual(bool(info["missing"]), not info["available"])
                for reason in info["missing"]:
                    self.assertTrue(
                        any(tool in reason for tool in INSTALLABLE),
                        f"{name}: {reason!r} names none of {INSTALLABLE}",
                    )
        self.assertIn("version", hosts["renode"])


@unittest.skipIf(CLIENT is None, "fastapi not installed")
class TestTheSerialBridge(unittest.TestCase):
    """One socket, three possible far ends, and the same bridge for all three.

    The bridge is written against `esp_rom.Link` and nothing else, so what
    `?target=` chooses is which implementation of that is on the other side.
    These cases pin the default -- the ESP ROM loader the browser's flasher was
    written against -- because the refactor that introduced the parameter must
    not have changed a byte of it, and pin the refusals, because a socket that
    accepts and then goes silent is indistinguishable from a model that
    produces no telemetry.
    """

    def bridge(self) -> str:
        """A planned build, without the cargo run that normally plans it.

        `/device/plan` populates `_BRIDGES` after building; seeding it here
        says the same thing in a test that has no toolchain. The simulator
        path does not exist, which the bridge already handles -- the ROM
        loader answers a sync whether or not there is an application behind
        it, and the sync is the part of the conversation being pinned.
        """
        from model_based.service import _BRIDGES

        _BRIDGES["test-bridge"] = {"chip": "esp32c3", "simulator": "/nonexistent/sim"}
        self.addCleanup(_BRIDGES.pop, "test-bridge", None)
        return "test-bridge"

    def test_a_socket_with_no_target_is_the_rom_loader_it_always_was(self):
        """The one exchange every flash starts with, over the socket."""
        from model_based.esp_rom import SYNC, SYNC_PAYLOAD, SlipReader, pack_request, parse_response

        with CLIENT.websocket_connect(f"/device/serial?key={self.bridge()}") as socket:
            socket.send_bytes(pack_request(SYNC, SYNC_PAYLOAD))
            packets = SlipReader().feed(socket.receive_bytes())
        self.assertTrue(packets, "the virtual device answered nothing")
        self.assertEqual(SYNC, parse_response(packets[0]).command)

    def test_the_control_channel_still_resets_the_part(self):
        """Text messages are the DTR/RTS lines, named by their effect."""
        import json

        with CLIENT.websocket_connect(f"/device/serial?key={self.bridge()}") as socket:
            socket.send_text(json.dumps({"signal": "reset"}))
            self.assertTrue(json.loads(socket.receive_text())["reset"])

    def test_an_unplanned_key_is_refused_rather_than_answered(self):
        from starlette.websockets import WebSocketDisconnect

        with self.assertRaises(WebSocketDisconnect) as caught:
            with CLIENT.websocket_connect("/device/serial?key=never-planned") as socket:
                socket.receive_bytes()
        self.assertEqual(1008, caught.exception.code)
        self.assertIn("plan first", caught.exception.reason)

    def test_an_unknown_target_is_refused_with_the_ones_that_exist(self):
        """Naming the valid values, because the caller is a page or a person
        and neither can read this file from where they are standing."""
        from starlette.websockets import WebSocketDisconnect

        from model_based.service import SERIAL_TARGETS

        with self.assertRaises(WebSocketDisconnect) as caught:
            with CLIENT.websocket_connect("/device/serial?target=nonesuch") as socket:
                socket.receive_bytes()
        self.assertEqual(1008, caught.exception.code)
        for name in SERIAL_TARGETS:
            self.assertIn(name, caught.exception.reason)

    def test_the_virtual_host_answers_its_own_loader_protocol(self):
        """And `/capabilities` and the bridge agree about whether it can.

        A deployment that advertises a host and then refuses the socket is
        worse than one that admits it has neither, because the page believes
        the first answer. So this skips on the reason `/capabilities` gave and
        fails if that reason was wrong.
        """
        from model_based.payload_loader import CMD_HELLO, FrameReader, frame

        host = CLIENT.get("/capabilities").json()["hosts"]["virtual-host"]
        if not host["available"]:
            self.skipTest(host["missing"][0])
        with CLIENT.websocket_connect("/device/serial?target=virtual-host") as socket:
            socket.send_bytes(frame(CMD_HELLO))
            replies, _rest = FrameReader().feed(socket.receive_bytes())
        self.assertTrue(replies, "the virtual host answered nothing")
        self.assertEqual(CMD_HELLO, replies[0].cmd)
        self.assertTrue(replies[0].ok)

    def test_an_unavailable_host_is_refused_with_a_reason(self):
        """And not accepted and left silent, which is the expensive failure.

        Whichever of the two is missing here, the answer has to be a sentence:
        the page cannot distinguish a bridge that will never speak from a
        model that has nothing to say.
        """
        from starlette.websockets import WebSocketDisconnect

        hosts = CLIENT.get("/capabilities").json()["hosts"]
        for target in ("virtual-host", "renode"):
            if hosts[target]["available"]:
                continue
            with self.subTest(target):
                with self.assertRaises(WebSocketDisconnect) as caught:
                    with CLIENT.websocket_connect(
                            f"/device/serial?target={target}") as socket:
                        socket.receive_bytes()
                self.assertEqual(1008, caught.exception.code)
                self.assertTrue(caught.exception.reason)
                # A close reason is capped at 123 bytes on the wire; a longer
                # one is not truncated, it fails the close.
                self.assertLessEqual(len(caught.exception.reason.encode()), 123)
