"""Product UI boundaries and natural short replies; all data/model calls synthetic."""
import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.companion import FALLBACK_REPLY, WELCOME_REPLY, validate_model_reply
from app.main import create_app


class AssetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class ProductWebTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.client = TestClient(create_app(
            Path(self.temp.name) / "demo.db", "sensor", "operator", "companion",
            lambda message, history, cards: "您慢慢说，我在听。",
            companion_memory_extractor=False, admin_token="",
        ))
        self.client.__enter__()
        self.headers = {"X-Companion-Token": "companion"}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def test_external_modules_strict_csp_and_bounded_static_root(self):
        page = self.client.get("/companion")
        parser = AssetParser()
        parser.feed(page.text)
        self.assertNotIn("unsafe-inline", page.headers["content-security-policy"])
        self.assertNotIn("unsafe-eval", page.headers["content-security-policy"])
        scripts = [attrs for tag, attrs in parser.tags if tag == "script"]
        self.assertEqual(len(scripts), 1)
        self.assertEqual(scripts[0].get("type"), "module")
        for tag, attrs in parser.tags:
            self.assertNotEqual(tag, "style")
            self.assertNotIn("style", attrs)
            self.assertFalse(any(name.lower().startswith("on") for name in attrs))
        module_names = ("app", "core", "messages", "chat", "memory", "workbench")
        for name in module_names:
            response = self.client.get(f"/companion/static/{name}.js")
            self.assertEqual(response.status_code, 200, name)
            self.assertIn("javascript", response.headers["content-type"])
            self.assertEqual(response.headers["cache-control"], "no-cache")
            self.assertNotIn("innerHTML", response.text)
            self.assertNotRegex(response.text, r"window\.(?:state|adminToken)\s*=")
            # Relative imports must resolve to served source, not a CDN or a build-only alias.
            for relative in re.findall(r'from\s+[\'\"](\./[^\'\"]+)[\'\"]', response.text):
                self.assertEqual(self.client.get("/companion/static/" + relative[2:]).status_code, 200)
        css = self.client.get("/companion/static/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("text/css", css.headers["content-type"])
        self.assertIn("prefers-reduced-motion", css.text)
        cached = self.client.get("/companion/static/styles.css", headers={"If-None-Match": css.headers["etag"]})
        self.assertEqual(cached.status_code, 304)
        for path in (".env", "%2e%2e/%2e%2e/.env", "%2e%2e/main.py", "missing.js"):
            self.assertEqual(self.client.get("/companion/static/" + path).status_code, 404)

    def test_single_sentence_is_success_in_json_and_sse(self):
        session = self.client.post("/api/v1/companion/sessions", headers=self.headers).json()
        self.assertEqual(session["reply"], WELCOME_REPLY)
        endpoint = f"/api/v1/companion/sessions/{session['session_id']}/turns"
        response = self.client.post(endpoint, headers=self.headers,
                                    json={"turn_id": str(uuid4()), "message": "我想慢慢说。"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reply"], "您慢慢说，我在听。")
        self.assertEqual(response.json()["generation_mode"], "model")
        streamed = self.client.post(endpoint + "/stream", headers=self.headers,
                                   json={"turn_id": str(uuid4()), "message": "先听我说就好。"})
        self.assertEqual(streamed.status_code, 200)
        self.assertIn("event: done", streamed.text)
        self.assertNotIn("event: error", streamed.text)
        self.assertNotIn(FALLBACK_REPLY, streamed.text)

    def test_workbench_has_only_product_navigation_and_memory_editor(self):
        page = self.client.get("/admin").text
        self.assertIn('data-panel="chat"', page)
        self.assertIn('data-panel="profile"', page)
        self.assertIn('id="importFile"', page)
        self.assertIn('id="memoryAddEventAt"', page)
        for removed in ("adminInspector", "workbenchStatus", "memoryTabs", "clearMemoriesButton", "memoryAddPinned"):
            self.assertNotIn(removed, page)
        source = (Path(__file__).resolve().parents[1] / "app" / "web" / "workbench.js").read_text(encoding="utf-8-sig")
        self.assertNotIn("/status", source)
        self.assertNotIn("/context", source)

    def test_style_changes_do_not_remove_safety_or_length_boundaries(self):
        for text in ("好的", "您慢慢说，我在听。", "春天来了。花开了。院子很热闹。窗边很亮。我们聊聊花。也可以说说天气。"):
            self.assertEqual(validate_model_reply(text), text)
        for text in ("", "花" * 301, "我是您的女儿。", "请您多吃一片药。", "我已经帮您报警。"):
            self.assertIsNone(validate_model_reply(text))
        for text in (WELCOME_REPLY, FALLBACK_REPLY):
            self.assertFalse(any(word in text for word in ("联调", "测试数据", "Token", "RAG")))


if __name__ == "__main__":
    unittest.main()
