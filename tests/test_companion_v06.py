import asyncio
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from fastapi import BackgroundTasks

from app import local_memory
from app.companion import (
    CompanionMessage, complete_companion_turn, prepare_companion_messages,
    start_companion_turn, CompanionTurnPending,
)
from app.main import create_app
from app.memory_extraction import run_memory_extraction


class CompanionV06Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "local.db"
        self.headers = {"X-Companion-Token": "test-companion"}
        self.app = create_app(self.db, "test-sensor", "test-operator", "test-companion",
                              False, companion_memory_extractor=False)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def session(self):
        return self.client.post("/api/v1/companion/sessions", headers=self.headers).json()["session_id"]

    def test_profile_edit_is_memory_edit_with_conflict_and_token_isolation(self):
        added = self.client.post("/api/v1/companion/memories", headers=self.headers,
                                 json={"content": "请叫我棋友", "category": "address", "pinned": True})
        self.assertEqual(added.status_code, 200, added.text)
        memory = added.json()
        endpoint = "/api/v1/companion/memories/" + memory["memory_id"]
        edited = self.client.patch(endpoint, headers=self.headers,
                                  json={"content": "请叫我花友", "expected_version": memory["version"]})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.client.patch(endpoint, headers=self.headers,
                         json={"content": "陈旧编辑", "expected_version": memory["version"]}).status_code, 409)
        profile = self.client.get("/api/v1/companion/profile", headers=self.headers).json()
        self.assertEqual(profile["groups"]["address"][0]["content"], "请叫我花友")
        self.assertEqual(len(self.client.get(endpoint + "/history", headers=self.headers).json()), 2)
        for route in ("profile", "memory-status", "memories"):
            self.assertEqual(self.client.get("/api/v1/companion/" + route,
                headers={"X-Companion-Token": "test-operator"}).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/companion/memories", headers=self.headers,
                         json={"content": "电话13812345678"}).status_code, 422)
        self.assertEqual(self.client.patch(endpoint, headers=self.headers,
                         json={"content": None, "expected_version": edited.json()["version"]}).status_code, 422)

    def test_100_rounds_use_incremental_tail_preserve_pinned_fact_and_rebuild(self):
        memory = local_memory.save_memory(self.db, "合成爱好是黄梅戏", category="interest", pinned=True)
        session_id = UUID(self.session())
        prompt = Path("docs/companion_prompt.md").read_text(encoding="utf-8")
        for index in range(100):
            started = start_companion_turn(self.db, session_id,
                CompanionMessage(turn_id=uuid4(), message=f"第{index}轮：今天看看窗外"),
                fingerprint_key="test-companion")
            prepared = prepare_companion_messages(started, prompt)
            self.assertTrue(prepared.fits)
            self.assertLessEqual(sum(len(m["content"]) for m in prepared.messages), 6000)
            self.assertIn(memory["memory_id"], [item.memory_id for item in started.memories])
            if index > 10:
                self.assertLessEqual(len(started.history_messages), 11)
                self.assertEqual(started.history_offset, 0)  # Keyset tail; no OFFSET cursor.
            complete_companion_turn(self.db, started, "我听到了。我们慢慢聊。",
                                   summary=prepared.summary, summary_cursor=prepared.summary_cursor)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companion_turns").fetchone()[0], 100)
            connection.execute("UPDATE companion_sessions SET summary = ''")
            connection.commit()
        rebuilt = start_companion_turn(self.db, session_id,
            CompanionMessage(turn_id=uuid4(), message="继续聊"), fingerprint_key="test-companion")
        self.assertEqual(rebuilt.history_offset, 0)
        self.assertFalse(rebuilt.proposed_summary)  # Rebuild belongs to durable worker, not foreground slicing.
        self.assertLessEqual(len(rebuilt.proposed_summary), 600)

    def test_forgetting_invalidates_summary_and_inflight_response_cannot_restore_it(self):
        session_id = UUID(self.session())
        item = local_memory.save_memory(self.db, "喜欢合成秘密花园", pinned=True)
        first = start_companion_turn(self.db, session_id,
            CompanionMessage(turn_id=uuid4(), message="秘密花园"), fingerprint_key="test-companion")
        complete_companion_turn(self.db, first, "听起来很美。我们聊聊花吧。")
        inflight = start_companion_turn(self.db, session_id,
            CompanionMessage(turn_id=uuid4(), message="继续说"), fingerprint_key="test-companion")
        local_memory.delete_memory(self.db, item["memory_id"], item["version"])
        complete_companion_turn(self.db, inflight, "您喜欢秘密花园。我们聊花吧。",
                               summary="秘密花园", summary_cursor=2)
        after = start_companion_turn(self.db, session_id,
            CompanionMessage(turn_id=uuid4(), message="你好"), fingerprint_key="test-companion")
        packed = prepare_companion_messages(after, "合成测试提示")
        self.assertNotIn("秘密花园", str(packed.messages))
        self.assertEqual(len(after.history_messages), 1)
        history = self.client.get(f"/api/v1/companion/sessions/{session_id}/turns", headers=self.headers).json()
        self.assertEqual(len(history), 3)  # Accepted pending input is visible too; forget is not transcript deletion.

    def test_manual_memory_available_without_model_or_bailian_and_cross_session(self):
        session_id = self.session()
        response = self.client.post(f"/api/v1/companion/sessions/{session_id}/turns/stream",
            headers=self.headers, json={"turn_id": str(uuid4()), "message": "请记住：我喜欢黄梅戏"})
        self.assertEqual(response.status_code, 200)
        self.assertLess(response.text.index("event: done"), response.text.index("event: end"))
        run_memory_extraction(self.db, False, force=True)
        memories = self.client.get("/api/v1/companion/memories", headers=self.headers).json()
        # The real worker can hold the non-blocking organizer lock after done.
        # Wait for its durable commit, not for an inline SSE memory side effect.
        deadline = time.monotonic() + 3
        while not memories and time.monotonic() < deadline:
            time.sleep(0.02)
            run_memory_extraction(self.db, False, force=True)
            memories = self.client.get("/api/v1/companion/memories", headers=self.headers).json()
        self.assertEqual(len(memories), 1)
        second = start_companion_turn(self.db, UUID(self.session()),
            CompanionMessage(turn_id=uuid4(), message="黄梅戏"), fingerprint_key="test-companion")
        self.assertEqual(second.memories[0].content, memories[0]["content"])
        self.client.delete(f"/api/v1/companion/sessions/{session_id}", headers=self.headers)
        self.assertEqual(len(local_memory.list_memories(self.db)), 1)
        state = self.client.get("/api/v1/companion/memory-status", headers=self.headers).json()
        self.assertEqual(state["mode"], "local")
        self.assertFalse(state["extraction_enabled"])

    def test_one_pending_turn_per_session_and_restart_releases_it(self):
        session_id = UUID(self.session())
        request = CompanionMessage(turn_id=uuid4(), message="第一轮")
        start_companion_turn(self.db, session_id, request, fingerprint_key="test-companion")
        with self.assertRaises(CompanionTurnPending):
            start_companion_turn(self.db, session_id,
                CompanionMessage(turn_id=uuid4(), message="第二轮"), fingerprint_key="test-companion")
        self.client.__exit__(None, None, None)
        self.client = TestClient(self.app)
        self.client.__enter__()
        retried = start_companion_turn(self.db, session_id, request, fingerprint_key="test-companion")
        self.assertIsNone(retried.existing_response)

    def test_disconnect_after_meta_releases_pending_and_is_retryable(self):
        session_id = UUID(self.session())
        request = CompanionMessage(turn_id=uuid4(), message="断线测试")
        endpoint = next(route.endpoint for route in self.app.routes
                        if getattr(route, "path", "").endswith("/turns/stream"))
        response = endpoint(http_request=None, session_id=session_id, request=request,
                            background_tasks=BackgroundTasks(), provided_token="test-companion")

        async def disconnect():
            self.assertIn("event: meta", await anext(response.body_iterator))
            await response.body_iterator.aclose()
            await response.background()

        asyncio.run(disconnect())
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM companion_turns").fetchone()[0], "failed")
        start_companion_turn(self.db, session_id, request, fingerprint_key="test-companion")

    def test_maximum_input_sheds_optional_memories_before_fallback(self):
        for index in range(5):
            local_memory.save_memory(self.db, f"合成兴趣{index}：" + "黄梅戏" * 120, pinned=True)
        session_id = UUID(self.session())
        question = "我想聊黄梅戏，也想了解睡眠、防诈骗和听力。"
        started = start_companion_turn(self.db, session_id,
            CompanionMessage(turn_id=uuid4(), message=(question * 60)[:1000]),
            fingerprint_key="test-companion")
        packed = prepare_companion_messages(started, Path("docs/companion_prompt.md").read_text(encoding="utf-8"))
        self.assertTrue(packed.fits)
        self.assertLessEqual(sum(len(message["content"]) for message in packed.messages), 6000)
        self.assertEqual(packed.messages[-1]["content"], started.message)


if __name__ == "__main__":
    unittest.main()
