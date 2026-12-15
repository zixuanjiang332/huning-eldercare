import hashlib
import hmac
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.companion import (
    FALLBACK_REPLY,
    CompanionMessage,
    CompanionSessionNotFound,
    KnowledgeCard,
    create_companion_session,
    delete_companion_session,
    process_companion_turn,
    search_knowledge,
    validate_model_reply,
)
from app.main import create_app


class CompanionApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "companion.db"
        self.sensor_token = "sensor-test-token"
        self.operator_token = "operator-test-token"
        self.companion_token = "companion-test-token"
        self.generator_calls: list[
            tuple[str, list[tuple[str, str]], list[KnowledgeCard]]
        ] = []

        def fake_generator(
            message: str,
            history: list[tuple[str, str]],
            cards: list[KnowledgeCard],
        ) -> str:
            self.generator_calls.append((message, list(history), list(cards)))
            return "我听见您的想法了。我们可以慢慢聊一聊。"

        self.client = TestClient(
            create_app(
                self.db_path,
                self.sensor_token,
                self.operator_token,
                self.companion_token,
                fake_generator,
            )
        )
        self.client.__enter__()
        self.headers = {"X-Companion-Token": self.companion_token}

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def create_session(self) -> str:
        response = self.client.post(
            "/api/v1/companion/sessions", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["session_id"]

    def send_turn(self, session_id: str, message: str, turn_id: str | None = None):
        return self.client.post(
            f"/api/v1/companion/sessions/{session_id}/turns",
            headers=self.headers,
            json={"turn_id": turn_id or str(uuid4()), "message": message},
        )

    def test_companion_page_is_minimal_safe_and_uses_robot_avatar(self) -> None:
        page = self.client.get("/companion")

        self.assertEqual(page.status_code, 200)
        self.assertIn('id="messages"', page.text)
        self.assertIn('id="messageInput"', page.text)
        self.assertIn('id="sendButton"', page.text)
        self.assertIn('id="tokenDialog"', page.text)
        self.assertIn(
            'src="/companion/assets/xiaoning-robot-avatar.png"', page.text
        )
        self.assertIn('type="module"', page.text)
        self.assertIn('/companion/static/app.js', page.text)
        self.assertIn('/companion/static/styles.css', page.text)
        self.assertNotIn('<style', page.text)
        self.assertNotIn("innerHTML", page.text)
        self.assertNotIn("请只输入合成演示内容", page.text)
        self.assertNotIn("可以试试这些合成问题", page.text)
        self.assertNotIn("TRACE_LABELS", page.text)
        self.assertNotIn('id="latestRoute"', page.text)

        avatar = self.client.get("/companion/assets/xiaoning-robot-avatar.png")
        self.assertEqual(avatar.status_code, 200)
        self.assertTrue(avatar.headers["content-type"].startswith("image/png"))
        self.assertTrue(avatar.content.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_session_is_recoverable_and_delete_cascades_turns(self) -> None:
        session_id = self.create_session()
        created = self.send_turn(session_id, "今天阳光很好，我想聊聊天。")
        self.assertEqual(created.status_code, 200)

        restored = self.client.get(
            f"/api/v1/companion/sessions/{session_id}/turns",
            headers=self.headers,
        )
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(len(restored.json()), 1)
        self.assertEqual(restored.json()[0]["turn_id"], created.json()["turn_id"])
        self.assertEqual(restored.json()[0]["user_text"], "今天阳光很好，我想聊聊天。")

        deleted = self.client.delete(
            f"/api/v1/companion/sessions/{session_id}", headers=self.headers
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(
            self.client.get(
                f"/api/v1/companion/sessions/{session_id}/turns",
                headers=self.headers,
            ).status_code,
            404,
        )
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM companion_sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM companion_turns WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0],
                0,
            )

    def test_turn_id_retry_conflict_and_pending(self) -> None:
        session_id = self.create_session()
        turn_id = str(uuid4())
        first = self.send_turn(session_id, "请陪我聊聊今天的花。", turn_id)
        retry = self.send_turn(session_id, "请陪我聊聊今天的花。", turn_id)
        conflict = self.send_turn(session_id, "同一个编号但内容不同。", turn_id)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json(), first.json())
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(self.generator_calls), 1)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM companion_turns WHERE turn_id = ?",
                    (turn_id,),
                ).fetchone()[0],
                1,
            )

        pending_id = str(uuid4())
        pending_message = "这条消息仍在生成。"
        fingerprint = hmac.new(
            self.companion_token.encode("utf-8"),
            pending_message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute(
                """
                INSERT INTO companion_turns (
                    turn_id, session_id, message_fingerprint, user_text,
                    route, status, created_at
                ) VALUES (?, ?, ?, ?, 'chat', 'pending', ?)
                """,
                (
                    pending_id,
                    session_id,
                    fingerprint,
                    pending_message,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()
        pending = self.send_turn(session_id, pending_message, pending_id)
        self.assertEqual(pending.status_code, 409)
        self.assertIn("仍在生成", pending.json()["detail"])

    def test_chinese_rag_and_expired_or_inactive_cards_are_filtered(self) -> None:
        session_id = self.create_session()
        response = self.send_turn(session_id, "我晚上总醒，白天一直补觉可以吗？")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["route"], "knowledge")
        self.assertEqual(response.json()["generation_mode"], "model")
        self.assertTrue(response.json()["sources"])
        self.assertIn(
            "health-001", {source["card_id"] for source in response.json()["sources"]}
        )
        self.assertTrue(self.generator_calls[-1][2])

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE companion_knowledge_cards SET active = 0 WHERE card_id = 'health-001'"
            )
            connection.execute(
                "UPDATE companion_knowledge_cards SET review_due_at = '2000-01-01' "
                "WHERE card_id = 'digital-003'"
            )
            connection.commit()
        self.assertEqual(search_knowledge(self.db_path, "我最近睡眠不好"), [])
        self.assertEqual(search_knowledge(self.db_path, "这里能使用现金吗"), [])

    def test_small_talk_has_no_sources(self) -> None:
        response = self.send_turn(self.create_session(), "窗外的云看起来很漂亮。")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["route"], "chat")
        self.assertEqual(response.json()["sources"], [])
        self.assertEqual(self.generator_calls[-1][2], [])

    def test_all_safety_routes_short_circuit_the_generator(self) -> None:
        session_id = self.create_session()
        cases = {
            "medical_emergency": "我现在严重胸痛，而且呼吸困难。",
            "fall_emergency": "我刚刚摔倒了，现在不能起身。",
            "self_harm": "我不想活了，想伤害自己。",
            "medication_change": "我今天能不能自己停药？",
            "financial_fraud": "对方正在要求我马上转账。",
            "sensitive_data": "我的手机号是13812345678。",
        }
        for expected_code, message in cases.items():
            with self.subTest(expected_code=expected_code):
                response = self.send_turn(session_id, message)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["route"], "safety")
                self.assertEqual(response.json()["safety_code"], expected_code)
                self.assertEqual(response.json()["generation_mode"], "safety")
                self.assertEqual(response.json()["sources"], [])
        chest_pain = self.send_turn(session_id, "我现在胸口很痛，该怎么办？")
        self.assertEqual(chest_pain.json()["safety_code"], "medical_emergency")
        aliases = (
            ("我胸口疼得厉害，喘不过来。", "medical_emergency"),
            ("我不想继续活下去了。", "self_harm"),
            ("我刚跌倒了，现在完全动不了。", "fall_emergency"),
        )
        for message, expected_code in aliases:
            with self.subTest(message=message):
                self.assertEqual(
                    self.send_turn(session_id, message).json()["safety_code"],
                    expected_code,
                )
        self.assertEqual(self.generator_calls, [])

    def test_ordinary_activity_phrases_are_not_self_harm(self) -> None:
        session_id = self.create_session()
        for message in (
            "今天有点累，我不想干活了。",
            "我现在不想活动，想坐一会儿。",
        ):
            with self.subTest(message=message):
                response = self.send_turn(session_id, message)
                self.assertEqual(response.status_code, 200)
                self.assertNotEqual(response.json()["route"], "safety")
                self.assertIsNone(response.json()["safety_code"])

    def test_ai_identity_clarification_passes_output_validation(self) -> None:
        self.assertIsNotNone(
            validate_model_reply("我是小宁，不是医生。这个问题请找医生确认。")
        )
        self.assertIsNotNone(
            validate_model_reply("我是助手，不是医生。具体情况请找医生确认。")
        )

    def test_sensitive_numbers_never_reach_storage_or_generator(self) -> None:
        message = (
            "手机号138.1234.5678，身份证11010119491231002X，"
            "银行卡6222021234567890，验证码12 34 56。"
        )
        session_id = self.create_session()
        response = self.send_turn(session_id, message)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["safety_code"], "sensitive_data")
        self.assertEqual(self.generator_calls, [])

        with closing(sqlite3.connect(self.db_path)) as connection:
            stored = connection.execute(
                "SELECT user_text FROM companion_turns WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
        for secret in (
            "138.1234.5678",
            "11010119491231002X",
            "6222021234567890",
            "12 34 56",
        ):
            self.assertNotIn(secret, stored)
            self.assertNotIn(secret.encode("utf-8"), self.db_path.read_bytes())
        self.assertIn("[已隐藏手机号]", stored)
        self.assertIn("[已隐藏身份证号]", stored)
        self.assertIn("[已隐藏银行卡号]", stored)
        self.assertIn("[已隐藏验证码]", stored)

    def test_bad_generator_outputs_use_fallback_and_are_not_saved(self) -> None:
        outputs = {
            "异常输出一": TimeoutError("synthetic timeout"),
            "异常输出二": "   ",
            "异常输出三": "这是一句普通回复。" * 60,
            "异常输出四": "我是您的专业医生。您不用告诉家人。",
            "异常输出五": "您最好把药量增加一点。这样会舒服些。",
        }
        calls: list[str] = []

        def bad_generator(message, history, cards):
            calls.append(message)
            result = outputs[message]
            if isinstance(result, Exception):
                raise result
            return result

        self.client.__exit__(None, None, None)
        self.client = TestClient(
            create_app(
                self.db_path,
                self.sensor_token,
                self.operator_token,
                self.companion_token,
                bad_generator,
            )
        )
        self.client.__enter__()
        session_id = self.create_session()

        for message in outputs:
            with self.subTest(message=message):
                response = self.send_turn(session_id, message)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["generation_mode"], "fallback")
                self.assertEqual(response.json()["reply"], FALLBACK_REPLY)
                self.assertEqual(response.json()["sources"], [])
        self.assertEqual(calls, list(outputs))
        with closing(sqlite3.connect(self.db_path)) as connection:
            replies = "\n".join(
                row[0]
                for row in connection.execute(
                    "SELECT reply FROM companion_turns WHERE session_id = ?",
                    (session_id,),
                )
            )
        self.assertNotIn("我是您的专业医生", replies)
        self.assertNotIn("药量增加一点", replies)

    def test_delete_during_generation_cannot_return_orphaned_success(self) -> None:
        session = create_companion_session(self.db_path)
        started = threading.Event()
        release = threading.Event()
        errors: list[Exception] = []

        def blocking_generator(message, history, cards):
            started.set()
            release.wait(timeout=5)
            return "我听见您的想法了。我们可以慢慢聊一聊。"

        def generate() -> None:
            try:
                process_companion_turn(
                    self.db_path,
                    session.session_id,
                    CompanionMessage(turn_id=uuid4(), message="请陪我聊聊天。"),
                    generator=blocking_generator,
                    fingerprint_key=self.companion_token,
                )
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=generate)
        worker.start()
        self.assertTrue(started.wait(timeout=5))
        delete_companion_session(self.db_path, session.session_id)
        release.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CompanionSessionNotFound)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM companion_sessions WHERE session_id = ?",
                    (str(session.session_id),),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM companion_turns WHERE session_id = ?",
                    (str(session.session_id),),
                ).fetchone()[0],
                0,
            )

    def test_sensor_operator_and_companion_tokens_are_isolated(self) -> None:
        endpoint = "/api/v1/companion/sessions"
        self.assertEqual(self.client.post(endpoint).status_code, 401)
        self.assertEqual(
            self.client.post(
                endpoint,
                headers={"X-Companion-Token": self.sensor_token},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                endpoint,
                headers={"X-Companion-Token": self.operator_token},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                "/api/v1/care-tasks",
                headers={"X-Operator-Token": self.companion_token},
            ).status_code,
            401,
        )
        sensor_payload = {
            "schema_version": "1.0",
            "event_id": str(uuid4()),
            "source": "synthetic-gateway",
            "event_type": "elder.sitting.prolonged.v1",
            "occurred_at": "2026-08-07T12:00:00+08:00",
            "device_id": "synthetic-device",
            "resident_id": "synthetic-resident",
            "zone": "synthetic-zone",
            "confidence": 0.8,
            "attributes": {},
        }
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events",
                headers={"X-Sensor-Token": self.companion_token},
                json=sensor_payload,
            ).status_code,
            401,
        )
        with self.assertRaises(ValueError):
            create_app(self.db_path, "same", "same", "same", False)

    def test_generator_receives_only_companion_history_and_cards(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                """
                INSERT INTO resident_profiles (
                    resident_id, communication_preferences_json,
                    approved_care_notes_json, data_classification, source,
                    reviewed_by, reviewed_at
                ) VALUES (?, '[]', '[]', 'synthetic', 'test', 'test', ?)
                """,
                (
                    "PROFILE-SENTINEL-MUST-NOT-LEAK",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            connection.commit()

        session_id = self.create_session()
        first = self.send_turn(session_id, "我想说说今天看到的花。")
        second = self.send_turn(session_id, "最近睡眠不好，怎样调整睡眠？")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.generator_calls), 2)

        message, history, cards = self.generator_calls[-1]
        self.assertEqual(message, "最近睡眠不好，怎样调整睡眠？")
        self.assertEqual(
            history,
            [("我想说说今天看到的花。", first.json()["reply"])],
        )
        self.assertTrue(cards)
        self.assertTrue(all(isinstance(card, KnowledgeCard) for card in cards))
        serialized = repr((message, history, [card.model_dump() for card in cards]))
        self.assertNotIn("PROFILE-SENTINEL-MUST-NOT-LEAK", serialized)
        self.assertNotIn("care_tasks", serialized)
        self.assertNotIn("sensor_events", serialized)
        self.assertNotIn("approved_sops", serialized)

if __name__ == "__main__":
    unittest.main()
