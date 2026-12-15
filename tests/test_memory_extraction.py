"""V0.6 regression intents, updated for V0.7 coverage and paused-work semantics."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from app import local_memory
from app.companion import create_companion_session, initialize_companion_database
from app.memory_extraction import (
    MAX_OUTPUT_TOKENS, create_memory_extractor, get_extraction_status,
    initialize_extraction, run_memory_extraction,
)
from tests.test_memory_extraction_v07 import response


class MemoryExtractionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name)/"test.db"
        initialize_companion_database(self.db, Path(__file__).resolve().parents[1]/"data"/"companion_knowledge.json")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            initialize_extraction(connection)
        self.session = str(create_companion_session(self.db).session_id)
        self.now = datetime.now(timezone.utc)

    def add_turn(self, text, *, route="chat", safety_code=None, reply="助手提议去学钢琴。"):
        turn_id = str(uuid4())
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("""INSERT INTO companion_turns(turn_id,session_id,message_fingerprint,user_text,
                route,safety_code,reply,generation_mode,status,created_at,organize_ready_at)
                VALUES (?,?,?,?,?,?,?,'model','completed',?,?)""",
                (turn_id, self.session, turn_id, text, route, safety_code, reply, self.now.isoformat(), self.now.isoformat()))
        return turn_id

    def checked(self, turn_id):
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute("SELECT local_extract_at FROM companion_turns WHERE turn_id=?", (turn_id,)).fetchone()[0]

    def test_offline_explicit_only_and_idempotence(self):
        normal = self.add_turn("我喜欢散步。")
        first = self.add_turn("请记住：我喜欢下象棋。")
        self.add_turn("记住：请叫我老陈。")
        self.add_turn("请记住：")
        self.add_turn("请记住："+"字"*513)
        safety = self.add_turn("请记住：我摔倒了起不来。", route="safety", safety_code="fall_emergency")
        self.add_turn("请记住：我的手机号是13812345678。")
        events = run_memory_extraction(self.db, False, now=self.now, force=True)
        self.assertEqual(2, len(events))
        self.assertTrue(all(item["status"] == "active" and item["source"] == "local_explicit" for item in events))
        interest = next(item for item in events if item["category"] == "interest")
        self.assertEqual(first, interest["source_turn_id"])
        self.assertEqual("我喜欢下象棋。", interest["evidence"])
        self.assertIsNone(self.checked(normal))  # Disabled is paused, never fictitiously done.
        self.assertIsNone(self.checked(safety))
        self.assertEqual([], run_memory_extraction(self.db, False, now=self.now, force=True))
        self.assertEqual(2, len(local_memory.list_memories(self.db)))

    def test_model_proposals_require_exact_user_evidence_and_confirmation(self):
        turn_id = self.add_turn("我可能喜欢听黄梅戏。")
        called = []
        def fake(request):
            called.append(request)
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0]["polarity"] = "uncertain"
            result["payload"]["turns"][0]["outcome"] = "needs_clarification"
            return result
        events = run_memory_extraction(self.db, fake, now=self.now, force=True)
        self.assertEqual(1, len(events))
        self.assertEqual("pending", events[0]["status"])
        self.assertEqual([], local_memory.list_memories(self.db))
        self.assertNotIn("助手提议去学钢琴", json.dumps(called, ensure_ascii=False))
        self.assertIsNotNone(self.checked(turn_id))
        forged = self.add_turn("我喜欢唱歌。")
        def invalid(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0]["evidence"] = "助手提议去学钢琴。"
            return result
        self.assertEqual([], run_memory_extraction(self.db, invalid, now=self.now, force=True))
        self.assertIsNone(self.checked(forged))

    def test_failed_extraction_retries_without_storing_error_text(self):
        turn_id = self.add_turn("我喜欢养花。")
        def fail(request):
            raise TimeoutError("secret-provider-response-do-not-log")
        self.assertEqual([], run_memory_extraction(self.db, fail, now=self.now, force=True))
        self.assertIsNone(self.checked(turn_id))
        status = get_extraction_status(self.db)
        self.assertEqual("extraction_failed", status["last_error"])
        self.assertNotIn("secret", json.dumps(status))
        events = run_memory_extraction(self.db, lambda request: response(request, remember=True), now=self.now+timedelta(seconds=61), force=True)
        self.assertEqual(1, len(events))
        self.assertIsNotNone(self.checked(turn_id))
        self.assertIsNone(get_extraction_status(self.db)["last_error"])

    def test_bounded_batch_and_nonblocking_worker(self):
        for _ in range(8):
            self.add_turn("字"*1000)
        observed = []
        def fake(request):
            self.assertEqual([], run_memory_extraction(self.db, False, force=True))
            observed.extend(request["turns"])
            return response(request)
        run_memory_extraction(self.db, fake, now=self.now, force=True)
        self.assertEqual(4, len(observed))
        self.assertEqual(4000, sum(len(item["content"]) for item in observed))
        self.assertEqual(4, get_extraction_status(self.db)["pending_turns"])
        run_memory_extraction(self.db, fake, now=self.now, force=True)
        self.assertEqual(0, get_extraction_status(self.db)["pending_turns"])

    def test_deleted_session_and_forgotten_memory_do_not_return(self):
        self.add_turn("我喜欢养兰花。")
        def delete_during_generation(request):
            with closing(sqlite3.connect(self.db)) as connection, connection:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("DELETE FROM companion_sessions WHERE session_id=?", (self.session,))
            return response(request, remember=True)
        self.assertEqual([], run_memory_extraction(self.db, delete_during_generation, now=self.now, force=True))
        self.assertEqual([], local_memory.list_memories(self.db, "all"))
        self.assertEqual("memory_changed", get_extraction_status(self.db)["last_error"])
        self.session = str(create_companion_session(self.db).session_id)
        remembered = local_memory.save_memory(self.db, "我喜欢养兰花。", category="interest")
        local_memory.delete_memory(self.db, remembered["memory_id"])
        turn_id = self.add_turn("我喜欢养兰花。")
        self.assertEqual([], run_memory_extraction(self.db, lambda request: response(request, remember=True), now=self.now, force=True))
        self.assertEqual([], local_memory.list_memories(self.db, "all"))
        self.assertIsNotNone(self.checked(turn_id))

    def test_qwen_client_requires_opt_in_and_uses_json_budget(self):
        with patch.dict(os.environ, {"HUNING_MEMORY_EXTRACTION_ENABLED": "false"}, clear=True), patch("app.memory_extraction.OpenAI") as client_class:
            self.assertIsNone(create_memory_extractor())
            client_class.assert_not_called()
            os.environ["HUNING_MEMORY_EXTRACTION_ENABLED"] = "true"
            self.assertIsNone(create_memory_extractor())
            self.assertEqual("not_configured", get_extraction_status(self.db)["mode"])
            os.environ.update({"HUNING_LLM_API_KEY": "synthetic-test-key", "HUNING_LLM_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1", "HUNING_LLM_MODEL": "qwen-synthetic-test"})
            api = client_class.return_value.chat.completions.create
            request = {"turns": [{"turn_id": "synthetic", "content": "我喜欢围棋。"}]}
            payload = response(request)
            api.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload["payload"])), finish_reason="stop")], usage=SimpleNamespace(prompt_tokens=100, completion_tokens=100))
            extractor = create_memory_extractor()
            api.assert_not_called()
            self.assertEqual(payload, extractor(request))
            self.assertEqual(15.0, client_class.call_args.kwargs["timeout"])
            self.assertEqual(0, client_class.call_args.kwargs["max_retries"])
            options = api.call_args.kwargs
            self.assertEqual(MAX_OUTPUT_TOKENS, options["max_tokens"])
            self.assertEqual({"type": "json_object"}, options["response_format"])
            self.assertFalse(options["extra_body"]["enable_thinking"])
            self.assertFalse(options["stream"])


if __name__ == "__main__":
    unittest.main()
