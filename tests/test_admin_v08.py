"""Administrator integration checks; temporary synthetic DB, no cloud requests."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app


ADMIN = "synthetic-admin-token-for-v08-tests"


class AdminWorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "demo.db"
        self.api = create_app(self.db, "sensor", "operator", "companion", False,
                              companion_memory_extractor=False, admin_token=ADMIN)
        self.client = TestClient(self.api)
        self.client.__enter__()
        self.admin = {"X-Admin-Token": ADMIN}
        self.chat = {"X-Companion-Token": ADMIN}

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def new_session(self):
        return self.client.post("/api/v1/companion/sessions", headers=self.chat).json()["session_id"]

    def add_memory(self):
        response = self.client.post("/api/v1/companion/memories", headers=self.chat,
                                    json={"content": "我喜欢黄梅戏。", "category": "interest", "pinned": True})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_admin_entry_and_credentials_are_separate_and_not_embedded(self):
        page = self.client.get("/admin")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<body data-workbench="true">', page.text)
        self.assertNotIn(ADMIN, page.text)
        self.assertNotIn('<body data-workbench="true">', self.client.get("/companion").text)
        for token in (None, "sensor", "operator", "companion"):
            headers = {"X-Admin-Token": token} if token else {}
            self.assertEqual(self.client.get("/api/v1/admin/status", headers=headers).status_code, 401)
            self.assertEqual(self.client.post("/api/v1/admin/backup", headers=headers).status_code, 401)
        info = self.client.get("/api/v1/admin/status", headers=self.admin)
        self.assertEqual(info.status_code, 200)
        self.assertEqual(info.json()["version"], "0.10.0")
        self.assertEqual(info.json()["mode"], "synthetic")
        self.assertEqual(info.headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertNotIn(ADMIN, info.text)
        self.assertNotIn("api_key", info.text.lower())
        self.assertEqual(self.client.get("/api/v1/care-tasks", headers={"X-Operator-Token": ADMIN}).status_code, 401)

    def test_disabled_or_shared_admin_configuration_fails_closed(self):
        with TestClient(create_app(Path(self.temp.name) / "disabled.db", "s", "o", "c", False,
                                  companion_memory_extractor=False, admin_token="")) as client:
            self.assertEqual(client.get("/admin").status_code, 200)
            self.assertEqual(client.get("/api/v1/admin/status", headers=self.admin).status_code, 503)
            self.assertEqual(client.post("/api/v1/companion/sessions", headers={"X-Companion-Token": "c"}).status_code, 200)
        with self.assertRaises(ValueError):
            create_app(self.db, ADMIN, "o", "c", False, admin_token=ADMIN)
        with self.assertRaises(ValueError):
            create_app(self.db, "s", "o", "c", False, admin_token="too-short")
        with self.assertRaises(ValueError):
            create_app(self.db, "s", "o", "c", False, admin_token="空格或汉字不能作为管理员HTTP头" * 2)

    def test_admin_edits_same_profile_and_context_uses_current_safe_version(self):
        memory = self.add_memory()
        session = self.new_session()
        endpoint = f"/api/v1/admin/sessions/{session}/context"
        empty = self.client.get(endpoint, headers=self.admin).json()
        self.assertIsNone(empty["last_turn"])
        self.assertEqual(empty["summary"], "")
        turn = self.client.post(f"/api/v1/companion/sessions/{session}/turns", headers=self.chat,
                               json={"turn_id": str(uuid4()), "message": "聊聊黄梅戏吧。"})
        self.assertEqual(turn.status_code, 200, turn.text)
        view = self.client.get(endpoint, headers=self.admin).json()
        self.assertEqual(view["snapshot_kind"], "current_safe_overview")
        self.assertEqual(view["last_turn"]["turn_id"], turn.json()["turn_id"])
        self.assertEqual(view["memories"][0]["memory_id"], memory["memory_id"])
        memory_path = f"/api/v1/companion/memories/{memory['memory_id']}"
        edited = self.client.patch(memory_path, headers=self.chat,
                                  json={"content": "我喜欢听评书。", "expected_version": memory["version"]})
        self.assertEqual(edited.status_code, 200, edited.text)
        profile = self.client.get("/api/v1/companion/profile", headers=self.chat).json()
        self.assertEqual(profile["groups"]["interest"][0]["memory_id"], memory["memory_id"])
        overview = self.client.get(endpoint, headers=self.admin).json()
        self.assertEqual(overview["memories"][0]["content"], "我喜欢听评书。")
        self.assertEqual(self.client.patch(memory_path, headers=self.chat,
                         json={"content": "旧修改", "expected_version": memory["version"]}).status_code, 409)
        self.assertEqual(self.client.get(endpoint, headers={"X-Admin-Token": "companion"}).status_code, 401)

    def test_forgotten_dependencies_never_return_in_admin_overview(self):
        memory = self.add_memory()
        session = self.new_session()
        self.client.post(f"/api/v1/companion/sessions/{session}/turns", headers=self.chat,
                         json={"turn_id": str(uuid4()), "message": "今天想聊黄梅戏。"})
        self.client.delete(f"/api/v1/companion/memories/{memory['memory_id']}?expected_version={memory['version']}", headers=self.chat)
        result = self.client.get(f"/api/v1/admin/sessions/{session}/context", headers=self.admin)
        self.assertTrue(result.json()["excluded"])
        self.assertEqual(result.json()["memories"], [])
        self.assertNotIn("黄梅戏", result.text)
        self.assertEqual(self.client.get(f"/api/v1/companion/sessions/{session}/turns", headers=self.chat).json()[0]["user_text"], "今天想聊黄梅戏。")

    def test_context_validation_is_read_only(self):
        session = self.new_session()
        before = self.client.get("/api/v1/companion/memory-status", headers=self.chat).json()["quota"]
        for _ in range(3):
            self.assertEqual(self.client.get(f"/api/v1/admin/sessions/{session}/context", headers=self.admin).status_code, 200)
        after = self.client.get("/api/v1/companion/memory-status", headers=self.chat).json()["quota"]
        self.assertEqual(before, after)
        self.assertEqual(self.client.get(f"/api/v1/admin/sessions/{uuid4()}/context", headers=self.admin).status_code, 404)
        self.assertEqual(self.client.get("/api/v1/admin/sessions/invalid/context", headers=self.admin).status_code, 422)

    def test_backup_is_authenticated_validated_and_never_cloud_work(self):
        from app import storage
        with patch("app.main.storage.maintenance", wraps=storage.maintenance) as backup:
            self.client.post("/api/v1/admin/backup", headers={"X-Admin-Token": "companion"})
            self.assertFalse(any(call.kwargs.get("force") for call in backup.call_args_list))
        result = self.client.post("/api/v1/admin/backup", headers=self.admin)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["healthy"])
        self.assertTrue(result.json()["last_backup_name"])
        with patch("app.main.storage.maintenance", return_value={"healthy": False}):
            failed = self.client.post("/api/v1/admin/backup", headers=self.admin)
        self.assertEqual(failed.status_code, 503)

    def test_admin_can_see_storage_fault_without_exposing_chat_data(self):
        bad = Path(self.temp.name) / "corrupt.db"
        bad.write_bytes(b"synthetic-damaged-database")
        app = create_app(bad, "s", "o", "c", False, companion_memory_extractor=False, admin_token=ADMIN)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/admin/status").status_code, 401)
            result = client.get("/api/v1/admin/status", headers=self.admin)
            self.assertEqual(result.status_code, 200)
            self.assertFalse(result.json()["storage"]["healthy"])
            self.assertEqual(result.json()["memory"], {"available": False})
            self.assertEqual(client.post("/api/v1/companion/sessions", headers={"X-Companion-Token": "c"}).status_code, 503)
        self.assertEqual(bad.read_bytes(), b"synthetic-damaged-database")


if __name__ == "__main__":
    unittest.main()
