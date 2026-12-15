"""V0.10 checks use synthetic conversations and temporary local storage only."""
import tempfile
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from app import local_memory as memory
from app.companion import (CompanionMessage, complete_companion_turn, create_companion_session,
                           initialize_companion_database, search_companion_memories, start_companion_turn)
from app.memory_extraction import PROCESSOR_VERSION, _explicit, _request, initialize_extraction


class MemoryV010Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "synthetic.db"
        initialize_companion_database(self.db, Path(__file__).resolve().parents[1] / "data/companion_knowledge.json")
        with closing(memory._connect(self.db)) as connection, connection:
            initialize_extraction(connection)
        self.session = create_companion_session(self.db).session_id

    def turn(self, text):
        started = start_companion_turn(self.db, self.session,
            CompanionMessage(turn_id=uuid4(), message=text), fingerprint_key="synthetic")
        complete_companion_turn(self.db, started, "我在听。")
        with closing(memory._connect(self.db)) as connection:
            return dict(connection.execute("SELECT * FROM companion_turns WHERE turn_id=?", (str(started.turn_id),)).fetchone())

    def fact(self, text, **changes):
        turn = self.turn(text)
        fact = dict(content=text, evidence=text, start=0, end=len(text), category="interest",
                    fact_key="", subject="self", subject_label="", polarity="positive", condition="",
                    temporal="stable", event_at=None, correction=False)
        fact.update(changes)
        with closing(memory._connect(self.db)) as connection, connection:
            result = memory.ingest_fact(connection, fact, turn)
        return turn, fact, result

    def test_core_does_not_consume_related_slots_and_labels_and_tail_are_searchable(self):
        memory.save_memory(self.db, "请叫我花友", category="address")
        for index in range(4):
            memory.save_memory(self.db, f"我希望采用合成沟通方式{index}", category="preference")
        for activity in ("唱歌", "跳舞", "下棋", "听戏", "养花"):
            memory.save_memory(self.db, f"我喜欢{activity}", category="interest")
        found = search_companion_memories(self.db, "唱歌跳舞下棋听戏养花")
        self.assertEqual(5, sum(item.category == "interest" for item in found))
        _, _, labelled = self.fact("我一直喜欢打太极拳。", content="喜欢舒缓运动")
        self.assertIn(labelled["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, "舒缓运动")])
        _, _, opera = self.fact("我喜欢听黄梅戏。")
        long_message = "".join(chr(0x4E00 + index) for index in range(250)) + "我最想聊黄梅戏"
        self.assertIn(opera["memory_id"], [row["memory_id"] for row in memory.select_memories(self.db, long_message)])

    def test_explicit_address_and_address_after_a_conversation_prefix(self):
        turn = self.turn("请记住：我希望你叫我秋实。")
        fact = _explicit(turn)
        self.assertEqual("address", fact["category"])
        with closing(memory._connect(self.db)) as connection, connection:
            saved = memory.ingest_fact(connection, fact, turn)
        self.assertEqual("active", saved["status"])
        memory.save_memory(self.db, saved["content"], memory_id=saved["memory_id"], category="address", status="archived", expected_version=saved["version"])
        _, _, future = self.fact("以后和我说话，叫我老周即可。", category="address")
        self.assertEqual("active", future["status"])

    def test_profile_and_epoch_share_one_read_snapshot_during_a_write(self):
        fact = memory.save_memory(self.db, "旧合成资料")
        before = memory.get_epoch(self.db)
        writer_ready = Event()
        read_epoch = memory._epoch

        def write():
            with closing(memory._connect(self.db)) as connection, connection:
                connection.execute("UPDATE companion_memories SET content='新合成资料',version=version+1 WHERE memory_id=?", (fact["memory_id"],))
                connection.execute("UPDATE companion_memory_state SET epoch=epoch+1 WHERE singleton=1")
                writer_ready.set()

        with ThreadPoolExecutor(max_workers=1) as executor:
            futures = []
            def interleave(connection):
                futures.append(executor.submit(write))
                self.assertTrue(writer_ready.wait(timeout=2))
                return read_epoch(connection)
            with patch.object(memory, "_epoch", side_effect=interleave):
                profile = memory.get_profile(self.db)
            futures[0].result(timeout=2)
        self.assertEqual(before, profile["epoch"])
        self.assertEqual("旧合成资料", profile["groups"]["note"][0]["content"])
        refreshed = memory.get_profile(self.db)
        self.assertEqual(before + 1, refreshed["epoch"])
        self.assertEqual("新合成资料", refreshed["groups"]["note"][0]["content"])

    def test_implicit_activity_recalls_constraints_without_polluting_unrelated_questions(self):
        _, _, walking = self.fact("我走路不能太久。", category="physical", polarity="negative")
        _, _, hobby = self.fact("我喜欢听黄梅戏。")
        _, _, other = self.fact("女儿走路不能太久。", category="physical", subject="other", subject_label="女儿", polarity="negative")
        _, _, expired = self.fact("我今天头晕。", category="physical", temporal="today")
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_memories SET expires_at='2020-01-01T00:00:00+00:00' WHERE memory_id=?", (expired["memory_id"],))
        selected = search_companion_memories(self.db, "下午做点什么好呢？")
        ids = {row.memory_id for row in selected}
        self.assertTrue({walking["memory_id"], hobby["memory_id"]} <= ids)
        self.assertFalse({other["memory_id"], expired["memory_id"]} & ids)
        self.assertLessEqual(len(selected), 5)
        for query in ("现在几点？", "给我讲个故事", "女儿下午做点什么？", "我们不安排活动了"):
            self.assertNotIn(walking["memory_id"], {m.memory_id for m in search_companion_memories(self.db, query)})
        changed = memory.save_memory(self.db, "我现在走路已经没有限制。", memory_id=walking["memory_id"],
                                     category="physical", expected_version=walking["version"])
        self.assertIn(changed["content"], [m.content for m in search_companion_memories(self.db, "安排什么活动？")])

    def test_comfort_scene_keeps_conditions_and_does_not_invent_efficacy(self):
        quiet = memory.save_memory(self.db, "我心烦时喜欢有人安静陪着我。", category="preference")
        _, _, lonely = self.fact("我今天感到孤单。", category="emotion", temporal="today")
        found = search_companion_memories(self.db, "陪我待一会儿。")
        self.assertIn(lonely["memory_id"], {m.memory_id for m in found})
        self.assertIn(quiet["content"], [m.content for m in found])
        self.assertFalse(any("有效" in m.content or "抑郁" in m.content for m in found))

    def test_conditions_and_multiple_positive_preferences_can_coexist(self):
        _, _, evening = self.fact("我晚上喜欢听黄梅戏。", category="preference", fact_key="preference.music", condition="晚上")
        _, _, morning = self.fact("我早上喜欢听京剧。", category="preference", fact_key="preference.music", condition="早上")
        _, _, second = self.fact("我晚上喜欢听民歌。", category="preference", fact_key="preference.music", condition="晚上")
        for row in (evening, morning, second):
            self.assertEqual("current", memory.get_memory(self.db, row["memory_id"])["validity"])

    def test_comfort_feedback_requires_the_original_condition_and_reported_effect(self):
        _, _, missing = self.fact("我心烦时喜欢听黄梅戏。", category="preference")
        self.assertEqual("pending", missing["status"])
        _, _, inferred = self.fact("我难过时喜欢听京剧。", category="preference", condition="难过时", content="听京剧能缓解悲伤")
        self.assertEqual("pending", inferred["status"])
        _, _, explicit = self.fact("我心烦时听听民歌，心里会平静一些。", category="preference", condition="心烦时")
        self.assertEqual("active", explicit["status"])
        self.assertEqual("心烦时", explicit["condition"])
        _, _, dislike = self.fact("我心烦时不喜欢有人一直劝我。", category="preference", condition="心烦时", polarity="negative")
        self.assertEqual("active", dislike["status"])

    def test_explicit_emotion_lexical_negation_and_manual_care_fields(self):
        _, _, hobby = self.fact("我对园艺很有兴趣，特别喜欢月季。")
        self.assertEqual("active", hobby["status"])
        _, _, happy = self.fact("我很开心。", category="emotion", temporal="today")
        self.assertEqual("active", happy["status"])
        self.assertIsNotNone(happy["expires_at"])
        _, _, vague = self.fact("别再说那个了。", category="preference", polarity="negative")
        self.assertEqual("pending", vague["status"])
        care = memory.save_memory(self.db, "走路不能太久。", category="physical")
        self.assertEqual("self", care["subject"])
        self.assertIn(care["memory_id"], {m.memory_id for m in search_companion_memories(self.db, "下午做点什么？")})
        other = memory.save_memory(self.db, "她走路不能太久。", category="physical")
        self.assertEqual("unknown", other["subject"])

    def test_negation_scope_keeps_current_correction_and_background_originals(self):
        for text, category, temporal in (
            ("我今天找到了昨天没找到的照片。", "event", "today"),
            ("我今天听完了节目，故事还没讲完。", "event", "today"),
            ("我从来没有学过口琴，只是爱听口琴曲。", "interest", "stable"),
            ("我以前不喜欢民歌，现在更喜欢听民歌。", "interest", "stable"),
            ("我不介意回答短一些。", "preference", "stable"),
        ):
            _, _, fact = self.fact(text, category=category, temporal=temporal)
            self.assertEqual("active", fact["status"], text)
            self.assertEqual(text, fact["content"])
        _, _, negative = self.fact("我喜欢听歌，但不喜欢被催着唱。", category="preference", polarity="positive")
        self.assertEqual("pending", negative["status"])

    def test_manual_conflict_choice_archives_previous_value_and_category_change_retimes(self):
        _, _, old = self.fact("我喜欢象棋。", fact_key="interest.chess")
        _, _, pending = self.fact("我不喜欢象棋。", fact_key="interest.chess", polarity="negative")
        accepted = memory.save_memory(self.db, "我现在不喜欢象棋。", memory_id=pending["memory_id"],
            category=pending["category"], fact_key=pending["fact_key"], status="active", expected_version=pending["version"])
        self.assertEqual("active", accepted["status"])
        self.assertEqual(old["memory_id"], accepted["supersedes_id"])
        self.assertEqual("archived", memory.get_memory(self.db, old["memory_id"])["status"])
        note = memory.save_memory(self.db, "我今天很难过。", category="note")
        emotion = memory.save_memory(self.db, note["content"], memory_id=note["memory_id"],
            category="emotion", expected_version=note["version"])
        self.assertEqual("temporary", emotion["validity"])
        self.assertIsNotNone(emotion["expires_at"])
        _, _, previous = self.fact("我喜欢京剧。", fact_key="interest.opera")
        _, _, candidate = self.fact("我不喜欢京剧。", fact_key="interest.opera", polarity="negative")
        current = memory.get_memory(self.db, previous["memory_id"])
        changed = memory.save_memory(self.db, "我最近更喜欢听民歌。", memory_id=current["memory_id"],
            category="interest", expected_version=current["version"])
        with self.assertRaises(memory.MemoryConflict):
            memory.save_memory(self.db, candidate["content"], memory_id=candidate["memory_id"],
                category="interest", fact_key=candidate["fact_key"], status="active", expected_version=candidate["version"])
        self.assertEqual(changed["content"], memory.get_memory(self.db, current["memory_id"])["content"])
        retired = memory.get_memory(self.db, candidate["memory_id"])
        self.assertEqual(("archived", "historical", candidate["version"] + 1), (retired["status"], retired["validity"], retired["version"]))
        self.assertEqual(candidate["content"], retired["content"])
        self.assertEqual(candidate["evidence"], retired["evidence_records"][0]["quote"])
        self.assertNotIn(candidate["memory_id"], [row["memory_id"] for row in memory.list_memories(self.db, "pending")])
        self.assertEqual(["archived", "pending"], [row["status"] for row in memory.memory_history(self.db, candidate["memory_id"])])

    def test_recent_reconfirmation_renews_expiry_and_emotion_is_dated(self):
        _, fact, first = self.fact("我最近喜欢听黄梅戏。", temporal="recent")
        turn = self.turn(fact["evidence"])
        later = (datetime.fromisoformat(first["last_confirmed_at"]) + timedelta(days=3)).isoformat()
        turn["created_at"] = later
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_turns SET created_at=? WHERE turn_id=?", (later, turn["turn_id"]))
            repeated = memory.ingest_fact(connection, fact, turn)
        self.assertEqual(first["memory_id"], repeated["memory_id"])
        self.assertEqual(datetime.fromisoformat(first["expires_at"]) + timedelta(days=3), datetime.fromisoformat(repeated["expires_at"]))
        _, _, emotion = self.fact("今天心里有点堵。", category="emotion")
        self.assertEqual(("active", "today", "temporary"), (emotion["status"], emotion["temporal"], emotion["validity"]))
        self.assertIsNotNone(emotion["expires_at"])

    def test_physical_self_report_is_preserved_without_inferred_diagnosis(self):
        _, _, physical = self.fact("我有高血压。", category="physical")
        self.assertEqual(("active", "self", "我有高血压。"), (physical["status"], physical["subject"], physical["content"]))
        with self.assertRaises(ValueError):
            self.fact("我心里难受。", category="emotion", content="推断老人有抑郁症")
        date = "2026-09-01T09:30:00+08:00"
        manual = memory.save_memory(self.db, "合成身体观察", category="physical", event_at=date)
        edited = memory.save_memory(self.db, "合成身体观察已修订", memory_id=manual["memory_id"], category="physical", expected_version=manual["version"])
        self.assertEqual(manual["event_at"], edited["event_at"])
        with self.assertRaises(ValueError):
            memory.save_memory(self.db, "合成观察", event_at="2026-09-01")
        historical = memory.save_memory(self.db, "我很难过。", category="emotion", event_at="2026-01-01T00:00:00+00:00")
        self.assertTrue(historical["expired"])
        moved = memory.save_memory(self.db, historical["content"], memory_id=historical["memory_id"], category="emotion",
            event_at=datetime.now(timezone.utc).isoformat(), expected_version=historical["version"])
        self.assertFalse(moved["expired"])

    def test_summary_cannot_keep_an_expired_emotion(self):
        turn, _, fact = self.fact("我今天有点孤单。", category="emotion", temporal="today")
        payload = {key: [] for key in memory.SUMMARY_KEYS}
        payload["facts"] = [{"text": "今天有点孤单", "turn_ids": [turn["turn_id"]], "memory_ids": []}]
        payload["topic"] = [{"text": "情绪有些低落", "turn_ids": [turn["turn_id"]], "memory_ids": []}]
        with closing(memory._connect(self.db)) as connection, connection:
            memory.commit_summary(connection, str(self.session), payload, turn["turn_seq"])
        current = memory.get_summary(self.db, str(self.session))
        self.assertIn(fact["memory_id"], current["facts"][0]["memory_ids"])
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_memories SET expires_at=? WHERE memory_id=?", ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), fact["memory_id"]))
        self.assertEqual([], memory.get_summary(self.db, str(self.session))["facts"])
        self.assertEqual([], memory.get_summary(self.db, str(self.session))["topic"])
        with closing(memory._connect(self.db)) as connection, connection:
            memory.commit_summary(connection, str(self.session), payload, turn["turn_seq"])
        self.assertEqual([], memory.get_summary(self.db, str(self.session))["topic"])

    def test_document_feeling_does_not_use_import_date_as_event_date(self):
        text = "情绪记录：今天有些难过。"
        source = {"text": text, "created_at": datetime.now(timezone.utc).isoformat()}
        fact = dict(content=text, evidence=text, start=0, end=len(text), category="emotion",
                    fact_key="", subject="self", subject_label="", polarity="positive", condition="",
                    temporal="today", event_at=None, correction=False)
        data, automatic = memory._fact_metadata(fact, source, document=True)
        self.assertFalse(automatic)
        self.assertIsNone(data["spoken_at"])
        self.assertIsNone(data["event_at"])
        text = "沟通偏好：情绪低落时希望有人安静陪伴。"
        quote = text.split("：", 1)[1]
        source["text"] = text
        fact.update(category="preference", content=quote, evidence=quote, start=text.index(quote), end=len(text), temporal="stable", condition="情绪低落时")
        _, automatic = memory._fact_metadata(fact, source, document=True)
        self.assertTrue(automatic)
        source["text"] = "女儿说：" + quote
        fact.update(start=len("女儿说："), end=len(source["text"]))
        _, automatic = memory._fact_metadata(fact, source, document=True)
        self.assertFalse(automatic)

    def test_only_manual_changes_and_forget_advance_document_guard(self):
        before = memory.get_manual_revision(self.db)
        self.fact("我喜欢合成花卉。")
        self.assertEqual(before, memory.get_manual_revision(self.db))
        manual = memory.save_memory(self.db, "合成手工资料")
        self.assertEqual(before + 1, memory.get_manual_revision(self.db))
        memory.delete_memory(self.db, manual["memory_id"], manual["version"])
        self.assertEqual(before + 2, memory.get_manual_revision(self.db))

    def test_revocation_replay_accepts_snapshot_before_document_schema(self):
        fact = memory.save_memory(self.db, "合成旧资料")
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("DROP TABLE companion_document_evidence")
            memory.apply_revocations(connection, [{"kind": "memory", "memory_id": fact["memory_id"]}])
            row = connection.execute("SELECT status,content FROM companion_memories WHERE memory_id=?", (fact["memory_id"],)).fetchone()
        self.assertEqual(("deleted", ""), tuple(row))

    def test_extraction_loads_related_old_fact_and_version_replay_keeps_forget_boundary(self):
        _, _, old = self.fact("我喜欢听黄梅戏。")
        for index in range(12):
            memory.save_memory(self.db, f"合成杂项记录{index}", category="note", pinned=True)
        turn = self.turn("我还想聊黄梅戏。")
        request = _request(self.db, [turn])
        self.assertIn(old["memory_id"], [item["memory_id"] for item in request["memories"]])
        excluded = self.turn("我喜欢合成花卉。")
        with closing(memory._connect(self.db)) as connection, connection:
            connection.execute("UPDATE companion_organization_jobs SET state='completed',processor_version='0.7.0'")
            connection.execute("INSERT INTO companion_excluded_turns VALUES (?,'forgotten',?)", (excluded["turn_id"], excluded["created_at"]))
            initialize_extraction(connection)
            allowed_job = connection.execute("SELECT state,processor_version FROM companion_organization_jobs WHERE turn_id=?", (turn["turn_id"],)).fetchone()
            blocked_job = connection.execute("SELECT state,processor_version FROM companion_organization_jobs WHERE turn_id=?", (excluded["turn_id"],)).fetchone()
        self.assertEqual(("pending", PROCESSOR_VERSION), tuple(allowed_job))
        self.assertEqual(("completed", "0.7.0"), tuple(blocked_job))


if __name__ == "__main__":
    unittest.main()
