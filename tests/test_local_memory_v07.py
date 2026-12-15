import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app import local_memory as memory


class LocalMemoryV07Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "facts.db"
        with closing(memory._connect(self.db)) as connection:
            connection.executescript("""
                CREATE TABLE companion_sessions(session_id TEXT PRIMARY KEY, summary TEXT DEFAULT '', summary_cursor INTEGER DEFAULT 0, context_floor INTEGER DEFAULT 0);
                CREATE TABLE companion_turns(turn_id TEXT PRIMARY KEY, session_id TEXT, user_text TEXT, created_at TEXT, status TEXT, route TEXT, turn_seq INTEGER);
                CREATE TABLE companion_turn_context_refs(turn_id TEXT, memory_id TEXT DEFAULT '', source_turn_id TEXT DEFAULT '', PRIMARY KEY(turn_id,memory_id,source_turn_id));
                INSERT INTO companion_sessions(session_id) VALUES ('s1'), ('s2');
            """)
            memory.initialize_local_memory(connection)
        self.seq = 0

    def turn(self, text, session="s1", status="completed"):
        self.seq += 1
        turn = dict(turn_id=f"turn-{self.seq}", session_id=session, user_text=text,
                    created_at=datetime.now(timezone.utc).isoformat(), status=status, route="chat", turn_seq=self.seq)
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO companion_turns VALUES (:turn_id,:session_id,:user_text,:created_at,:status,:route,:turn_seq)", turn)
        return turn

    def fact(self, turn, **changes):
        fact = dict(content=turn["user_text"], evidence=turn["user_text"], start=0, end=len(turn["user_text"]),
                    category="interest", fact_key="", subject="self", subject_label="", polarity="positive",
                    condition="", temporal="stable", event_at=None, correction=False)
        fact.update(changes)
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return memory.ingest_fact(connection, fact, turn)

    def summary(self, turn, fact=None):
        payload = {name: [] for name in memory.SUMMARY_KEYS}
        payload["topic"] = [dict(text=turn["user_text"], turn_ids=[turn["turn_id"]], memory_ids=[fact["memory_id"]] if fact else [])]
        with closing(memory._connect(self.db)) as connection, connection:
            return memory.commit_summary(connection, turn["session_id"], payload, turn["turn_seq"])

    def test_exact_evidence_corroboration_and_atomic_rollback(self):
        first_turn = self.turn("我喜欢下象棋。")
        first = self.fact(first_turn, content="喜欢象棋")
        self.assertEqual("active", first["status"])
        self.assertEqual(first_turn["user_text"], first["content"])
        repeated = self.fact(self.turn("我一直喜欢下象棋。"), content="喜欢象棋")
        self.assertEqual("CORROBORATE", repeated["event"])
        self.assertEqual(first["memory_id"], repeated["memory_id"])
        self.assertEqual(2, len(memory.get_memory(self.db, first["memory_id"])["evidence_records"]))
        bad = self.turn("我喜欢黄梅戏。")
        with self.assertRaises(ValueError):
            self.fact(bad, evidence="喜欢京剧", start=1, end=5)
        self.assertEqual(1, len(memory.list_memories(self.db)))

    def test_subject_uncertainty_and_tail_negation_cannot_auto_activate(self):
        for text, changes in (
            ("女儿最近睡不好。", dict(subject="self")),
            ("我的女儿喜欢象棋。", {}),
            ("我可能记错了，我喜欢象棋。", {}),
            ("你刚才建议我去散步。", dict(category="routine")),
            ("如果明天晴天我就去散步。", dict(category="routine")),
            ("我以前喜欢下棋，这几天不想下。", {}),
            ("晚上别主动提这件事。", dict(category="preference", polarity="negative")),
            ("我喜欢唱歌。", dict(polarity="negative")),
            ("我喜欢唱歌。", dict(temporal="today")),
            ("我喜欢唱歌。", dict(temporal="recent")),
            ("我喜欢唱歌。", dict(temporal="historical")),
            ("我女儿喜欢唱歌。", dict(subject="self")),
            ("我有一位老朋友喜欢邮票。", dict(subject="self")),
            ("我下周参加画展。", dict(category="event")),
            ("我不是不喜欢象棋。", dict(polarity="negative")),
        ):
            with self.subTest(text=text):
                item = self.fact(self.turn(text), **changes)
                self.assertEqual("pending", item["status"])
        long_turn = self.turn("我以前喜欢下棋，" + "以前的事情" * 20 + "但现在不喜欢了。")
        partial = self.fact(long_turn, evidence="我以前喜欢下棋", start=0, end=7, content="喜欢象棋")
        self.assertEqual("pending", partial["status"])

    def test_other_subject_and_qualified_boundary_preserve_original(self):
        other = self.fact(self.turn("我的女儿喜欢象棋。"), subject="other", subject_label="女儿", category="relationship")
        self.assertEqual("active", other["status"])
        self.assertEqual("other", other["subject"])
        boundary = self.fact(self.turn("晚上别主动提这件事。"), category="preference", polarity="negative", condition="晚上")
        self.assertEqual("active", boundary["status"])
        self.assertEqual("晚上", boundary["condition"])
        self.assertIsNone(boundary["event_at"])
        unclear = self.fact(self.turn("他不喜欢下棋。"), subject="unknown", polarity="negative", force_pending=True)
        self.assertEqual("pending", unclear["status"])
        self.assertEqual("negative", unclear["polarity"])

    def test_temporary_state_keeps_stable_preference_and_history(self):
        stable = self.fact(self.turn("我喜欢下棋。"), fact_key="interest.chess")
        temporary = self.fact(self.turn("我今天不想下棋。"), fact_key="interest.chess", polarity="negative", temporal="today")
        self.assertEqual("temporary", temporary["validity"])
        self.assertIsNotNone(temporary["expires_at"])
        self.assertEqual("active", memory.get_memory(self.db, stable["memory_id"])["status"])
        self.assertEqual(2, len(memory.get_profile(self.db)["groups"]["interest"]))

    def test_historical_episode_is_recalled_without_reviving_old_preference(self):
        trip = self.fact(self.turn("我去年参观过黄山的茶园。"), category="event", temporal="historical")
        dated = self.fact(self.turn("我在2025-05-01参观过徽州茶园。"), category="event", temporal="historical", event_at="2025-05-01T00:00:00+08:00")
        former = self.fact(self.turn("我以前喜欢养兰花。"), category="interest", temporal="historical")
        old_address = self.fact(self.turn("请叫我棋友。"), category="address")
        new_address = self.fact(self.turn("以后叫我花友。"), category="address", correction=True)
        self.assertIsNone(trip["event_at"])
        self.assertEqual("2025-04-30T16:00:00+00:00", dated["event_at"])
        for restarted in (False, True):
            if restarted:
                with closing(memory._connect(self.db)) as connection:
                    memory.initialize_local_memory(connection)
            with self.subTest(restarted=restarted):
                self.assertIn(trip["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "黄山茶园")])
                self.assertIn(dated["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "徽州茶园")])
                self.assertNotIn(former["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "养兰花")])
                self.assertNotIn(old_address["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "棋友")])
                self.assertEqual([new_address["memory_id"]], [row["memory_id"] for row in memory.select_core_memories(self.db, "称呼")])
                with closing(memory._connect(self.db)) as connection:
                    indexed = {row[0] for row in connection.execute("SELECT memory_id FROM companion_memory_fts")}
                    self.assertTrue({trip["memory_id"], dated["memory_id"]} <= indexed)
                    self.assertFalse({former["memory_id"], old_address["memory_id"]} & indexed)

    def test_manual_text_revision_replaces_old_polarity_and_keeps_historical_evidence(self):
        original = self.fact(self.turn("我不喜欢象棋。"), polarity="negative", fact_key="interest.chess")
        revised = memory.save_memory(self.db, "我喜欢象棋。", memory_id=original["memory_id"],
                                     expected_version=1, category="interest", fact_key=original["fact_key"],
                                     evidence=original["evidence"], source_turn_id=original["source_turn_id"])
        self.assertEqual(("self", "positive", "我喜欢象棋。"), (revised["subject"], revised["polarity"], revised["retrieval_label"]))
        self.assertEqual(("", "", "", None), (revised["fact_key"], revised["fact_hash"], revised["evidence"], revised["source_turn_id"]))
        self.assertTrue(revised["locked"])
        evidence = memory.get_memory(self.db, revised["memory_id"])["evidence_records"]
        self.assertEqual("我不喜欢象棋。", evidence[0]["quote"])
        self.assertTrue(evidence[0]["historical"])
        self.assertEqual("negative", memory.memory_history(self.db, revised["memory_id"])[-1]["polarity"])

    def test_manual_creation_does_not_default_negative_or_other_subject_to_self_positive(self):
        for source in ("manual", "local_explicit"):
            with self.subTest(source=source):
                own = memory.save_memory(self.db, f"我不喜欢{source}象棋。", category="interest", source=source)
                self.assertEqual(("self", "negative"), (own["subject"], own["polarity"]))
                other = memory.save_memory(self.db, f"我的女儿喜欢{source}黄梅戏。", category="relationship", source=source)
                self.assertEqual(("unknown", "uncertain"), (other["subject"], other["polarity"]))
                for item in (own, other):
                    self.assertTrue(item["locked"])
                    self.assertEqual((None, None, ""), (item["source_turn_id"], item["spoken_at"], item["evidence"]))
                    self.assertEqual([], memory.get_memory(self.db, item["memory_id"])["evidence_records"])

    def test_manual_text_revision_does_not_reuse_old_subject_or_time(self):
        original = self.fact(self.turn("我的女儿喜欢象棋。"), subject="other", subject_label="女儿", category="relationship")
        own = memory.save_memory(self.db, "我喜欢象棋。", memory_id=original["memory_id"], expected_version=1, category="interest")
        self.assertEqual(("self", ""), (own["subject"], own["subject_label"]))
        other = memory.save_memory(self.db, "我的女儿喜欢黄梅戏。", memory_id=own["memory_id"], expected_version=2, category="relationship")
        self.assertEqual(("unknown", "", "uncertain"), (other["subject"], other["subject_label"], other["polarity"]))
        temporary = self.fact(self.turn("我今天不想下棋。"), polarity="negative", temporal="today")
        stable = memory.save_memory(self.db, "我喜欢唱歌。", memory_id=temporary["memory_id"], expected_version=1,
                                    category="interest", expires_at=temporary["expires_at"])
        self.assertEqual(("stable", "current", None, None, None),
                         (stable["temporal"], stable["validity"], stable["expires_at"], stable["event_at"], stable["spoken_at"]))

    def test_correction_only_invalidates_referenced_summary_not_progress(self):
        first_turn = self.turn("请叫我棋友。")
        first = self.fact(first_turn, category="address")
        self.summary(first_turn, first)
        unrelated_turn = self.turn("我想聊昨天的花展。", "s2")
        self.summary(unrelated_turn)
        correction = self.fact(self.turn("以后叫我花友。"), category="address", correction=True)
        self.assertEqual("CORRECT", correction["event"])
        self.assertEqual(first["memory_id"], correction["supersedes_id"])
        self.assertEqual("historical", memory.get_memory(self.db, first["memory_id"])["validity"])
        self.assertEqual("", memory.render_summary(memory.get_summary(self.db, "s1")))
        self.assertIsNotNone(memory.get_summary(self.db, "s2"))
        with closing(memory._connect(self.db)) as connection:
            self.assertEqual([0, 0], [row[0] for row in connection.execute("SELECT context_floor FROM companion_sessions")])
            self.assertEqual(3, connection.execute("SELECT COUNT(*) FROM companion_turns").fetchone()[0])

    def test_conflict_is_excluded_and_clarification_is_once_and_relevant(self):
        first = self.fact(self.turn("请叫我棋友。"), category="address")
        second = self.fact(self.turn("请叫我花友。"), category="address")
        self.assertEqual("CONFLICT", second["event"])
        self.assertEqual("disputed", memory.get_memory(self.db, first["memory_id"])["validity"])
        self.assertEqual([], memory.get_profile(self.db)["groups"]["address"])
        self.assertIsNone(memory.take_clarification(self.db, "聊聊黄梅戏"))
        self.assertIsNotNone(memory.take_clarification(self.db, "你怎么称呼我"))
        self.assertIsNone(memory.take_clarification(self.db, "你怎么称呼我"))

    def test_manual_lock_not_silently_overwritten(self):
        original = memory.save_memory(self.db, "请叫我棋友", category="address", pinned=True)
        revised = self.fact(self.turn("以后叫我花友。"), category="address", correction=True)
        self.assertEqual("CONFLICT", revised["event"])
        self.assertEqual(original["content"], memory.get_memory(self.db, original["memory_id"])["content"])

    def test_failed_input_is_extractable_but_excluded_and_stale_input_is_not(self):
        turn = self.turn("我喜欢听广播。", status="failed")
        self.assertEqual("active", self.fact(turn)["status"])
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO companion_excluded_turns VALUES (?, 'forgotten', ?)", (turn["turn_id"], turn["created_at"]))
        with self.assertRaises(memory.MemoryConflict):
            self.fact(turn)
        another = self.turn("我喜欢唱歌。")
        with self.assertRaises(memory.MemoryConflict):
            self.fact({**another, "user_text": "我不喜欢唱歌。"})

    def test_summary_whole_items_and_foreign_or_future_sources_rejected(self):
        turn = self.turn("我今天想聊象棋。")
        payload = {name: [] for name in memory.SUMMARY_KEYS}
        payload["topic"] = [dict(text="甲" * 350, turn_ids=[turn["turn_id"]], memory_ids=[]),
                            dict(text="乙" * 350 + "不喜欢。", turn_ids=[turn["turn_id"]], memory_ids=[])]
        with closing(memory._connect(self.db)) as connection, connection:
            memory.commit_summary(connection, "s1", payload, turn["turn_seq"])
        rendered = memory.render_summary(memory.get_summary(self.db, "s1"))
        self.assertEqual("甲" * 350, rendered)
        with closing(memory._connect(self.db)) as connection, connection:
            with self.assertRaises(memory.MemoryConflict):
                memory.commit_summary(connection, "s2", payload, turn["turn_seq"])

    def test_10k_unrelated_turns_do_not_delete_key_fact_or_evidence(self):
        turn = self.turn("请叫我花友。")
        important = self.fact(turn, category="address")
        with closing(memory._connect(self.db)) as connection, connection:
            connection.executemany("INSERT INTO companion_turns VALUES (?, 's1', '今天聊普通生活', ?, 'completed', 'chat', ?)",
                                   ((f"noise-{index}", turn["created_at"], index + 2) for index in range(10000)))
            for _ in range(30):
                memory.commit_summary(connection, "s1", {name: [] for name in memory.SUMMARY_KEYS}, 10001)
        self.assertEqual(turn["user_text"], memory.get_memory(self.db, important["memory_id"])["evidence_records"][0]["quote"])
        self.assertIn(important["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "您该怎么称呼我")])

    def test_forget_wipes_dependencies_but_keeps_unrelated_fact_and_floor(self):
        turn = self.turn("我喜欢象棋。我喜欢黄梅戏。")
        first = self.fact(turn, content="喜欢象棋", evidence="我喜欢象棋。", end=6)
        other = self.fact(turn, content="喜欢黄梅戏", evidence="我喜欢黄梅戏。", start=6, end=len(turn["user_text"]))
        self.summary(turn, first)
        downstream = self.turn("谢谢你记住。")
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("INSERT INTO companion_turn_context_refs VALUES (?, ?, '')", (downstream["turn_id"], first["memory_id"]))
        memory.delete_memory(self.db, first["memory_id"])
        self.assertEqual("active", memory.get_memory(self.db, other["memory_id"])["status"])
        self.assertEqual("", memory.render_summary(memory.get_summary(self.db, "s1")))
        with closing(memory._connect(self.db)) as connection:
            excluded = {row[0] for row in connection.execute("SELECT turn_id FROM companion_excluded_turns")}
            self.assertEqual({turn["turn_id"], downstream["turn_id"]}, excluded)
            self.assertEqual(0, connection.execute("SELECT context_floor FROM companion_sessions WHERE session_id='s1'").fetchone()[0])
            self.assertEqual("{}", connection.execute("SELECT payload_json FROM companion_summaries").fetchone()[0])
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM companion_memory_evidence WHERE memory_id=?", (first["memory_id"],)).fetchone()[0])

    def test_core_address_survives_preference_saturation(self):
        address = memory.save_memory(self.db, "请叫我花友", category="address")
        for index in range(50):
            memory.save_memory(self.db, f"我希望采用合成沟通方式{index}", category="preference")
        for index in range(10):
            memory.save_memory(self.db, f"合成兴趣{index}", category="interest", pinned=True)
        core = memory.select_core_memories(self.db, "合成兴趣9")
        self.assertEqual(address["memory_id"], core[0]["memory_id"])
        self.assertEqual(51, len(core))
        self.assertTrue(all(row["category"] in ("address", "preference") for row in core))

    def test_edit_rebuilds_unrelated_open_question_without_new_turn(self):
        source = self.turn("请叫我棋友。")
        fact = self.fact(source, category="address")
        question = self.turn("我该选哪一本故事书？")
        payload = {name: [] for name in memory.SUMMARY_KEYS}
        payload["facts"] = [dict(text=fact["content"], turn_ids=[source["turn_id"]], memory_ids=[fact["memory_id"]])]
        payload["open_questions"] = [dict(text=question["user_text"], turn_ids=[question["turn_id"]], memory_ids=[])]
        with closing(memory._connect(self.db)) as connection, connection:
            memory.commit_summary(connection, "s1", payload, question["turn_seq"])
        memory.save_memory(self.db, "请叫我花友", memory_id=fact["memory_id"], category="address", expected_version=1)
        rebuilt = memory.get_summary(self.db, "s1")
        self.assertEqual([], rebuilt["facts"])
        self.assertEqual(question["user_text"], rebuilt["open_questions"][0]["text"])
        with closing(memory._connect(self.db)) as connection:
            self.assertEqual(2, connection.execute("SELECT MAX(version) FROM companion_summaries").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
