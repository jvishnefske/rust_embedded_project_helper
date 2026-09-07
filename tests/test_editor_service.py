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
