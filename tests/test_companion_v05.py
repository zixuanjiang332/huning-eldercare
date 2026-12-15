import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from app.companion import (
    FALLBACK_REPLY,
    CompanionMessage,
    CompanionStreamChunk,
    QwenGenerator,
    _pack_history,
    create_bailian_memory_client,
    create_qwen_generator,
    initialize_companion_database,
    mirror_companion_memory_events,
    prepare_companion_messages,
    search_companion_memories,
    start_companion_turn,
)
from app.main import create_app
from app.memory_extraction import run_memory_extraction


REPLY = "我听见您的想法了。我们可以慢慢聊一聊。"
TOKEN = "companion-v05-token"


class FakeMemory:
    def __init__(self, *, fail_add=0, fail_update=False, fail_delete=False):
        self.fail_add = fail_add
        self.fail_update = fail_update
        self.fail_delete = fail_delete
        self.nodes = {}
        self.add_calls = []

    def add(self, messages):
        self.add_calls.append([dict(message) for message in messages])
        if self.fail_add:
            self.fail_add -= 1
            raise RuntimeError("synthetic AddMemory failure")
        memory_id = f"memory-{len(self.nodes) + 1}"
        content = messages[0]["content"]
        node = {"memory_node_id": memory_id, "event": "ADD", "content": content}
        self.nodes[memory_id] = node
        return [node]

    def list(self, *, page_num=1, page_size=100):
        return list(self.nodes.values())

    def update(self, memory_id, content):
        if self.fail_update:
            raise RuntimeError("synthetic UpdateMemory failure")
        self.nodes[memory_id] = {
            "memory_node_id": memory_id,
            "event": "UPDATE",
            "content": content,
        }
        return {}

    def delete(self, memory_id):
        if self.fail_delete:
            raise RuntimeError("synthetic DeleteMemory failure")
        self.nodes.pop(memory_id, None)
        return {}


class FakeGenerator:
    def __init__(self, reply=REPLY):
        self.reply = reply
        self.calls = []

    def __call__(self, message, history, cards):
        self.calls.append((message, list(history), list(cards)))
        return self.reply


class StreamGenerator:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.calls = []

    def prepare(self, started):
        return prepare_companion_messages(started, "synthetic system prompt")

    def stream(self, messages):
        self.calls.append(list(messages))
        yield CompanionStreamChunk(delta="第一句。")
        if self.fail:
            raise RuntimeError("synthetic stream failure")
        yield CompanionStreamChunk(delta="第二句。")
        yield CompanionStreamChunk(
            usage={"prompt_tokens": 7, "completion_tokens": 2},
            first_token_ms=1,
            total_ms=2,
        )


def parse_sse(text):
    parsed = []
    for block in text.strip().split("\n\n"):
        lines = block.splitlines()
        name = next(line[7:] for line in lines if line.startswith("event: "))
        data = next(line[6:] for line in lines if line.startswith("data: "))
        parsed.append((name, json.loads(data)))
    return parsed


