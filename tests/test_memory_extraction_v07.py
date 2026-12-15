"""Offline organizer engineering checks; these do not establish Qwen semantic accuracy."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import local_memory
from app.companion import create_companion_session, initialize_companion_database
from app.memory_extraction import (
    OrganizerWorker, _claim, _request, create_memory_extractor, get_extraction_status, initialize_extraction,
    mark_turn_ready, recover_abandoned_turns, run_memory_extraction,
)


def empty_summary():
    return {key: [] for key in ("topic", "open_questions", "decisions", "facts")}


def response(request, *, remember=False):
    turns = []
    for turn in request["turns"]:
        text = turn["content"]
        facts = [{"category": "interest", "content": text, "evidence": text,
                  "start": 0, "end": len(text), "subject": "self", "subject_label": "",
                  "polarity": "positive", "condition": "", "temporal": "stable",
                  "event_at": None, "fact_key": "", "correction": False}] if remember else []
        turns.append({"turn_id": turn["turn_id"], "outcome": "extracted" if facts else "no_facts", "facts": facts})
    return {"payload": {"turns": turns, "summary": empty_summary()}, "finish_reason": "stop",
            "usage": {"prompt_tokens": 100, "completion_tokens": 100}}


class OrganizerTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / "organizer.sqlite"
        initialize_companion_database(self.db, Path(__file__).resolve().parents[1]/"data"/"companion_knowledge.json")
        with closing(sqlite3.connect(self.db)) as connection, connection:
            initialize_extraction(connection)
        self.session = str(create_companion_session(self.db).session_id)
        self.now = datetime(2026, 9, 7, 8, tzinfo=timezone.utc)

    def add(self, text="我喜欢养花。", *, session=None, status="completed", ready=True):
        turn_id = str(uuid4())
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("""INSERT INTO companion_turns(turn_id,session_id,message_fingerprint,user_text,
                route,reply,generation_mode,status,created_at,generation_started_at,organize_ready_at)
                VALUES (?,?,?,?,'chat','好的。','model',?,?,?,?)""",
                (turn_id, session or self.session, turn_id, text, status, self.now.isoformat(), self.now.isoformat(), self.now.isoformat() if ready else None))
        return turn_id

    def job(self, turn_id):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            return dict(connection.execute("SELECT * FROM companion_organization_jobs WHERE turn_id=?", (turn_id,)).fetchone())

    def checked(self, turn_id):
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute("SELECT local_extract_at FROM companion_turns WHERE turn_id=?", (turn_id,)).fetchone()[0]

    def test_four_turn_trigger_single_session_and_failed_input(self):
        first = self.add(status="failed")
        observed = []
        def fake(request):
            observed.append(request)
            return response(request, remember=True)
        run_memory_extraction(self.db, fake, now=self.now)
        self.assertEqual([], observed)
        other = str(create_companion_session(self.db).session_id)
        self.add("我喜欢下棋。", session=other)
        for _ in range(3):
            self.add()
        events = run_memory_extraction(self.db, fake, now=self.now)
        self.assertEqual(4, len(observed[0]["turns"]))
        self.assertEqual(4, len(events))
        self.assertEqual("completed", self.job(first)["state"])
        self.assertEqual(1, len(local_memory.list_memories(self.db)))
        self.assertNotIn("我喜欢下棋。", str(observed))

    def test_idle_trigger_and_disabled_never_fake_processed(self):
        turn_id = self.add()
        with patch.dict(os.environ, {"HUNING_MEMORY_EXTRACTION_ENABLED": "false"}):
            run_memory_extraction(self.db, now=self.now+timedelta(minutes=5), force=True)
            self.assertIsNone(self.checked(turn_id))
            self.assertEqual("paused", self.job(turn_id)["state"])
        run_memory_extraction(self.db, response, now=self.now+timedelta(seconds=61))
        self.assertEqual("completed", self.job(turn_id)["state"])
        self.assertEqual("no_facts", self.job(turn_id)["outcome"])

    def test_missing_or_truncated_output_splits_without_false_completion(self):
        ids = [self.add() for _ in range(4)]
        def missing(request):
            item = response(request)
            item["payload"]["turns"].pop()
            return item
        run_memory_extraction(self.db, missing, now=self.now)
        self.assertTrue(all(self.job(turn_id)["state"] == "retry" and self.job(turn_id)["batch_limit"] == 1 for turn_id in ids))
        self.assertTrue(all(self.checked(turn_id) is None for turn_id in ids))
        observed = []
        def truncated(request):
            observed.append(len(request["turns"]))
            item = response(request)
            item["finish_reason"] = "length"
            return item
        run_memory_extraction(self.db, truncated, now=self.now+timedelta(seconds=61))
        self.assertEqual([1], observed)
        self.assertEqual(2, self.job(ids[0])["attempts"])
        self.assertIsNone(self.checked(ids[0]))

    def test_transaction_rejects_late_result_then_retries_without_skip(self):
        turn_id = self.add()
        def stale(request):
            local_memory.save_memory(self.db, "请叫我花友", category="address")
            return response(request, remember=True)
        run_memory_extraction(self.db, stale, now=self.now, force=True)
        self.assertIsNone(self.checked(turn_id))
        self.assertEqual("memory_changed", self.job(turn_id)["error_code"])
        run_memory_extraction(self.db, lambda request: response(request, remember=True), now=self.now+timedelta(seconds=61), force=True)
        self.assertEqual("completed", self.job(turn_id)["state"])
        self.assertEqual(2, len(local_memory.list_memories(self.db)))

    def test_daily_quota_reserved_failures_restart_and_next_day(self):
        for index in range(21):
            self.add(f"今天聊天第{index}次。")
            run_memory_extraction(self.db, response, now=self.now, force=True)
        status = get_extraction_status(self.db, now=self.now)
        self.assertEqual(20, status["quota"]["requests"])
        self.assertEqual(2000, status["quota"]["input_tokens"])
        self.assertTrue(status["quota"]["exhausted"])
        with closing(sqlite3.connect(self.db)) as connection, connection:
            initialize_extraction(connection)
        self.assertEqual(20, get_extraction_status(self.db, now=self.now)["quota"]["requests"])
        run_memory_extraction(self.db, response, now=self.now+timedelta(days=1), force=True)
        self.assertEqual(1, get_extraction_status(self.db, now=self.now+timedelta(days=1))["quota"]["requests"])

    def test_exception_counts_usage_conservatively_backoff_and_isolation(self):
        turn_id = self.add()
        def fail(request):
            raise TimeoutError("secret must not appear")
        run_memory_extraction(self.db, fail, now=self.now, force=True)
        status = get_extraction_status(self.db, now=self.now)
        self.assertEqual(1, status["quota"]["requests"])
        self.assertGreater(status["quota"]["input_tokens"], 0)
        self.assertNotIn("secret", str(status))
        run_memory_extraction(self.db, fail, now=self.now+timedelta(seconds=30), force=True)
        self.assertEqual(1, self.job(turn_id)["attempts"])
        for seconds in (61, 362, 2163):
            run_memory_extraction(self.db, fail, now=self.now+timedelta(seconds=seconds), force=True)
        self.assertEqual("quarantined", self.job(turn_id)["state"])
        good = self.add("我喜欢散步。")
        run_memory_extraction(self.db, response, now=self.now+timedelta(seconds=2164), force=True)
        self.assertEqual("completed", self.job(good)["state"])
        self.assertIsNone(self.checked(turn_id))

    def test_startup_recovers_lease_and_old_forget_boundary_stays_closed(self):
        old = self.add()
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_sessions SET context_floor=(SELECT turn_seq FROM companion_turns WHERE turn_id=?) WHERE session_id=?", (old, self.session))
        fresh = self.add("我喜欢围棋。")
        batch, lease, _ = _claim(self.db, True, self.now, True)
        self.assertEqual([fresh], [row["turn_id"] for row in batch])
        self.assertEqual("running", self.job(fresh)["state"])
        with closing(sqlite3.connect(self.db)) as connection, connection:
            initialize_extraction(connection)
        self.assertEqual("retry", self.job(fresh)["state"])
        run_memory_extraction(self.db, response, now=self.now, force=True)
        self.assertEqual("completed", self.job(fresh)["state"])
        self.assertIsNone(self.checked(old))

    def test_not_before_done_and_abandoned_pending_recovery(self):
        turn_id = self.add(ready=False)
        observed = []
        def fake(request):
            observed.append(request)
            return response(request)
        run_memory_extraction(self.db, fake, now=self.now, force=True)
        self.assertEqual([], observed)
        mark_turn_ready(self.db, turn_id)
        pending = self.add("我喜欢唱歌。", status="pending", ready=False)
        run_memory_extraction(self.db, fake, now=self.now, force=True)
        self.assertEqual([], observed)
        recover_abandoned_turns(self.db, now=self.now+timedelta(seconds=61))
        run_memory_extraction(self.db, fake, now=self.now+timedelta(seconds=61), force=True)
        self.assertEqual(1, len(observed))
        self.assertEqual("completed", self.job(pending)["state"])

    def test_forged_evidence_rolls_back_all_facts_and_summary(self):
        turn_id = self.add()
        def forged(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0]["evidence"] = "我喜欢打乒乓球。"
            return result
        run_memory_extraction(self.db, forged, now=self.now, force=True)
        self.assertEqual([], local_memory.list_memories(self.db))
        self.assertIsNone(self.checked(turn_id))
        self.assertIsNone(local_memory.get_summary(self.db, self.session))

    def test_unicode_quote_span_is_locally_calculated_but_repeats_need_disambiguation(self):
        unique = self.add("我喜欢看星星🌟。")
        def miscounted(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0].update(start=0, end=999)
            return result
        events = run_memory_extraction(self.db, miscounted, now=self.now, force=True)
        self.assertEqual(1, len(events))
        self.assertEqual("completed", self.job(unique)["state"])
        repeated = self.add("我喜欢养花。我喜欢养花。")
        def ambiguous(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0].update(evidence="我喜欢养花。", start=1, end=7)
            return result
        self.assertEqual([], run_memory_extraction(self.db, ambiguous, now=self.now, force=True))
        self.assertIsNone(self.checked(repeated))

    def test_explicit_local_command_does_not_use_model_or_quota(self):
        turn_id = self.add("请记住：我喜欢下棋。")
        events = run_memory_extraction(self.db, False, now=self.now)
        self.assertEqual(1, len(events))
        self.assertEqual("completed", self.job(turn_id)["state"])
        self.assertEqual(0, get_extraction_status(self.db, now=self.now)["quota"]["requests"])
        summary = local_memory.get_summary(self.db, self.session)
        self.assertIn(events[0]["memory_id"], summary["facts"][0]["memory_ids"])

    def test_factory_disabled_does_not_construct_cloud_client(self):
        with patch.dict(os.environ, {"HUNING_MEMORY_EXTRACTION_ENABLED": "false"}), patch("app.memory_extraction.OpenAI") as client:
            self.assertIsNone(create_memory_extractor())
            client.assert_not_called()

    def test_clarification_preserves_negation_and_records_actual_outcome(self):
        turn_id = self.add("我不喜欢下棋。")
        def clarify(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["outcome"] = "needs_clarification"
            result["payload"]["turns"][0]["facts"][0]["polarity"] = "negative"
            return result
        events = run_memory_extraction(self.db, clarify, now=self.now, force=True)
        self.assertEqual("pending", events[0]["status"])
        self.assertEqual("negative", events[0]["polarity"])
        self.assertEqual("needs_clarification", self.job(turn_id)["outcome"])
        uncertain = self.add("他不喜欢下棋。")
        def model_calls_extracted(request):
            result = response(request, remember=True)
            result["payload"]["turns"][0]["facts"][0].update(subject="unknown", polarity="negative")
            return result
        events = run_memory_extraction(self.db, model_calls_extracted, now=self.now, force=True)
        self.assertEqual("negative", events[0]["polarity"])
        self.assertEqual("needs_clarification", self.job(uncertain)["outcome"])
        blocked = local_memory.save_memory(self.db, "我喜欢听戏。", category="interest")
        local_memory.delete_memory(self.db, blocked["memory_id"])
        forgotten = self.add("我喜欢听戏。")
        self.assertEqual([], run_memory_extraction(self.db, lambda request: response(request, remember=True), now=self.now, force=True))
        self.assertEqual("no_facts", self.job(forgotten)["outcome"])

    def test_periodic_rebuild_reads_original_unfinished_question(self):
        old = self.add("明天的兴趣活动我选哪一个？")
        payload = empty_summary()
        payload["open_questions"] = [{"text": "明天的兴趣活动我选哪一个？", "turn_ids": [old], "memory_ids": []}]
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.row_factory = sqlite3.Row
            sequence = connection.execute("SELECT turn_seq FROM companion_turns WHERE turn_id=?", (old,)).fetchone()[0]
            for _ in range(10):
                local_memory.commit_summary(connection, self.session, payload, sequence)
        for _ in range(8):
            self.add("今天阳光不错。")
        newest = self.add("我喜欢听戏。")
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            row = dict(connection.execute("SELECT * FROM companion_turns WHERE turn_id=?", (newest,)).fetchone())
        request = _request(self.db, [row])
        self.assertTrue(request["rebuild"])
        self.assertEqual({}, request["summary"])
        self.assertIn(old, request["unresolved_turn_ids"])
        self.assertIn("明天的兴趣活动我选哪一个？", [item["content"] for item in request["context"]])

    def test_request_never_injects_disputed_expired_or_revoked_facts(self):
        disputed = local_memory.save_memory(self.db, "我喜欢下棋。", category="interest")
        local_memory.save_memory(self.db, "我今天想散步。", expires_at="2020-01-01T00:00:00+00:00")
        forgotten = local_memory.save_memory(self.db, "我喜欢听戏。", category="interest")
        local_memory.delete_memory(self.db, forgotten["memory_id"])
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_memories SET validity='disputed' WHERE memory_id=?", (disputed["memory_id"],))
        turn_id = self.add("今天聊什么？")
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            row = dict(connection.execute("SELECT * FROM companion_turns WHERE turn_id=?", (turn_id,)).fetchone())
        self.assertEqual([], _request(self.db, [row])["memories"])

    def test_worker_can_restart_same_application_lifespan(self):
        with patch("app.memory_extraction.run_memory_extraction", return_value=[]), patch("app.memory_extraction.recover_abandoned_turns"):
            worker = OrganizerWorker(self.db, False)
            worker.start()
            worker.stop()
            worker.start()
            worker.stop()
            self.assertFalse(worker._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
