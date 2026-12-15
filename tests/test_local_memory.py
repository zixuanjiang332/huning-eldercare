import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from app.local_memory import (
    MemoryBlocked, MemoryConflict, MemoryNotFound, clear_memories, delete_memory,
    get_epoch, get_memory, get_profile, get_status, initialize_local_memory, list_memories,
    memory_history, save_memory, select_memories,
)


class LocalMemoryTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "memory.sqlite"
        with closing(sqlite3.connect(self.db)) as connection:
            initialize_local_memory(connection)

    def test_dedup_revision_conflict_and_profile_are_one_truth(self):
        first = save_memory(self.db, "喜欢 象棋。", category="interest")
        duplicate = save_memory(self.db, "喜欢象棋", category="interest", source="extracted")
        self.assertEqual(first["memory_id"], duplicate["memory_id"])
        self.assertEqual(1, len(list_memories(self.db)))
        edited = save_memory(self.db, "喜欢围棋", memory_id=first["memory_id"], expected_version=1, category="interest")
        self.assertEqual(2, edited["version"])
        self.assertEqual("喜欢围棋", get_memory(self.db, first["memory_id"])["content"])
        self.assertEqual("喜欢围棋", get_profile(self.db)["groups"]["interest"][0]["content"])
        self.assertEqual([2, 1], [item["version"] for item in memory_history(self.db, first["memory_id"])])
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "喜欢唱歌", memory_id=first["memory_id"], expected_version=1)
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "喜欢唱歌", source="extracted", expected_epoch=first["epoch"])

    def test_single_value_conflict_requires_confirmation_and_manual_is_locked(self):
        initial = save_memory(self.db, "希望称呼我林老师", category="address", source="extracted", evidence="叫我林老师")
        pending = save_memory(self.db, "希望称呼我小林", category="address", source="extracted")
        self.assertEqual("pending", pending["status"])
        self.assertEqual(initial["memory_id"], get_profile(self.db)["groups"]["address"][0]["memory_id"])
        accepted = save_memory(self.db, pending["content"], memory_id=pending["memory_id"], category="address", expected_version=1)
        self.assertEqual("active", accepted["status"])
        self.assertEqual(1, len(list_memories(self.db, "archived")))
        self.assertTrue(accepted["locked"])
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "希望称呼我其他名字", memory_id=accepted["memory_id"], category="address", source="extracted")

    def test_forget_erases_revisions_blocks_reextraction_and_keeps_manual_choice(self):
        first = save_memory(self.db, "喜欢听黄梅戏", category="interest", evidence="我爱黄梅戏")
        save_memory(self.db, "喜欢听京剧", memory_id=first["memory_id"], category="interest", expected_version=1)
        delete_memory(self.db, first["memory_id"], expected_version=2)
        self.assertEqual([], list_memories(self.db))
        with self.assertRaises(MemoryNotFound):
            memory_history(self.db, first["memory_id"])
        with self.assertRaises(MemoryNotFound):
            get_memory(self.db, first["memory_id"])
        with closing(sqlite3.connect(self.db)) as connection:
            stored = connection.execute("SELECT content, evidence, fact_key FROM companion_memories").fetchone()
            self.assertEqual(("", "", ""), stored)
            revision = json.loads(connection.execute("SELECT snapshot_json FROM companion_memory_revisions").fetchone()[0])
            self.assertEqual("", revision["content"])
            self.assertEqual("", revision["evidence"])
        for text in ("喜欢听黄梅戏", "喜欢听京剧"):
            with self.assertRaises(MemoryBlocked):
                save_memory(self.db, text, source="extracted")
        self.assertEqual("active", save_memory(self.db, "喜欢听京剧")["status"])

    def test_retrieval_excludes_pending_archived_expired_and_reserves_relevance(self):
        for number in range(5):
            save_memory(self.db, f"常用称呼{number}", pinned=True)
        wanted = save_memory(self.db, "喜欢象棋", category="interest")
        save_memory(self.db, "喜欢象棋残局", status="pending")
        save_memory(self.db, "喜欢象棋比赛", status="archived")
        save_memory(self.db, "今天去象棋活动室", category="event", expires_at="2020-01-01T00:00:00+00:00")
        found = select_memories(self.db, '象棋 OR " --', limit=5)
        self.assertEqual(wanted["memory_id"], found[0]["memory_id"])
        self.assertLessEqual(len(found), 5)
        self.assertLessEqual(sum(len(item["content"]) for item in found), 1200)
        self.assertFalse(any(item["status"] != "active" or item["expired"] for item in found))
        self.assertEqual([], select_memories(self.db, "象棋", max_chars=1))
        self.assertEqual(1, get_status(self.db)["expired"])

    def test_migration_restart_clear_and_context_floor(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript("""
                CREATE TABLE companion_sessions (session_id TEXT PRIMARY KEY, summary TEXT, summary_cursor INTEGER);
                CREATE TABLE companion_turns (turn_id TEXT PRIMARY KEY, session_id TEXT, status TEXT);
                INSERT INTO companion_sessions VALUES ('s1', '旧摘要', 8);
                INSERT INTO companion_turns VALUES ('t1', 's1', 'completed');
                INSERT INTO companion_turns VALUES ('t2', 's1', 'pending');
                INSERT INTO companion_memories (memory_id, content, source, created_at, updated_at)
                VALUES ('old', '从旧版本保留的合成记忆', 'bailian', '2026-01-01', '2026-01-01');
            """)
            initialize_local_memory(connection)
        self.assertEqual("legacy", list_memories(self.db)[0]["source"])
        first = save_memory(self.db, "喜欢饭后散步", category="routine")
        with closing(sqlite3.connect(self.db)) as connection:
            initialize_local_memory(connection)
        self.assertEqual(2, len(list_memories(self.db)))
        self.assertEqual(first["epoch"], get_epoch(self.db))
        self.assertEqual(2, clear_memories(self.db))
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(("", 0, 0), connection.execute("SELECT summary, summary_cursor, context_floor FROM companion_sessions").fetchone())
            self.assertEqual(2, connection.execute("SELECT COUNT(*) FROM companion_turns").fetchone()[0])
        self.assertEqual([], get_profile(self.db)["groups"]["routine"])
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "旧任务想新增的记忆", source="extracted", expected_epoch=first["epoch"])

    def test_source_turn_guard_closes_deleted_session_and_forgotten_history_races(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript("""
                CREATE TABLE companion_sessions (session_id TEXT PRIMARY KEY, summary TEXT, summary_cursor INTEGER);
                CREATE TABLE companion_turns (turn_id TEXT PRIMARY KEY, session_id TEXT, status TEXT, route TEXT);
                INSERT INTO companion_sessions VALUES ('s1', '旧摘要', 2);
                INSERT INTO companion_turns VALUES ('t1', 's1', 'completed', 'chat');
            """)
            initialize_local_memory(connection)
        memory = save_memory(self.db, "喜欢象棋", source="local_explicit", source_turn_id="t1", evidence="请记住：喜欢象棋", category="interest")
        self.assertTrue(memory["locked"])
        self.assertEqual("s1", memory["session_id"])
        delete_memory(self.db, memory["memory_id"])
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "旧轮次里另一件事", source="extracted", source_turn_id="t1", expected_epoch=get_epoch(self.db))
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DELETE FROM companion_sessions WHERE session_id = 's1'")
        with self.assertRaises(MemoryConflict):
            save_memory(self.db, "后台晚到的新信息", source="extracted", source_turn_id="t1")

    def test_pending_confirmation_expiry_and_serial_epoch(self):
        candidate = save_memory(self.db, "习惯听广播", category="routine", source="extracted", status="pending", evidence="我习惯听广播")
        approved = save_memory(self.db, "习惯听广播", category="routine")
        self.assertEqual(candidate["memory_id"], approved["memory_id"])
        self.assertEqual("active", approved["status"])
        self.assertEqual("我习惯听广播", approved["evidence"])
        stale = save_memory(self.db, "周末参加合唱", category="event", expires_at="2020-01-01T00:00:00Z")
        renewed = save_memory(self.db, "周末参加合唱", category="event", expires_at="2099-01-01T00:00:00Z")
        self.assertNotEqual(stale["memory_id"], renewed["memory_id"])
        epoch = get_epoch(self.db)
        def write(number):
            try:
                return save_memory(self.db, f"合成新记忆{number}", source="extracted", expected_epoch=epoch)
            except MemoryConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(write, [1, 2]))
        self.assertEqual(1, sum(result is not None for result in results))
        self.assertEqual(epoch + 1, get_epoch(self.db))

    def test_fingerprint_blocks_old_key_and_validation_is_at_storage_boundary(self):
        memory = save_memory(self.db, "称呼我林老师", category="address")
        delete_memory(self.db, memory["memory_id"])
        with self.assertRaises(MemoryBlocked):
            save_memory(self.db, "称呼我小林", category="address", source="extracted", status="pending")
        for options in ({"category": "diagnosis"}, {"fact_key": "'; DROP TABLE"}, {"expires_at": "2026-10-01T12:00:00"}, {"status": "deleted"}):
            with self.assertRaises(ValueError):
                save_memory(self.db, "合成演示文字", **options)
        with self.assertRaises(ValueError):
            save_memory(self.db, "！  。")


if __name__ == "__main__":
    unittest.main()
