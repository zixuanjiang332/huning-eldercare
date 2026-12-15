"""V0.7 integration checks use only temporary SQLite and synthetic inputs."""
import json
import sqlite3
import statistics
import tempfile
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from app import local_memory
from app.companion import (
    CompanionMessage, CompanionTurnConflict, complete_companion_turn, fail_companion_turn,
    prepare_companion_messages, start_companion_turn,
)
from app.main import create_app


class CompanionV07Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "demo.db"
        self.headers = {"X-Companion-Token": "synthetic-companion"}
        self.api = create_app(self.db, "synthetic-sensor", "synthetic-operator",
                              "synthetic-companion", False, companion_memory_extractor=False)
        self.client = TestClient(self.api)
        self.client.__enter__()
        self.session = UUID(self.client.post("/api/v1/companion/sessions", headers=self.headers).json()["session_id"])

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp.cleanup()

    def start(self, text):
        return start_companion_turn(self.db, self.session,
            CompanionMessage(turn_id=uuid4(), message=text), fingerprint_key="synthetic-companion")

    def test_failed_input_visible_and_retry_preserves_sequence_and_received_at(self):
        first = self.start("今天我想学画画。")
        fail_companion_turn(self.db, first)
        endpoint = f"/api/v1/companion/sessions/{self.session}/turns/page"
        row = self.client.get(endpoint, headers=self.headers).json()["turns"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["user_text"], "今天我想学画画。")
        retry = start_companion_turn(self.db, self.session,
            CompanionMessage(turn_id=first.turn_id, message=first.message), fingerprint_key="synthetic-companion")
        complete_companion_turn(self.db, retry, "好呀。想先画什么？")
        retried = self.client.get(endpoint, headers=self.headers).json()["turns"][0]
        self.assertEqual((row["turn_seq"], row["created_at"]), (retried["turn_seq"], retried["created_at"]))

    def test_keyset_pages_and_deleted_tail_never_reuses_sequence(self):
        for index in range(53):
            complete_companion_turn(self.db, self.start(f"第{index}次合成聊天"), "我在听。慢慢说。")
        endpoint = f"/api/v1/companion/sessions/{self.session}/turns/page"
        first = self.client.get(endpoint, headers=self.headers).json()
        self.assertEqual(len(first["turns"]), 50)
        second = self.client.get(endpoint + f"?before={first['next_cursor']}", headers=self.headers).json()
        self.assertEqual(len(second["turns"]), 3)
        self.assertIsNone(second["next_cursor"])
        ids = [row["turn_id"] for page in (first, second) for row in page["turns"]]
        self.assertEqual(len(set(ids)), 53)
        maximum = first["turns"][-1]["turn_seq"]
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DELETE FROM companion_turns WHERE turn_seq = ?", (maximum,))
        complete_companion_turn(self.db, self.start("新一轮"), "我在听。慢慢说。")
        newest = self.client.get(endpoint, headers=self.headers).json()["turns"][-1]
        self.assertGreater(newest["turn_seq"], maximum)
        self.assertEqual(self.client.get(endpoint, headers={"X-Companion-Token": "synthetic-operator"}).status_code, 401)

    def test_forgotten_failed_input_cannot_reopen_by_retry_id(self):
        started = self.start("我喜欢兰花。")
        fail_companion_turn(self.db, started)
        memory = local_memory.save_memory(self.db, "我喜欢兰花。", source_turn_id=str(started.turn_id),
                                          evidence="我喜欢兰花。", category="interest")
        local_memory.delete_memory(self.db, memory["memory_id"], memory["version"])
        with self.assertRaises(CompanionTurnConflict):
            start_companion_turn(self.db, self.session,
                CompanionMessage(turn_id=started.turn_id, message=started.message), fingerprint_key="synthetic-companion")

    def test_correction_does_not_skip_unrelated_raw_or_organizer_progress(self):
        memory = local_memory.save_memory(self.db, "请叫我棋友", category="address")
        for text in ("我喜欢养兰花。", "刚才还没说完花盆的颜色。"):
            complete_companion_turn(self.db, self.start(text), "我在听。请接着说。")
        local_memory.save_memory(self.db, "请叫我花友", memory_id=memory["memory_id"],
                                 expected_version=memory["version"], category="address")
        started = self.start("花盆的事继续聊。")
        self.assertIn("兰花", str(started.history_messages))
        self.assertIn("颜色", str(started.history_messages))
        self.assertEqual(started.context_floor, 0)
        self.assertIn("花友", str(prepare_companion_messages(started, "合成提示").messages))

    def test_structured_summary_not_overwritten_by_foreground_and_no_mid_sentence_cut(self):
        started = self.start("今晚别主动说下棋，但明天可以。"); complete_companion_turn(self.db, started, "好的。我们聊别的。")
        payload = {key: [] for key in local_memory.SUMMARY_KEYS}
        payload["open_questions"] = [{"text": "今晚别主动说下棋，但明天可以。", "turn_ids": [str(started.turn_id)], "memory_ids": []}]
        with closing(local_memory._connect(self.db)) as connection, connection:
            seq = connection.execute("SELECT turn_seq FROM companion_turns WHERE turn_id = ?", (str(started.turn_id),)).fetchone()[0]
            local_memory.commit_summary(connection, str(self.session), payload, seq)
        new = self.start("继续聊。"); complete_companion_turn(self.db, new, "好呀。您说。", summary="错误的旧摘要", summary_cursor=999)
        self.assertEqual(local_memory.get_summary(self.db, str(self.session)), payload)
        huge = {key: [] for key in local_memory.SUMMARY_KEYS}
        huge["topic"] = [{"text": "字" * 598 + "不可以", "turn_ids": [], "memory_ids": []}]
        self.assertEqual(local_memory.render_summary(huge), "")

    def test_10000_turns_keep_fact_evidence_and_context_preparation_bounded(self):
        original = self.start("我喜欢听黄梅戏。"); complete_companion_turn(self.db, original, "听戏很有趣。您喜欢哪一段？")
        with closing(local_memory._connect(self.db)) as connection, connection:
            turn = dict(connection.execute("SELECT * FROM companion_turns WHERE turn_id = ?", (str(original.turn_id),)).fetchone())
            fact = local_memory.ingest_fact(connection, {
                "content": "喜欢黄梅戏", "category": "interest", "fact_key": "interest.huangmei",
                "subject": "self", "subject_label": "", "polarity": "positive", "condition": "",
                "temporal": "stable", "event_at": None, "evidence": turn["user_text"],
                "start": 0, "end": len(turn["user_text"]), "correction": False,
            }, turn)
            connection.executemany("""INSERT INTO companion_turns
                (turn_id, session_id, message_fingerprint, user_text, route, reply, generation_mode, status, created_at)
                VALUES (?, ?, ?, ?, 'chat', '我在听。慢慢说。', 'model', 'completed', ?)""",
                [(str(uuid4()), str(self.session), f"noise-{i}", f"第{i}次说窗外的云。", turn["created_at"]) for i in range(10000)])
        latencies = []
        for index in range(30):
            began = time.perf_counter()
            started = self.start("我以前喜欢什么戏？黄梅戏还记得吗？")
            packed = prepare_companion_messages(started, "合成陪伴提示")
            latencies.append((time.perf_counter() - began) * 1000)
            self.assertTrue(packed.fits)
            self.assertLessEqual(sum(len(item["content"]) for item in packed.messages), 6000)
            self.assertLessEqual(len(started.history_messages), 9)
            self.assertIn(fact["memory_id"], str(packed.messages))
            complete_companion_turn(self.db, started, "您提到过黄梅戏。想聊哪一段呢？")
            # Replace the summary repeatedly without carrying the key fact in it:
            # factual evidence must survive independently of this disposable cache.
            with closing(local_memory._connect(self.db)) as connection, connection:
                seq = connection.execute("SELECT turn_seq FROM companion_turns WHERE turn_id=?", (str(started.turn_id),)).fetchone()[0]
                summary = {key: [] for key in local_memory.SUMMARY_KEYS}
                summary["topic"] = [{"text": f"第{index}次继续聊天。", "turn_ids": [str(started.turn_id)], "memory_ids": []}]
                local_memory.commit_summary(connection, str(self.session), summary, seq)
        p95 = statistics.quantiles(latencies, n=100)[94]
        print(f"V0.7 10000-turn prepare P95={p95:.2f}ms (30 samples, synthetic)")
        self.assertLess(p95, 100)
        preserved = local_memory.get_memory(self.db, fact["memory_id"])
        self.assertEqual(preserved["evidence"], turn["user_text"])
        self.assertEqual(preserved["evidence_records"][0]["quote"], turn["user_text"])

    def test_corrupt_database_is_visible_maintenance_not_empty_replacement(self):
        bad = Path(self.temp.name) / "bad.db"
        # Test fixture bytes simulate disk corruption, not user data.
        bad.write_bytes(b"synthetic not-a-sqlite-database")
        app = create_app(bad, "s", "o", "c", False, companion_memory_extractor=False)
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").json()["status"], "maintenance_required")
            self.assertEqual(client.post("/api/v1/companion/sessions", headers={"X-Companion-Token": "c"}).status_code, 503)
        self.assertEqual(bad.read_bytes(), b"synthetic not-a-sqlite-database")

    def test_inflight_forget_blocks_temporarily_without_latching_maintenance(self):
        from app import storage
        memory = local_memory.save_memory(self.db, "喜欢读散文", category="interest")
        appended, release = Event(), Event()
        original = storage.append_revocations

        def pause_after_durable_ledger(db_path, entries):
            seq = original(db_path, entries)
            appended.set()
            if not release.wait(timeout=5):
                raise AssertionError("Test did not release the deletion transaction")
            return seq

        with patch("app.storage.append_revocations", side_effect=pause_after_durable_ledger):
            with ThreadPoolExecutor(max_workers=1) as executor:
                deletion = executor.submit(self.client.delete,
                    f"/api/v1/companion/memories/{memory['memory_id']}?expected_version={memory['version']}", headers=self.headers)
                try:
                    self.assertTrue(appended.wait(timeout=5))
                    response = self.client.get("/api/v1/companion/sessions", headers=self.headers)
                    self.assertEqual(503, response.status_code)
                finally:
                    release.set()
                self.assertEqual(204, deletion.result(timeout=5).status_code)
        self.assertEqual(200, self.client.get("/api/v1/companion/sessions", headers=self.headers).status_code)
        self.assertEqual("ok", self.client.get("/health").json()["status"])


if __name__ == "__main__":
    unittest.main()
