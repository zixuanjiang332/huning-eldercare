import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.agent_output import (
    AgentCaseBrief,
    EvidenceReference,
    UnsupportedEvidenceReference,
    validate_agent_reference_ids,
)
from app.main import create_app, initialize_database
from scripts.load_demo_data import main as load_demo_data


class SensorEventApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.client = TestClient(
            create_app(self.db_path, "test-sensor-token", "test-operator-token")
        )
        self.client.__enter__()
        self.headers = {"X-Sensor-Token": "test-sensor-token"}
        self.operator_headers = {"X-Operator-Token": "test-operator-token"}
        self.payload = {
            "schema_version": "1.0",
            "event_id": "7ef2ce8e-d7ae-4f50-978f-ef0f96536d1b",
            "source": "gateway-building-a",
            "event_type": "elder.fall.detected.v1",
            "occurred_at": "2026-08-07T20:30:00+08:00",
            "device_id": "fall-sensor-203-1",
            "resident_id": "resident-017",
            "zone": "room-203",
            "confidence": 0.93,
            "attributes": {},
        }

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def test_event_creates_one_task_and_is_idempotent(self) -> None:
        first = self.client.post(
            "/api/v1/sensor-events", json=self.payload, headers=self.headers
        )
        duplicate = self.client.post(
            "/api/v1/sensor-events", json=self.payload, headers=self.headers
        )

        self.assertEqual(first.status_code, 200)
        self.assertFalse(first.json()["duplicate"])
        self.assertEqual(first.json()["priority"], "critical")
        self.assertEqual(duplicate.status_code, 200)
        self.assertTrue(duplicate.json()["duplicate"])
        self.assertEqual(duplicate.json()["task_id"], first.json()["task_id"])

        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sensor_events").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM care_tasks").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 1)

        changed = {**self.payload, "zone": "room-204"}
        conflict = self.client.post(
            "/api/v1/sensor-events", json=changed, headers=self.headers
        )
        self.assertEqual(conflict.status_code, 409)

    def test_auth_and_contract_validation(self) -> None:
        self.assertEqual(
            self.client.post("/api/v1/sensor-events", json=self.payload).status_code,
            401,
        )

        extra_field = {**self.payload, "severity": "critical"}
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events", json=extra_field, headers=self.headers
            ).status_code,
            422,
        )

        missing_resident = {**self.payload}
        missing_resident.pop("resident_id")
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events", json=missing_resident, headers=self.headers
            ).status_code,
            422,
        )

        no_timezone = {**self.payload, "occurred_at": "2026-08-07T20:30:00"}
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events", json=no_timezone, headers=self.headers
            ).status_code,
            422,
        )

        raw_samples = {**self.payload, "attributes": {"samples": [1, 2, 3]}}
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events", json=raw_samples, headers=self.headers
            ).status_code,
            422,
        )

        blank_attribute = {**self.payload, "attributes": {"note": "   "}}
        self.assertEqual(
            self.client.post(
                "/api/v1/sensor-events", json=blank_attribute, headers=self.headers
            ).status_code,
            422,
        )

        offline = {
            **self.payload,
            "event_id": "27bc9f34-1006-4058-9334-68bf5d0be0e3",
            "event_type": "device.offline.detected.v1",
        }
        offline.pop("resident_id")
        offline.pop("confidence")
        response = self.client.post(
            "/api/v1/sensor-events", json=offline, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["priority"], "high")

    def test_care_task_lifecycle_is_authorized_and_audited(self) -> None:
        created = self.client.post(
            "/api/v1/sensor-events", json=self.payload, headers=self.headers
        ).json()
        task_id = created["task_id"]
        task_url = f"/api/v1/care-tasks/{task_id}/status"

        self.assertEqual(self.client.get("/api/v1/care-tasks").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/api/v1/care-tasks",
                headers={"X-Operator-Token": "test-sensor-token"},
            ).status_code,
            401,
        )

        open_tasks = self.client.get(
            "/api/v1/care-tasks", headers=self.operator_headers
        ).json()
        self.assertEqual(len(open_tasks), 1)
        self.assertEqual(open_tasks[0]["status"], "new")
        self.assertEqual(open_tasks[0]["priority"], "critical")

        invalid = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={
                "status": "resolved",
                "operator_id": "caregiver-001",
                "note": "试图跳过处理步骤",
            },
        )
        self.assertEqual(invalid.status_code, 409)

        observation_url = f"/api/v1/care-tasks/{task_id}/observations"
        observation_body = {
            "observation_id": "2b948d50-b812-471d-8f91-d8e9461be834",
            "operator_id": "caregiver-001",
            "content": "老人能够回应，护理员正在核验现场情况。",
        }
        self.assertEqual(
            self.client.post(
                observation_url,
                headers=self.operator_headers,
                json=observation_body,
            ).status_code,
            409,
        )

        acknowledged_body = {
            "status": "acknowledged",
            "operator_id": "caregiver-001",
            "note": "已到达现场",
        }
        acknowledged = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json=acknowledged_body,
        )
        repeated = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json=acknowledged_body,
        )
        self.assertEqual(acknowledged.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["status"], "acknowledged")

        observation = self.client.post(
            observation_url,
            headers=self.operator_headers,
            json=observation_body,
        )
        repeated_observation = self.client.post(
            observation_url,
            headers=self.operator_headers,
            json=observation_body,
        )
        self.assertEqual(observation.status_code, 200)
        self.assertEqual(repeated_observation.status_code, 200)
        self.assertEqual(
            repeated_observation.json()["observation_id"],
            observation_body["observation_id"],
        )
        changed_observation = {
            **observation_body,
            "content": "同一编号却是不同反馈。",
        }
        self.assertEqual(
            self.client.post(
                observation_url,
                headers=self.operator_headers,
                json=changed_observation,
            ).status_code,
            409,
        )

        in_progress = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={
                "status": "in_progress",
                "operator_id": "caregiver-001",
                "note": "正在现场核验",
            },
        )
        self.assertEqual(in_progress.status_code, 200)

        missing_note = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={"status": "resolved", "operator_id": "caregiver-001"},
        )
        self.assertEqual(missing_note.status_code, 422)

        resolved = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={
                "status": "resolved",
                "operator_id": "caregiver-001",
                "note": "现场处置完成",
            },
        )
        self.assertEqual(resolved.status_code, 200)
        self.assertEqual(resolved.json()["status"], "resolved")
        self.assertEqual(
            self.client.post(
                observation_url,
                headers=self.operator_headers,
                json=observation_body,
            ).status_code,
            200,
        )

        self.assertEqual(
            self.client.get(
                "/api/v1/care-tasks", headers=self.operator_headers
            ).json(),
            [],
        )
        closed = self.client.get(
            "/api/v1/care-tasks?include_closed=true", headers=self.operator_headers
        ).json()
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["status"], "resolved")

        with closing(sqlite3.connect(self.db_path)) as connection:
            audit_rows = connection.execute(
                """
                SELECT details_json FROM audit_logs
                WHERE action = 'care_task.status_changed'
                ORDER BY id
                """
            ).fetchall()
            observation_count = connection.execute(
                "SELECT COUNT(*) FROM care_observations"
            ).fetchone()[0]
        self.assertEqual(len(audit_rows), 3)
        self.assertEqual(observation_count, 1)
        self.assertIn('"operator_id": "caregiver-001"', audit_rows[-1][0])

        context = self.client.get(
            f"/api/v1/care-tasks/{task_id}/agent-context",
            headers=self.operator_headers,
        ).json()
        self.assertEqual(len(context["staff_observations"]), 1)
        self.assertEqual(
            context["staff_observations"][0]["content"],
            observation_body["content"],
        )
        brief = self.client.get(
            f"/api/v1/care-tasks/{task_id}/agent-brief",
            headers=self.operator_headers,
        ).json()
        self.assertIn("上下文含 1 条人工现场反馈", brief["event_summary"])
        self.assertIn(
            f"observation:{observation_body['observation_id']}",
            {item["reference"] for item in brief["evidence"]},
        )

        unknown = self.client.patch(
            "/api/v1/care-tasks/77f50db8-6bc5-4f95-93e2-54215e3c44c2/status",
            headers=self.operator_headers,
            json=acknowledged_body,
        )
        self.assertEqual(unknown.status_code, 404)

    def test_agent_context_contains_traceable_evidence(self) -> None:
        with patch.dict(os.environ, {"HUNING_DB_PATH": str(self.db_path)}):
            load_demo_data()

        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(
                """
                INSERT INTO approved_sops (
                    sop_id, event_type, title, version, content, source,
                    reviewed_by, reviewed_at, review_due_at, active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    "sop-expired-demo",
                    "elder.fall.detected.v1",
                    "已过期演示流程",
                    "demo-expired",
                    "该内容不得返回给 Agent。",
                    "synthetic-demo-v1",
                    "demo-reviewer",
                    "2020-01-01T00:00:00+08:00",
                    "2020-02-01T00:00:00+08:00",
                ),
            )
            connection.commit()

        older_event = {
            **self.payload,
            "event_id": "1f85accc-43cc-4e60-b6cb-a72b059c8294",
            "event_type": "elder.sitting.prolonged.v1",
            "occurred_at": "2026-08-07T19:30:00+08:00",
        }
        self.client.post(
            "/api/v1/sensor-events", json=older_event, headers=self.headers
        )
        current = self.client.post(
            "/api/v1/sensor-events", json=self.payload, headers=self.headers
        ).json()

        context = self.client.get(
            f"/api/v1/care-tasks/{current['task_id']}/agent-context",
            headers=self.operator_headers,
        )
        self.assertEqual(context.status_code, 200)
        self.assertEqual(context.json()["current_task"]["event_id"], self.payload["event_id"])
        self.assertEqual(context.json()["recent_tasks"][0]["event_id"], older_event["event_id"])
        self.assertEqual(context.json()["resident_profile"]["resident_id"], "resident-017")
        self.assertEqual(context.json()["resident_profile"]["source"], "synthetic-demo-v1")
        self.assertEqual(len(context.json()["approved_sops"]), 1)
        self.assertEqual(context.json()["approved_sops"][0]["source"], "synthetic-demo-v1")
        self.assertEqual(
            context.json()["approved_sops"][0]["review_due_at"],
            "2027-12-31T23:59:59+08:00",
        )
        self.assertNotIn("已过期演示流程", context.text)
        self.assertNotIn("payload_json", context.text)

        brief_response = self.client.get(
            f"/api/v1/care-tasks/{current['task_id']}/agent-brief",
            headers=self.operator_headers,
        )
        self.assertEqual(brief_response.status_code, 200)
        self.assertEqual(brief_response.json()["generation_mode"], "fallback")
        self.assertIn("固定规则", brief_response.json()["priority_reason"])
        self.assertTrue(brief_response.json()["evidence"])

        brief = AgentCaseBrief.model_validate(brief_response.json())
        allowed = {item.reference for item in brief.evidence}
        fabricated = brief.model_copy(
            update={
                "evidence": brief.evidence
                + [EvidenceReference(reference="event:not-real", supports="虚构内容")]
            }
        )
        with self.assertRaises(UnsupportedEvidenceReference):
            validate_agent_reference_ids(fabricated, allowed)

        missing = self.client.get(
            "/api/v1/care-tasks/77f50db8-6bc5-4f95-93e2-54215e3c44c2/agent-context",
            headers=self.operator_headers,
        )
        self.assertEqual(missing.status_code, 404)

    def test_old_sop_table_gets_safe_review_due_migration(self) -> None:
        legacy_db = Path(self.temp_dir.name) / "legacy-sop.db"
        with closing(sqlite3.connect(legacy_db)) as connection:
            connection.execute(
                """
                CREATE TABLE approved_sops (
                    sop_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    version TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    reviewed_by TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,
                    active INTEGER NOT NULL,
                    PRIMARY KEY (sop_id, version)
                )
                """
            )
            connection.execute(
                """
                INSERT INTO approved_sops VALUES (
                    'legacy-sop', 'elder.fall.detected.v1', '旧资料', '1.0',
                    '未设置复审日期', 'legacy', 'reviewer',
                    '2025-01-01T00:00:00+08:00', 1
                )
                """
            )
            connection.commit()

        initialize_database(legacy_db)

        with closing(sqlite3.connect(legacy_db)) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(approved_sops)")
            }
            self.assertIn("review_due_at", columns)
            self.assertIsNone(
                connection.execute(
                    "SELECT review_due_at FROM approved_sops WHERE sop_id = 'legacy-sop'"
                ).fetchone()[0]
            )

    def test_false_alarm_is_a_documented_terminal_state(self) -> None:
        task_id = self.client.post(
            "/api/v1/sensor-events", json=self.payload, headers=self.headers
        ).json()["task_id"]
        task_url = f"/api/v1/care-tasks/{task_id}/status"

        for target in ("acknowledged", "in_progress"):
            response = self.client.patch(
                task_url,
                headers=self.operator_headers,
                json={
                    "status": target,
                    "operator_id": "caregiver-002",
                    "note": "人工核验中",
                },
            )
            self.assertEqual(response.status_code, 200)

        self.assertEqual(
            self.client.patch(
                task_url,
                headers=self.operator_headers,
                json={"status": "false_alarm", "operator_id": "caregiver-002"},
            ).status_code,
            422,
        )
        false_alarm = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={
                "status": "false_alarm",
                "operator_id": "caregiver-002",
                "note": "现场确认老人未跌倒",
            },
        )
        self.assertEqual(false_alarm.status_code, 200)
        self.assertEqual(false_alarm.json()["status"], "false_alarm")

        reopen = self.client.patch(
            task_url,
            headers=self.operator_headers,
            json={
                "status": "acknowledged",
                "operator_id": "caregiver-002",
                "note": "尝试重新打开",
            },
        )
        self.assertEqual(reopen.status_code, 409)


if __name__ == "__main__":
    unittest.main()