class CompanionV05Test(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "companion.db"
        self.generator = FakeGenerator()
        self.memory = FakeMemory()
        self.client = TestClient(
            create_app(
                self.db_path,
                "sensor-v05-token",
                "operator-v05-token",
                TOKEN,
                self.generator,
                companion_memory_client=self.memory,
            )
        )
        self.client.__enter__()
        self.headers = {"X-Companion-Token": TOKEN}

    def test_memory_factory_requires_explicit_lite_project(self):
        config = {
            "HUNING_MEMORY_ENABLED": "true",
            "HUNING_LLM_API_KEY": "synthetic-key",
            "HUNING_MEMORY_LIBRARY_ID": "synthetic-library",
            "HUNING_MEMORY_PROJECT_ID": "",
        }
        with patch.dict(os.environ, config, clear=False):
            self.assertIsNone(create_bailian_memory_client())

        config["HUNING_MEMORY_PROJECT_ID"] = "synthetic-lite-project"
        with patch.dict(os.environ, config, clear=False):
            client = create_bailian_memory_client()
        self.assertIsNotNone(client)
        self.assertEqual(client.project_id, "synthetic-lite-project")

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def session(self):
        response = self.client.post("/api/v1/companion/sessions", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        return response.json()["session_id"]

    def turn(self, session_id, message="聊聊天", turn_id=None):
        return self.client.post(
            f"/api/v1/companion/sessions/{session_id}/turns",
            headers=self.headers,
            json={"turn_id": turn_id or str(uuid4()), "message": message},
        )

    def test_stream_order_and_local_memory_replaces_bailian_add(self):
        observed_status = []

        def add(messages):
            with closing(sqlite3.connect(self.db_path)) as connection:
                observed_status.append(
                    connection.execute(
                        "SELECT status FROM companion_turns ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()[0]
                )
            return FakeMemory.add(self.memory, messages)

        self.memory.add = add
        stream_generator = StreamGenerator()
        self.client.__exit__(None, None, None)
        self.client = TestClient(
            create_app(
                self.db_path,
                "sensor-v05-token",
                "operator-v05-token",
                TOKEN,
                stream_generator,
                companion_memory_client=self.memory,
            )
        )
        self.client.__enter__()
        response = self.client.post(
            f"/api/v1/companion/sessions/{self.session()}/turns/stream",
            headers=self.headers,
            json={"turn_id": str(uuid4()), "message": "请记住：我喜欢黄梅戏"},
        )
        self.assertEqual(response.status_code, 200)
        events = parse_sse(response.text)
        self.assertEqual([name for name, _ in events], ["meta", "delta", "delta", "done", "end"])
        self.assertIn(events[0][1]["route"], {"chat", "knowledge"})
        self.assertEqual(events[1][1]["delta"] + events[2][1]["delta"], "第一句。第二句。")
        self.assertEqual(events[3][1]["response"]["generation_mode"], "model")
        # V0.7 durable work does not keep SSE open; explicit-only test drain.
        run_memory_extraction(self.db_path, False, force=True)
        self.assertEqual(self.client.get("/api/v1/companion/memories", headers=self.headers).json()[0]["source"], "local_explicit")
        self.assertEqual(events[-1][1], {"ok": True})
        self.assertEqual(observed_status, [])  # V0.6 never calls the old remote client.

    def test_stream_failure_marks_failed_and_same_turn_id_retries(self):
        stream_generator = StreamGenerator(fail=True)
        self.client.__exit__(None, None, None)
        self.client = TestClient(
            create_app(
                self.db_path,
                "sensor-v05-token",
                "operator-v05-token",
                TOKEN,
                stream_generator,
                companion_memory_client=False,
            )
        )
        self.client.__enter__()
        session_id = self.session()
        turn_id = str(uuid4())
        first = self.client.post(
            f"/api/v1/companion/sessions/{session_id}/turns/stream",
            headers=self.headers,
            json={"turn_id": turn_id, "message": "流式失败"},
        )
        self.assertEqual([name for name, _ in parse_sse(first.text)], ["meta", "delta", "error", "end"])
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM companion_turns WHERE turn_id = ?", (turn_id,)).fetchone()[0], "failed")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companion_turns WHERE status = 'pending'").fetchone()[0], 0)
        stream_generator.fail = False
        second = self.client.post(
            f"/api/v1/companion/sessions/{session_id}/turns/stream",
            headers=self.headers,
            json={"turn_id": turn_id, "message": "流式失败"},
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(parse_sse(second.text)[-1][1], {"ok": True})

    def test_completed_turn_is_idempotent_and_conflict_is_409(self):
        session_id = self.session()
        turn_id = str(uuid4())
        first = self.turn(session_id, "同一条消息", turn_id)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(self.generator.calls), 1)
        again = self.turn(session_id, "同一条消息", turn_id)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json(), first.json())
        self.assertEqual(len(self.generator.calls), 1)
        conflict = self.turn(session_id, "不同消息", turn_id)
        self.assertEqual(conflict.status_code, 409)

    def test_context_packs_100_turns_with_recent_four_and_keeps_rows(self):
        history = []
        for index in range(100):
            history.extend(
                [
                    {"role": "user", "content": f"旧用户消息 {index} " + "甲" * 80},
                    {"role": "assistant", "content": f"旧助手消息 {index} " + "乙" * 80},
                ]
            )
        current = {"role": "user", "content": "当前精确消息"}
        packed = _pack_history(
            [*history, current], summary="", summary_cursor=0,
            system_blocks=("system",),
        )
        self.assertLessEqual(packed.estimated_input_tokens if hasattr(packed, "estimated_input_tokens") else packed.used_tokens, 6000)
        self.assertEqual(packed.messages[-1], current)
        self.assertEqual(packed.messages[-9:-1], history[-8:])
        self.assertLessEqual(len(packed.summary), 600)
        session_id = self.session()
        with closing(sqlite3.connect(self.db_path)) as connection:
            now = "2026-08-28T00:00:00+00:00"
            for index in range(100):
                connection.execute(
                    "INSERT INTO companion_turns (turn_id, session_id, message_fingerprint, user_text, route, reply, generation_mode, status, created_at) VALUES (?, ?, ?, ?, 'chat', ?, 'model', 'completed', ?)",
                    (str(uuid4()), session_id, str(index), f"u{index}", f"a{index}", now),
                )
            connection.commit()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companion_turns WHERE session_id = ?", (session_id,)).fetchone()[0], 100)
        started = start_companion_turn(
            self.db_path,
            UUID(session_id),
            CompanionMessage(turn_id=uuid4(), message="当前精确消息"),
            fingerprint_key=TOKEN,
        )
        prepared = prepare_companion_messages(started, "system")
        self.assertLessEqual(prepared.estimated_input_tokens, 6000)
        self.assertEqual(prepared.messages[-1], {"role": "user", "content": "当前精确消息"})
        self.assertEqual(prepared.messages[-9:-1], started.history_messages[-9:-1])
        self.assertLessEqual(len(started.proposed_summary), 600)

    def test_v04_migration_preserves_records_and_accepts_failed_status(self):
        self.client.__exit__(None, None, None)
        migration_db = Path(self.temp_dir.name) / "v04.db"
        session_id, turn_id = str(uuid4()), str(uuid4())
        with closing(sqlite3.connect(migration_db)) as connection:
            connection.executescript(
                """
                CREATE TABLE companion_sessions (session_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE companion_turns (
                    turn_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, message_fingerprint TEXT NOT NULL,
                    user_text TEXT NOT NULL, route TEXT NOT NULL CHECK (route IN ('chat','knowledge','safety')),
                    safety_code TEXT, reply TEXT, generation_mode TEXT, sources_json TEXT NOT NULL,
                    trace_json TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('pending','completed')),
                    created_at TEXT NOT NULL, completed_at TEXT
                );
                CREATE TABLE companion_memories (
                    memory_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, content TEXT NOT NULL,
                    source TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES companion_sessions(session_id)
                );
                """
            )
            connection.execute("INSERT INTO companion_sessions VALUES (?, ?, ?)", (session_id, "2026-08-01", "2026-08-01"))
            connection.execute("INSERT INTO companion_turns (turn_id, session_id, message_fingerprint, user_text, route, safety_code, reply, generation_mode, sources_json, trace_json, status, created_at, completed_at) VALUES (?, ?, ?, ?, 'chat', NULL, ?, 'model', '[]', '[]', 'completed', ?, ?)", (turn_id, session_id, "fp", "旧记录", "旧回复", "2026-08-01", "2026-08-01"))
            connection.execute("INSERT INTO companion_memories VALUES (?, ?, ?, 'bailian', ?, ?)", ("old-memory", session_id, "旧记忆", "2026-08-01", "2026-08-01"))
            connection.commit()
        initialize_companion_database(migration_db, Path("data/companion_knowledge.json"))
        with closing(sqlite3.connect(migration_db)) as connection:
            self.assertEqual(connection.execute("SELECT user_text FROM companion_turns WHERE turn_id = ?", (turn_id,)).fetchone()[0], "旧记录")
            self.assertEqual(connection.execute("SELECT session_id FROM companion_memories WHERE memory_id = 'old-memory'").fetchone()[0], session_id)
            connection.execute("UPDATE companion_turns SET status = 'failed', reply = ? WHERE turn_id = ?", (FALLBACK_REPLY, turn_id))
            connection.commit()
            self.assertEqual(connection.execute("SELECT status FROM companion_turns WHERE turn_id = ?", (turn_id,)).fetchone()[0], "failed")

    def test_restart_recovers_history_summary_cursor_and_memory_mirror(self):
        session_id = self.session()
        self.assertEqual(self.turn(session_id, "重启前的聊天").status_code, 200)
        mirror_companion_memory_events(
            self.db_path,
            None,
            [{"memory_node_id": "restart-memory", "event": "ADD", "content": "喜欢太极拳"}],
        )
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                "UPDATE companion_sessions SET summary = ?, summary_cursor = 2 WHERE session_id = ?",
                ("重启前摘要", session_id),
            )
            connection.commit()

        self.client.__exit__(None, None, None)
        self.client = TestClient(
            create_app(
                self.db_path,
                "sensor-v05-token",
                "operator-v05-token",
                TOKEN,
                False,
                companion_memory_client=False,
            )
        )
        self.client.__enter__()
        turns = self.client.get(
            f"/api/v1/companion/sessions/{session_id}/turns", headers=self.headers
        )
        memories = self.client.get("/api/v1/companion/memories", headers=self.headers)
        self.assertEqual(turns.json()[0]["user_text"], "重启前的聊天")
        self.assertIn("restart-memory", {item["memory_id"] for item in memories.json()})
        with closing(sqlite3.connect(self.db_path)) as connection:
            summary, cursor = connection.execute(
                "SELECT summary, summary_cursor FROM companion_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        self.assertEqual((summary, cursor), ("重启前摘要", 2))
        self.assertEqual(search_companion_memories(self.db_path, "太极拳")[0].memory_id, "restart-memory")

    def test_memories_cross_sessions_and_session_delete_keeps_global_memory(self):
        first, second = self.session(), self.session()
        mirror_companion_memory_events(self.db_path, UUID(first), [{"memory_node_id": "shared", "event": "ADD", "content": "喜欢茉莉花茶"}])
        self.assertEqual(search_companion_memories(self.db_path, "茉莉花茶")[0].memory_id, "shared")
        self.assertEqual(self.client.delete(f"/api/v1/companion/sessions/{first}", headers=self.headers).status_code, 204)
        self.assertEqual(len(search_companion_memories(self.db_path, "茉莉花茶")), 1)
        self.assertNotEqual(first, second)

    def test_legacy_memory_client_cannot_enable_cloud_writes(self):
        self.memory.fail_add = 1
        first_session = self.session()
        self.assertEqual(self.turn(first_session, "第一轮").status_code, 200)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertIsNone(connection.execute("SELECT memory_synced_at FROM companion_turns").fetchone()[0])
        second_session = self.session()
        self.assertEqual(self.turn(second_session, "第二轮").status_code, 200)
        self.assertEqual(len(self.memory.add_calls), 0)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companion_turns WHERE memory_synced_at IS NULL").fetchone()[0], 2)

    def test_local_mutations_ignore_remote_failure_and_clear_keeps_chats(self):
        mirror_companion_memory_events(self.db_path, None, [{"memory_node_id": "local", "event": "ADD", "content": "本地内容"}])
        self.memory.nodes["local"] = {"memory_node_id": "local", "event": "ADD", "content": "本地内容"}
        self.memory.fail_update = True
        edited = self.client.patch("/api/v1/companion/memories/local", headers=self.headers, json={"content": "新内容", "expected_version": 1})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.client.get("/api/v1/companion/memories", headers=self.headers).json()[0]["content"], "新内容")
        self.memory.fail_update = False
        self.memory.fail_delete = True
        self.assertEqual(self.client.delete("/api/v1/companion/memories/local?expected_version=2", headers=self.headers).status_code, 204)
        self.assertEqual(self.client.get("/api/v1/companion/memories", headers=self.headers).json(), [])
        self.memory.fail_delete = False
        self.memory.nodes["local"] = {"memory_node_id": "local", "content": "本地内容", "event": "ADD"}
        session_id = self.session()
        self.assertEqual(self.turn(session_id, "保留聊天").status_code, 200)
        self.assertEqual(self.client.delete("/api/v1/companion/memories", headers=self.headers).status_code, 204)
        self.assertEqual(self.client.get(f"/api/v1/companion/sessions/{session_id}/turns", headers=self.headers).json()[0]["user_text"], "保留聊天")

    def test_qwen_factory_uses_qwen_params_stream_usage_and_timing(self):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            if kwargs["stream"]:
                return iter([
                    SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="甲"))]),
                    SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="乙"))]),
                    SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2)),
                ])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="普通回复"))], usage=SimpleNamespace(prompt_tokens=4, completion_tokens=5))

        fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch.dict(os.environ, {"HUNING_LLM_API_KEY": "synthetic-key", "HUNING_LLM_BASE_URL": "https://example.invalid/v1", "HUNING_LLM_MODEL": "qwen3.7-flash-2026-07-15"}, clear=False), patch("app.companion.OpenAI", return_value=fake_openai) as factory:
            generator = create_qwen_generator(Path("docs/companion_prompt.md"))
        self.assertIsInstance(generator, QwenGenerator)
        self.assertEqual(factory.call_args.kwargs, {"api_key": "synthetic-key", "base_url": "https://example.invalid/v1", "timeout": 15.0, "max_retries": 0})
        generated, usage = generator.generate([{"role": "user", "content": "你好"}])
        self.assertEqual((generated, usage.total_tokens), ("普通回复", 9))
        chunks = list(generator.stream([{"role": "user", "content": "你好"}]))
        self.assertEqual("".join(chunk.delta for chunk in chunks), "甲乙")
        self.assertEqual(chunks[-1].usage.total_tokens, 5)
        self.assertGreaterEqual(chunks[-1].first_token_ms, 0)
        self.assertGreaterEqual(chunks[-1].total_ms, 0)
        self.assertEqual(calls[0]["model"], "qwen3.7-flash-2026-07-15")
        self.assertEqual(calls[0]["max_tokens"], 256)
        self.assertFalse(calls[0]["stream"])
        self.assertTrue(calls[1]["stream"])
        self.assertEqual(calls[0]["extra_body"], {"enable_thinking": False})
        self.assertNotIn("stream_options", calls[0])
        self.assertEqual(calls[1]["stream_options"], {"include_usage": True})

    def test_new_companion_endpoints_reject_other_tokens(self):
        session_id = self.session()
        wrong = {"X-Companion-Token": "sensor-v05-token"}
        endpoints = [
            ("post", f"/api/v1/companion/sessions/{session_id}/turns/stream"),
            ("get", "/api/v1/companion/memories"),
            ("patch", "/api/v1/companion/memories/x"),
            ("delete", "/api/v1/companion/memories/x"),
            ("delete", "/api/v1/companion/memories"),
            ("delete", f"/api/v1/companion/sessions/{session_id}"),
        ]
        for method, endpoint in endpoints:
            kwargs = {"headers": wrong}
            if method == "post":
                kwargs["json"] = {"turn_id": str(uuid4()), "message": "你好"}
            if method == "patch":
                kwargs["json"] = {"content": "x"}
            with self.subTest(method=method, endpoint=endpoint):
                self.assertEqual(getattr(self.client, method)(endpoint, **kwargs).status_code, 401)
        sensor_payload = {"schema_version": "1.0", "event_id": str(uuid4()), "source": "x", "event_type": "elder.fall.detected.v1", "occurred_at": "2026-08-07T10:20:30+08:00", "device_id": "x", "resident_id": "x", "zone": "x", "confidence": 0.9, "attributes": {}}
        self.assertEqual(self.client.post("/api/v1/sensor-events", headers=self.headers, json=sensor_payload).status_code, 401)


if __name__ == "__main__":
    unittest.main()
