"""Local no-code access stays same-origin and never authorizes care/sensor APIs."""
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.main import create_app


class LocalAccessTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = create_app(Path(self.temp.name) / "local.db", "s", "o", "c", False,
                              companion_memory_extractor=False, admin_token="")
        self.client = TestClient(self.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 45000))
        self.client.__enter__()
        self.headers = {"X-Huning-Local": "1", "Origin": "http://127.0.0.1:8000", "Sec-Fetch-Site": "same-origin"}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def test_local_page_and_data_without_credentials(self):
        page = self.client.get("/admin")
        self.assertIn('data-local-access="true"', page.text)
        self.assertIn('data-workbench="true"', page.text)
        self.assertNotIn("dev-companion-token", page.text)
        for path in ("/api/v1/companion/profile", "/api/v1/companion/memory-version", "/api/v1/admin/status"):
            self.assertEqual(self.client.get(path, headers=self.headers).status_code, 200, path)
        session = self.client.post("/api/v1/companion/sessions", headers=self.headers)
        self.assertEqual(session.status_code, 200, session.text)
        self.assertEqual(self.client.get("/api/v1/care-tasks", headers=self.headers).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/companion/profile", headers={**self.headers, "X-Companion-Token": "wrong"}).status_code, 401)

    def test_browser_cross_origin_and_host_bypasses_rejected(self):
        path = "/api/v1/companion/profile"
        cases = [
            {}, {**self.headers, "Host": "attacker.example"},
            {**self.headers, "Host": "localhost.attacker.example"},
            {**self.headers, "Origin": "http://attacker.example"},
            {**self.headers, "Origin": "http://127.0.0.1:8001"},
            {**self.headers, "Origin": "null"},
            {**self.headers, "Sec-Fetch-Site": "cross-site"},
            {**self.headers, "Sec-Fetch-Site": "none"},
            {**self.headers, "X-Huning-Local": ""},
        ]
        for headers in cases:
            self.assertEqual(self.client.get(path, headers=headers).status_code, 401, headers)
        for duplicate in ("Host", "Origin", "X-Huning-Local"):
            headers = list(self.headers.items()) + [(duplicate, self.headers.get(duplicate, "127.0.0.1:8000"))]
            if duplicate == "Host":
                headers.append(("Host", "127.0.0.1:8000"))
            self.assertEqual(self.client.get(path, headers=headers).status_code, 401)
        preflight = self.client.options(path, headers={"Origin": "http://attacker.example", "Access-Control-Request-Headers": "X-Huning-Local"})
        self.assertNotIn("access-control-allow-origin", preflight.headers)

    def test_remote_socket_cannot_spoof_forwarding_headers(self):
        with TestClient(self.app, base_url="http://127.0.0.1:8000", client=("192.0.2.10", 45000)) as remote:
            self.assertNotIn('data-local-access="true"', remote.get("/admin").text)
            headers = {**self.headers, "X-Forwarded-For": "127.0.0.1", "Forwarded": "for=127.0.0.1"}
            self.assertEqual(remote.get("/api/v1/companion/profile", headers=headers).status_code, 401)
            self.assertEqual(remote.get("/api/v1/admin/status", headers=headers).status_code, 503)
            self.assertEqual(remote.get("/api/v1/companion/profile", headers={"X-Companion-Token": "c"}).status_code, 200)

    def test_document_upload_and_memory_edit_use_local_authorization(self):
        path = "/api/v1/companion/imports"
        headers = {**self.headers, "X-File-Name": quote("合成档案.txt")}
        data = "兴趣：喜欢黄梅戏。".encode()
        self.assertEqual(self.client.post(path, content=data).status_code, 401)
        uploaded = self.client.post(path, headers=headers, content=data)
        self.assertEqual(uploaded.status_code, 202, uploaded.text)
        item = uploaded.json()
        again = self.client.post(path, headers=headers, content=data).json()
        self.assertEqual(item["document_id"], again["document_id"])
        self.assertEqual(len(self.client.get(path, headers=self.headers).json()), 1)
        status_path = path + "/" + item["document_id"]
        self.assertEqual(self.client.get(status_path, headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post(status_path + "/retry", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.post(path, headers=headers, content=b"x" * (10 * 1024 * 1024 + 1)).status_code, 413)
        self.assertEqual(self.client.post(path, headers={**self.headers, "X-File-Name": "bad.exe"}, content=b"MZ").status_code, 422)
        memory_path = "/api/v1/companion/memories"
        memory = self.client.post(memory_path, headers=self.headers,
            json={"content": "我走路需要手杖。", "category": "physical", "event_at": "2026-09-12T10:00:00+08:00"})
        self.assertEqual(memory.status_code, 200, memory.text)
        value = memory.json()
        edited = self.client.patch(memory_path + "/" + value["memory_id"], headers=self.headers,
            json={"content": "我走路需要手杖，慢慢走。", "event_at": None, "expected_version": value["version"]})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertIsNone(edited.json()["event_at"])
        self.assertEqual(self.client.patch(memory_path + "/" + value["memory_id"], headers=self.headers,
            json={"content": "旧修改", "expected_version": value["version"]}).status_code, 409)


if __name__ == "__main__":
    unittest.main()
