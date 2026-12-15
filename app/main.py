from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Iterator, Literal, Self
from uuid import UUID, uuid4
from urllib.parse import unquote

from fastapi import Body, BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.agent_output import AgentCaseBrief, EvidenceReference, validate_agent_reference_ids
from app.companion import (
    CompanionError,
    CompanionHistoryTurn,
    CompanionSessionListItem,
    CompanionMessage,
    CompanionSessionNotFound,
    CompanionSessionResponse,
    CompanionTurnConflict,
    CompanionTurnPending,
    CompanionTurnResponse,
    Generator,
    MemoryClient,
    QwenGenerator,
    SAFETY_REPLIES,
    FALLBACK_REPLY,
    complete_companion_turn,
    create_companion_session,
    create_qwen_generator,
    delete_companion_session,
    fail_companion_turn,
    finish_digital_turn,
    initialize_companion_database,
    list_companion_sessions,
    list_companion_turns,
    page_companion_turns,
    process_companion_turn,
    start_companion_turn,
    search_digital_knowledge,
    redact_sensitive_text,
    detect_safety_code,
)
from app import digital_help, document_import, local_memory, storage
from app.admin import local_request_allowed, session_context
from app.memory_extraction import (
    create_memory_extractor, initialize_extraction, OrganizerWorker, mark_turn_ready,
    get_extraction_status,
    is_safe_memory_text,
)


APP_VERSION = "0.10.0"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def load_project_environment() -> None:
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    allowed = {
        "HUNING_LLM_API_KEY",
        "HUNING_LLM_BASE_URL",
        "HUNING_LLM_MODEL",
        "HUNING_DB_PATH",
        "HUNING_SENSOR_TOKEN",
        "HUNING_OPERATOR_TOKEN",
        "HUNING_COMPANION_TOKEN",
        "HUNING_ADMIN_TOKEN",
    }
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if (key in allowed or key.startswith("HUNING_MEMORY_")) and key not in os.environ and value:
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            os.environ[key] = value


load_project_environment()


class EventType(StrEnum):
    FALL = "elder.fall.detected.v1"
    VITAL_ABNORMAL = "elder.vital.abnormal.v1"
    EXIT_RISK = "elder.exit_risk.detected.v1"
    BED_EXIT = "elder.bed_exit.detected.v1"
    INACTIVITY = "elder.inactivity.prolonged.v1"
    PROLONGED_SITTING = "elder.sitting.prolonged.v1"
    DEVICE_OFFLINE = "device.offline.detected.v1"


PRIORITY_BY_EVENT = {
    EventType.FALL: "critical",
    EventType.VITAL_ABNORMAL: "critical",
    EventType.EXIT_RISK: "high",
    EventType.BED_EXIT: "high",
    EventType.INACTIVITY: "medium",
    EventType.PROLONGED_SITTING: "low",
    EventType.DEVICE_OFFLINE: "high",
}

TITLE_BY_EVENT = {
    EventType.FALL: "检测到老人跌倒",
    EventType.VITAL_ABNORMAL: "检测到生理指标异常",
    EventType.EXIT_RISK: "检测到外出风险",
    EventType.BED_EXIT: "检测到老人离床",
    EventType.INACTIVITY: "检测到长时间静止",
    EventType.PROLONGED_SITTING: "检测到老人久坐",
    EventType.DEVICE_OFFLINE: "检测到设备离线",
}


class SensorEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    schema_version: Literal["1.0"]
    event_id: UUID
    source: str = Field(min_length=1, max_length=64)
    event_type: EventType
    occurred_at: AwareDatetime
    device_id: str = Field(min_length=1, max_length=64)
    resident_id: str | None = Field(default=None, min_length=1, max_length=64)
    zone: str = Field(min_length=1, max_length=64)
    confidence: float | None = Field(default=None, ge=0, le=1)
    attributes: dict[str, str | int | float | bool | None] = Field(
        default_factory=dict, max_length=16
    )
    supersedes_id: UUID | None = None

    @model_validator(mode="after")
    def validate_event_requirements(self) -> Self:
        if self.event_type.value.startswith("elder."):
            if self.resident_id is None:
                raise ValueError("elder.* 事件必须提供 resident_id")
            if self.confidence is None:
                raise ValueError("elder.* 事件必须提供 confidence")
        if self.supersedes_id == self.event_id:
            raise ValueError("supersedes_id 不能等于 event_id")
        for key, value in self.attributes.items():
            if not key.strip() or len(key) > 64:
                raise ValueError("attributes 的键必须为 1—64 个非空字符")
            if isinstance(value, str) and (not value.strip() or len(value) > 256):
                raise ValueError("attributes 的字符串值必须非空且最长 256 个字符")
        return self


class IngestResponse(BaseModel):
    accepted: Literal[True] = True
    duplicate: bool
    event_id: UUID
    priority: Literal["critical", "high", "medium", "low"]
    task_id: UUID


class CareTaskStatus(StrEnum):
    NEW = "new"
    NOTIFIED = "notified"
    ACKNOWLEDGED = "acknowledged"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    FALSE_ALARM = "false_alarm"


ALLOWED_TASK_TRANSITIONS = {
    CareTaskStatus.NEW: {CareTaskStatus.ACKNOWLEDGED},
    CareTaskStatus.NOTIFIED: {CareTaskStatus.ACKNOWLEDGED},
    CareTaskStatus.ACKNOWLEDGED: {CareTaskStatus.IN_PROGRESS},
    CareTaskStatus.IN_PROGRESS: {CareTaskStatus.RESOLVED, CareTaskStatus.FALSE_ALARM},
}


class CareTaskView(BaseModel):
    task_id: UUID
    event_id: UUID
    source: str
    event_type: EventType
    title: str
    priority: Literal["critical", "high", "medium", "low"]
    status: CareTaskStatus
    occurred_at: AwareDatetime
    received_at: AwareDatetime
    created_at: AwareDatetime
    device_id: str
    resident_id: str | None
    zone: str
    confidence: float | None


class TaskStatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    status: CareTaskStatus
    operator_id: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.status in {CareTaskStatus.NEW, CareTaskStatus.NOTIFIED}:
            raise ValueError("护理员不能把任务改为 new 或 notified")
        if self.status in {CareTaskStatus.RESOLVED, CareTaskStatus.FALSE_ALARM} and not self.note:
            raise ValueError("完成或误报必须填写说明")
        return self


class ResidentProfileEvidence(BaseModel):
    resident_id: str
    communication_preferences: list[str]
    approved_care_notes: list[str]
    data_classification: Literal["synthetic", "real"]
    source: str
    reviewed_by: str
    reviewed_at: AwareDatetime


class ApprovedSopEvidence(BaseModel):
    sop_id: str
    event_type: EventType
    title: str
    version: str
    content: str
    source: str
    reviewed_by: str
    reviewed_at: AwareDatetime
    review_due_at: AwareDatetime


class CareObservationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    observation_id: UUID
    operator_id: str = Field(min_length=1, max_length=64)
    content: str = Field(min_length=1, max_length=1000)


class CareObservation(BaseModel):
    observation_id: UUID
    task_id: UUID
    operator_id: str
    content: str
    created_at: AwareDatetime


class CompanionMemoryPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    content: str | None = Field(default=None, min_length=1, max_length=512)
    category: Literal["address", "interest", "routine", "preference", "relationship", "event", "note", "emotion", "physical"] | None = None
    fact_key: str | None = Field(default=None, max_length=80)
    pinned: bool | None = None
    status: Literal["active", "archived"] | None = None
    expires_at: AwareDatetime | None = None
    event_at: AwareDatetime | None = None
    expected_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def no_null_fields(self) -> Self:
        for name in self.model_fields_set - {"expires_at", "event_at"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} 不能为 null")
        return self


class CompanionMemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    content: str = Field(min_length=1, max_length=512)
    category: Literal["address", "interest", "routine", "preference", "relationship", "event", "note", "emotion", "physical"] = "note"
    fact_key: str = Field(default="", max_length=80)
    pinned: bool = False
    expires_at: AwareDatetime | None = None
    event_at: AwareDatetime | None = None


class AgentTaskContext(BaseModel):
    current_task: CareTaskView
    recent_tasks: list[CareTaskView]
    resident_profile: ResidentProfileEvidence | None
    approved_sops: list[ApprovedSopEvidence]
    staff_observations: list[CareObservation]


class EventConflict(Exception):
    pass


class TaskNotFound(Exception):
    pass


class InvalidTaskTransition(Exception):
    pass


class ObservationNotAllowed(Exception):
    pass


class ObservationConflict(Exception):
    pass


CARE_TASK_SELECT = """
    SELECT
        t.task_id, t.event_id, t.source, t.title, t.priority, t.status, t.created_at,
        e.event_type, e.occurred_at, e.received_at, e.device_id, e.resident_id,
        e.zone, e.confidence
    FROM care_tasks AS t
    JOIN sensor_events AS e
      ON e.source = t.source AND e.event_id = t.event_id
"""


def connect_database(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def initialize_database(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect_database(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sensor_events (
                source TEXT NOT NULL,
                event_id TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                received_at TEXT NOT NULL,
                device_id TEXT NOT NULL,
                resident_id TEXT,
                zone TEXT NOT NULL,
                confidence REAL,
                priority TEXT NOT NULL,
                supersedes_id TEXT,
                task_id TEXT NOT NULL,
                PRIMARY KEY (source, event_id)
            );

            CREATE TABLE IF NOT EXISTS care_tasks (
                task_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                event_id TEXT NOT NULL,
                title TEXT NOT NULL,
                priority TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('new', 'notified', 'acknowledged', 'in_progress', 'resolved', 'false_alarm')
                ),
                created_at TEXT NOT NULL,
                UNIQUE (source, event_id),
                FOREIGN KEY (source, event_id) REFERENCES sensor_events(source, event_id)
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                source TEXT NOT NULL,
                event_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                details_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resident_profiles (
                resident_id TEXT PRIMARY KEY,
                communication_preferences_json TEXT NOT NULL,
                approved_care_notes_json TEXT NOT NULL,
                data_classification TEXT NOT NULL CHECK (
                    data_classification IN ('synthetic', 'real')
                ),
                source TEXT NOT NULL,
                reviewed_by TEXT NOT NULL,
                reviewed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approved_sops (
                sop_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                title TEXT NOT NULL,
                version TEXT NOT NULL,
                content TEXT NOT NULL,
                source TEXT NOT NULL,
                reviewed_by TEXT NOT NULL,
                reviewed_at TEXT NOT NULL,
                review_due_at TEXT NOT NULL,
                active INTEGER NOT NULL CHECK (active IN (0, 1)),
                PRIMARY KEY (sop_id, version)
            );

            CREATE TABLE IF NOT EXISTS care_observations (
                observation_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                operator_id TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES care_tasks(task_id)
            );
            """
        )
        sop_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(approved_sops)")
        }
        if "review_due_at" not in sop_columns:
            connection.execute(
                "ALTER TABLE approved_sops ADD COLUMN review_due_at TEXT"
            )
        connection.commit()


def care_task_from_row(row: sqlite3.Row) -> CareTaskView:
    return CareTaskView(
        task_id=row["task_id"],
        event_id=row["event_id"],
        source=row["source"],
        event_type=row["event_type"],
        title=row["title"],
        priority=row["priority"],
        status=row["status"],
        occurred_at=row["occurred_at"],
        received_at=row["received_at"],
        created_at=row["created_at"],
        device_id=row["device_id"],
        resident_id=row["resident_id"],
        zone=row["zone"],
        confidence=row["confidence"],
    )


def find_care_task(connection: sqlite3.Connection, task_id: UUID) -> sqlite3.Row | None:
    return connection.execute(
        CARE_TASK_SELECT + " WHERE t.task_id = ?",
        (str(task_id),),
    ).fetchone()


def list_care_tasks(
    db_path: Path,
    *,
    include_closed: bool = False,
    limit: int = 50,
) -> list[CareTaskView]:
    closed_filter = "" if include_closed else "WHERE t.status NOT IN ('resolved', 'false_alarm')"
    query = (
        CARE_TASK_SELECT
        + closed_filter
        + """
        ORDER BY
            CASE t.priority
                WHEN 'critical' THEN 0
                WHEN 'high' THEN 1
                WHEN 'medium' THEN 2
                ELSE 3
            END,
            datetime(e.occurred_at) ASC
        LIMIT ?
        """
    )
    with closing(connect_database(db_path)) as connection:
        rows = connection.execute(query, (limit,)).fetchall()
    return [care_task_from_row(row) for row in rows]


def change_care_task_status(
    db_path: Path,
    task_id: UUID,
    change: TaskStatusChange,
) -> CareTaskView:
    with closing(connect_database(db_path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            current_row = find_care_task(connection, task_id)
            if current_row is None:
                raise TaskNotFound

            current_status = CareTaskStatus(current_row["status"])
            if current_status == change.status:
                connection.commit()
                return care_task_from_row(current_row)

            if change.status not in ALLOWED_TASK_TRANSITIONS.get(current_status, set()):
                raise InvalidTaskTransition(
                    f"不允许从 {current_status.value} 跳转到 {change.status.value}"
                )

            changed_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                "UPDATE care_tasks SET status = ? WHERE task_id = ?",
                (change.status.value, str(task_id)),
            )
            connection.execute(
                """
                INSERT INTO audit_logs (
                    action, source, event_id, task_id, occurred_at, details_json
                ) VALUES ('care_task.status_changed', ?, ?, ?, ?, ?)
                """,
                (
                    current_row["source"],
                    current_row["event_id"],
                    str(task_id),
                    changed_at,
                    json.dumps(
                        {
                            "from_status": current_status.value,
                            "to_status": change.status.value,
                            "operator_id": change.operator_id,
                            "note": change.note,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            updated_row = find_care_task(connection, task_id)
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    if updated_row is None:  # pragma: no cover - 同一事务内不可能消失
        raise TaskNotFound
    return care_task_from_row(updated_row)


def add_care_observation(
    db_path: Path,
    task_id: UUID,
    observation: CareObservationInput,
) -> CareObservation:
    with closing(connect_database(db_path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            task_row = find_care_task(connection, task_id)
            if task_row is None:
                raise TaskNotFound

            existing = connection.execute(
                "SELECT * FROM care_observations WHERE observation_id = ?",
                (str(observation.observation_id),),
            ).fetchone()
            if existing is not None:
                if (
                    existing["task_id"] != str(task_id)
                    or existing["operator_id"] != observation.operator_id
                    or existing["content"] != observation.content
                ):
                    raise ObservationConflict("同一 observation_id 对应了不同反馈内容")
                connection.commit()
                return CareObservation.model_validate(dict(existing))

            if CareTaskStatus(task_row["status"]) not in {
                CareTaskStatus.ACKNOWLEDGED,
                CareTaskStatus.IN_PROGRESS,
            }:
                raise ObservationNotAllowed("只有已确认或处理中的任务可以添加现场反馈")

            created_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT INTO care_observations (
                    observation_id, task_id, operator_id, content, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(observation.observation_id),
                    str(task_id),
                    observation.operator_id,
                    observation.content,
                    created_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO audit_logs (
                    action, source, event_id, task_id, occurred_at, details_json
                ) VALUES ('care_task.observation_added', ?, ?, ?, ?, ?)
                """,
                (
                    task_row["source"],
                    task_row["event_id"],
                    str(task_id),
                    created_at,
                    json.dumps(
                        {
                            "observation_id": str(observation.observation_id),
                            "operator_id": observation.operator_id,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return CareObservation(
        observation_id=observation.observation_id,
        task_id=task_id,
        operator_id=observation.operator_id,
        content=observation.content,
        created_at=created_at,
    )


def get_agent_task_context(
    db_path: Path,
    task_id: UUID,
    *,
    recent_limit: int = 5,
) -> AgentTaskContext:
    with closing(connect_database(db_path)) as connection:
        current_row = find_care_task(connection, task_id)
        if current_row is None:
            raise TaskNotFound

        recent_rows: list[sqlite3.Row] = []
        resident_profile: ResidentProfileEvidence | None = None
        if current_row["resident_id"] is not None:
            recent_rows = connection.execute(
                CARE_TASK_SELECT
                + """
                WHERE e.resident_id = ? AND t.task_id <> ?
                ORDER BY datetime(e.occurred_at) DESC
                LIMIT ?
                """,
                (current_row["resident_id"], str(task_id), recent_limit),
            ).fetchall()
            profile_row = connection.execute(
                "SELECT * FROM resident_profiles WHERE resident_id = ?",
                (current_row["resident_id"],),
            ).fetchone()
            if profile_row is not None:
                resident_profile = ResidentProfileEvidence(
                    resident_id=profile_row["resident_id"],
                    communication_preferences=json.loads(
                        profile_row["communication_preferences_json"]
                    ),
                    approved_care_notes=json.loads(profile_row["approved_care_notes_json"]),
                    data_classification=profile_row["data_classification"],
                    source=profile_row["source"],
                    reviewed_by=profile_row["reviewed_by"],
                    reviewed_at=profile_row["reviewed_at"],
                )

        sop_rows = connection.execute(
            """
            SELECT sop_id, event_type, title, version, content, source, reviewed_by,
                   reviewed_at, review_due_at
            FROM approved_sops
            WHERE event_type = ?
              AND active = 1
              AND review_due_at IS NOT NULL
              AND datetime(review_due_at) >= datetime(?)
            ORDER BY datetime(reviewed_at) DESC
            LIMIT 5
            """,
            (current_row["event_type"], datetime.now(timezone.utc).isoformat()),
        ).fetchall()
        observation_rows = connection.execute(
            """
            SELECT observation_id, task_id, operator_id, content, created_at
            FROM (
                SELECT observation_id, task_id, operator_id, content, created_at
                FROM care_observations
                WHERE task_id = ?
                ORDER BY datetime(created_at) DESC
                LIMIT 20
            )
            ORDER BY datetime(created_at) ASC
            """,
            (str(task_id),),
        ).fetchall()

    return AgentTaskContext(
        current_task=care_task_from_row(current_row),
        recent_tasks=[care_task_from_row(row) for row in recent_rows],
        resident_profile=resident_profile,
        approved_sops=[ApprovedSopEvidence.model_validate(dict(row)) for row in sop_rows],
        staff_observations=[CareObservation.model_validate(dict(row)) for row in observation_rows],
    )


def allowed_agent_evidence(context: AgentTaskContext) -> set[str]:
    references = {
        f"task:{context.current_task.task_id}",
        f"event:{context.current_task.event_id}",
    }
    references.update(f"event:{task.event_id}" for task in context.recent_tasks)
    references.update(
        f"sop:{sop.sop_id}@{sop.version}" for sop in context.approved_sops
    )
    references.update(
        f"observation:{observation.observation_id}"
        for observation in context.staff_observations
    )
    if context.resident_profile is not None:
        references.add(f"profile:{context.resident_profile.resident_id}")
    return references


def build_fallback_agent_brief(context: AgentTaskContext) -> AgentCaseBrief:
    task = context.current_task
    evidence = [
        EvidenceReference(
            reference=f"event:{task.event_id}",
            supports="事件类型、发生时间、区域、设备和置信度",
        ),
        EvidenceReference(
            reference=f"task:{task.task_id}",
            supports="护理优先级和当前任务状态",
        ),
    ]
    checklist = []
    for sop in context.approved_sops:
        checklist.append(f"请人工查看《{sop.title}》{sop.version}。")
        evidence.append(
            EvidenceReference(
                reference=f"sop:{sop.sop_id}@{sop.version}",
                supports="存在与当前事件类型匹配的已审核资料",
            )
        )

    if context.resident_profile is not None:
        checklist.append(
            "已审核沟通偏好："
            + "；".join(context.resident_profile.communication_preferences)
        )
        evidence.append(
            EvidenceReference(
                reference=f"profile:{context.resident_profile.resident_id}",
                supports="经审核的沟通偏好",
            )
        )

    recent_observations = context.staff_observations[-5:]
    evidence.extend(
        EvidenceReference(
            reference=f"observation:{observation.observation_id}",
            supports="护理员提交的现场反馈",
        )
        for observation in recent_observations
    )

    limitations = ["模型未配置或不可用；当前仅展示确定性事件信息和证据目录。"]
    if not context.approved_sops:
        limitations.append("没有找到与当前事件类型匹配的已审核资料。")

    brief = AgentCaseBrief(
        generation_mode="fallback",
        event_summary=(
            f"{task.occurred_at.isoformat()}，区域 {task.zone} 收到 "
            f"{task.event_type.value} 结论，当前任务状态为 {task.status.value}；"
            f"上下文含 {len(context.staff_observations)} 条人工现场反馈。"
        ),
        priority_reason=(
            f"优先级 {task.priority} 来自事件类型的固定规则映射，模型无权修改。"
        ),
        suggested_checklist=checklist,
        questions_for_staff=(
            ["请护理员核对已提交的现场反馈是否完整，缺项请继续补充。"]
            if context.staff_observations
            else ["请护理员确认是否已到达现场，并通过任务接口记录处理状态。"]
        ),
        follow_up_drafts=[],
        evidence=evidence,
        limitations=limitations,
    )
    return validate_agent_reference_ids(brief, allowed_agent_evidence(context))


def ingest_event(db_path: Path, event: SensorEvent) -> IngestResponse:
    payload_json = json.dumps(
        event.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    priority = PRIORITY_BY_EVENT[event.event_type]

    # ponytail: SQLite 串行写适合当前单机原型；实测写入成为瓶颈后再换 PostgreSQL/队列。
    with closing(connect_database(db_path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT payload_hash, priority, task_id
                FROM sensor_events
                WHERE source = ? AND event_id = ?
                """,
                (event.source, str(event.event_id)),
            ).fetchone()

            if existing:
                if not secrets.compare_digest(existing["payload_hash"], payload_hash):
                    raise EventConflict("同一 source + event_id 对应了不同事件内容")
                connection.commit()
                return IngestResponse(
                    duplicate=True,
                    event_id=event.event_id,
                    priority=existing["priority"],
                    task_id=existing["task_id"],
                )

            task_id = uuid4()
            received_at = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT INTO sensor_events (
                    source, event_id, payload_hash, payload_json, event_type,
                    occurred_at, received_at, device_id, resident_id, zone,
                    confidence, priority, supersedes_id, task_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.source,
                    str(event.event_id),
                    payload_hash,
                    payload_json,
                    event.event_type.value,
                    event.occurred_at.isoformat(),
                    received_at,
                    event.device_id,
                    event.resident_id,
                    event.zone,
                    event.confidence,
                    priority,
                    str(event.supersedes_id) if event.supersedes_id else None,
                    str(task_id),
                ),
            )
            connection.execute(
                """
                INSERT INTO care_tasks (
                    task_id, source, event_id, title, priority, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'new', ?)
                """,
                (
                    str(task_id),
                    event.source,
                    str(event.event_id),
                    TITLE_BY_EVENT[event.event_type],
                    priority,
                    received_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO audit_logs (
                    action, source, event_id, task_id, occurred_at, details_json
                ) VALUES ('sensor_event.accepted', ?, ?, ?, ?, ?)
                """,
                (
                    event.source,
                    str(event.event_id),
                    str(task_id),
                    received_at,
                    json.dumps({"priority": priority}, ensure_ascii=False),
                ),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return IngestResponse(
        duplicate=False,
        event_id=event.event_id,
        priority=priority,
        task_id=task_id,
    )


def create_app(
    db_path: str | Path | None = None,
    sensor_token: str | None = None,
    operator_token: str | None = None,
    companion_token: str | None = None,
    companion_generator: Generator | QwenGenerator | Literal[False] | None = None,
    *,
    companion_memory_client: MemoryClient | Literal[False] | None = None,
    companion_memory_extractor=None,
    admin_token: str | None = None,
    digital_client=None,
) -> FastAPI:
    resolved_db_path = storage.resolve_database_path(db_path)
    resolved_sensor_token = (
        sensor_token if sensor_token is not None else os.getenv("HUNING_SENSOR_TOKEN", secrets.token_urlsafe(32))
    )
    resolved_operator_token = (
        operator_token
        if operator_token is not None
        else os.getenv("HUNING_OPERATOR_TOKEN", secrets.token_urlsafe(32))
    )
    resolved_companion_token = (
        companion_token
        if companion_token is not None
        else os.getenv("HUNING_COMPANION_TOKEN", secrets.token_urlsafe(32))
    )
    if not resolved_sensor_token:
        raise ValueError("HUNING_SENSOR_TOKEN 不能为空")
    if not resolved_operator_token:
        raise ValueError("HUNING_OPERATOR_TOKEN 不能为空")
    if not resolved_companion_token:
        raise ValueError("HUNING_COMPANION_TOKEN 不能为空")
    if len({resolved_sensor_token, resolved_operator_token, resolved_companion_token}) != 3:
        raise ValueError("传感器、护理端与陪伴端令牌必须互不相同")
    resolved_admin_token = admin_token if admin_token is not None else os.getenv("HUNING_ADMIN_TOKEN", "")
    if resolved_admin_token:
        if not 24 <= len(resolved_admin_token) <= 256 or any(not 33 <= ord(char) <= 126 for char in resolved_admin_token):
            raise ValueError("HUNING_ADMIN_TOKEN 必须为 24—256 个非空白 ASCII 字符，请使用随机生成的独立令牌")
        if resolved_admin_token in {resolved_sensor_token, resolved_operator_token, resolved_companion_token}:
            raise ValueError("管理员令牌必须与其他令牌不同")

    if companion_generator is False:
        resolved_companion_generator = None
    elif companion_generator is None:
        resolved_companion_generator = create_qwen_generator(
            PROJECT_ROOT / "docs" / "companion_prompt.md"
        )
    else:
        resolved_companion_generator = companion_generator

    # V0.5's argument remains accepted for callers, but cannot turn cloud mirroring
    # back on. Local memory is authoritative; existing Bailian data stays local.
    resolved_memory_extractor = (
        None if companion_memory_extractor is False else
        (create_memory_extractor() if companion_generator is None else None) if companion_memory_extractor is None else
        companion_memory_extractor
    )
    organizer = OrganizerWorker(resolved_db_path, resolved_memory_extractor if companion_memory_extractor is not False else False,
                               maintenance_callback=lambda: storage.maintenance(resolved_db_path))
    maintenance_error = None
    active_digital_client = digital_client if digital_client is not None else digital_help.client_from_environment()

    def require_operator_token(provided_token: str | None) -> None:
        if not secrets.compare_digest(
            (provided_token or "").encode("utf-8"), resolved_operator_token.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="护理端令牌缺失或错误",
            )

    def require_companion_token(provided_token: str | None, http_request: Request | None = None) -> None:
        if provided_token is None and local_request_allowed(http_request):
            return
        supplied = (provided_token or "").encode("utf-8")
        companion_match = secrets.compare_digest(supplied, resolved_companion_token.encode("utf-8"))
        admin_match = secrets.compare_digest(supplied, resolved_admin_token.encode("utf-8"))
        # Administrators may test this single synthetic companion, never sensor/operator APIs.
        if not (companion_match or (resolved_admin_token and admin_match)):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="陪伴端令牌缺失或错误",
            )

    def require_admin_token(provided_token: str | None, http_request: Request | None = None) -> None:
        if provided_token is None and local_request_allowed(http_request):
            return
        if not resolved_admin_token:
            raise HTTPException(status_code=503, detail="管理员功能尚未启用，请在服务端 .env 配置独立的 HUNING_ADMIN_TOKEN 并重启服务。")
        # Constant-time comparison follows FastAPI's documented credential check.
        # https://fastapi.tiangolo.com/advanced/security/http-basic-auth/#fix-it-with-secretscompare_digest
        if not secrets.compare_digest((provided_token or "").encode("utf-8"), resolved_admin_token.encode("utf-8")):
            raise HTTPException(status_code=401, detail="管理员令牌缺失或错误")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        nonlocal maintenance_error
        try:
            storage.initialize_storage(resolved_db_path, legacy_path=PROJECT_ROOT / "data" / "huning.db")
            initialize_database(resolved_db_path)
            initialize_companion_database(
                resolved_db_path, PROJECT_ROOT / "data" / "companion_knowledge.json"
            )
            storage.replay_revocations(resolved_db_path)
            with closing(connect_database(resolved_db_path)) as connection:
                # A previous single process cannot still own these turns.
                connection.execute("UPDATE companion_turns SET status = 'failed', reply = ?, "
                                   "generation_mode = 'fallback' WHERE status = 'pending'", (FALLBACK_REPLY,))
                initialize_extraction(connection)
                document_import.initialize_documents(connection)
                connection.commit()
            organizer.start()
        except (storage.StorageError, sqlite3.Error, OSError):
            maintenance_error = "storage_unavailable"
        try:
            yield
        finally:
            organizer.stop()
            if digital_client is None and active_digital_client is not None:
                active_digital_client.close()

    api = FastAPI(
        title="护宁智伴 Agent API",
        version=APP_VERSION,
        lifespan=lifespan,
    )

    @api.middleware("http")
    async def storage_guard(request, call_next):
        nonlocal maintenance_error
        protected_data = request.url.path.startswith("/api/") and request.url.path != "/api/v1/admin/status"
        if not maintenance_error and protected_data:
            current_storage = storage.get_storage_status(resolved_db_path)
            if not current_storage["healthy"]:
                # A normal ledger-first forget briefly has unapplied revocations.
                # Refuse this read, but don't latch a permanent fault after commit.
                return JSONResponse(status_code=503, content={"detail": "记忆正在安全更新或存储需要维护，请稍后再试。"})
        if maintenance_error and protected_data:
            return JSONResponse(status_code=503, content={"detail": "保存服务需要维护，暂未接收新内容。请联系项目维护人员。"})
        try:
            return await call_next(request)
        except (sqlite3.Error, storage.StorageError, OSError):
            maintenance_error = "storage_unavailable"
            return JSONResponse(status_code=503, content={"detail": "保存失败，请勿关闭当前输入；请联系项目维护人员检查存储。"})

    @api.middleware("http")
    async def companion_security_headers(request, call_next):
        response = await call_next(request)
        web_asset = request.url.path.startswith("/companion/static/")
        if web_asset or request.url.path in ("/admin", "/companion") or request.url.path.startswith(("/api/v1/admin/", "/api/v1/companion/")):
            response.headers["Cache-Control"] = "no-cache" if web_asset else "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'"
            )
        return response

    # Only public UI assets; never mount the repository, configuration or runtime database.
    # https://fastapi.tiangolo.com/tutorial/static-files/
    api.mount("/companion/static", StaticFiles(directory=PROJECT_ROOT / "app" / "web"), name="companion-web")

    @api.get("/health")
    def health() -> dict:
        current_storage = storage.get_storage_status(resolved_db_path)
        return {
            "status": "maintenance_required" if maintenance_error or not current_storage["healthy"] else "ok",
            "service": "huning-agent",
            "version": APP_VERSION,
            "companion_model": os.getenv("HUNING_LLM_MODEL", "qwen3.7-flash-2026-07-15"),
            "companion_generation": (
                "configured" if resolved_companion_generator else "fallback"
            ),
            "companion_memory": "local",
            "storage": current_storage,
        }

    @api.get("/companion", response_class=HTMLResponse, include_in_schema=False)
    def companion_page(http_request: Request) -> str:
        page = (PROJECT_ROOT / "app" / "companion_page.html").read_text(
            encoding="utf-8-sig"
        )
        if local_request_allowed(http_request, require_marker=False):
            page = page.replace("<body>", '<body data-local-access="true">', 1)
        return page

    @api.get("/", include_in_schema=False)
    def web_entry() -> Response:
        return Response(status_code=307, headers={"Location": "/admin"})

    @api.get("/admin", response_class=HTMLResponse, include_in_schema=False)
    def admin_page(http_request: Request) -> str:
        # The same components serve both layouts; page HTML contains no credentials/data.
        return companion_page(http_request).replace("<body", '<body data-workbench="true"', 1)

    @api.get("/api/v1/admin/status")
    def admin_status(http_request: Request, provided_token: Annotated[str | None, Header(alias="X-Admin-Token")] = None) -> dict:
        require_admin_token(provided_token, http_request)
        current_storage = storage.get_storage_status(resolved_db_path)
        memory = get_companion_memory_status(http_request, resolved_companion_token) if current_storage["healthy"] and not maintenance_error else {"available": False}
        return {
            "version": APP_VERSION, "mode": "synthetic", "admin_configured": True,
            "model": {"name": os.getenv("HUNING_LLM_MODEL", "qwen3.7-flash-2026-07-15"),
                      "generation": "configured" if resolved_companion_generator else "fallback"},
            "memory": memory, "storage": current_storage,
        }

    @api.get("/api/v1/admin/access")
    def admin_access(http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Admin-Token")] = None,
    ) -> dict:
        require_admin_token(provided_token, http_request)
        return {"authenticated": True}

    @api.get("/api/v1/admin/sessions/{session_id}/context")
    def admin_session_context(http_request: Request, session_id: UUID,
        provided_token: Annotated[str | None, Header(alias="X-Admin-Token")] = None,
    ) -> dict:
        require_admin_token(provided_token, http_request)
        try:
            return session_context(resolved_db_path, str(session_id))
        except CompanionSessionNotFound as exc:
            raise HTTPException(status_code=404, detail="陪伴会话不存在") from exc

    @api.post("/api/v1/admin/backup")
    def admin_backup(http_request: Request, provided_token: Annotated[str | None, Header(alias="X-Admin-Token")] = None) -> dict:
        require_admin_token(provided_token, http_request)
        result = storage.maintenance(resolved_db_path, force=True)
        if not result["healthy"]:
            raise HTTPException(status_code=503, detail="快照未通过校验，请查看存储状态；没有替换最后的有效快照。")
        return result

    @api.get(
        "/companion/assets/xiaoning-robot-avatar.png",
        response_class=FileResponse,
        include_in_schema=False,
    )
    def companion_robot_avatar() -> FileResponse:
        return FileResponse(
            PROJECT_ROOT / "app" / "assets" / "xiaoning-robot-avatar.png",
            media_type="image/png",
        )

    @api.post(
        "/api/v1/companion/sessions",
        response_model=CompanionSessionResponse,
    )
    def start_companion_session(
        http_request: Request,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> CompanionSessionResponse:
        require_companion_token(provided_token, http_request)
        return create_companion_session(resolved_db_path)

    @api.get(
        "/api/v1/companion/sessions",
        response_model=list[CompanionSessionListItem],
    )
    def get_companion_sessions(
        http_request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> list[CompanionSessionListItem]:
        require_companion_token(provided_token, http_request)
        return list_companion_sessions(resolved_db_path, limit=limit)

    @api.get(
        "/api/v1/companion/sessions/{session_id}/turns",
        response_model=list[CompanionHistoryTurn],
    )
    def get_companion_turns(
        http_request: Request,
        session_id: UUID,
        before: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> list[CompanionHistoryTurn]:
        require_companion_token(provided_token, http_request)
        try:
            return list_companion_turns(resolved_db_path, session_id, before=before, limit=limit)
        except CompanionSessionNotFound as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="陪伴会话不存在"
            ) from exc

    @api.get("/api/v1/companion/sessions/{session_id}/turns/page")
    def get_companion_turn_page(
        http_request: Request,
        session_id: UUID,
        before: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        try:
            return page_companion_turns(resolved_db_path, session_id, before=before, limit=limit)
        except CompanionSessionNotFound as exc:
            raise HTTPException(status_code=404, detail="陪伴会话不存在") from exc

    def wake_organizer(turn_id: UUID) -> None:
        nonlocal maintenance_error
        try:
            mark_turn_ready(resolved_db_path, str(turn_id))
        except (sqlite3.Error, OSError):
            maintenance_error = "storage_unavailable"
        organizer.wake()

    @api.post(
        "/api/v1/companion/sessions/{session_id}/turns",
        response_model=CompanionTurnResponse,
    )
    def add_companion_turn(
        http_request: Request,
        session_id: UUID,
        request: CompanionMessage,
        background_tasks: BackgroundTasks,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> CompanionTurnResponse:
        require_companion_token(provided_token, http_request)
        try:
            response = process_companion_turn(
                resolved_db_path,
                session_id,
                request,
                generator=resolved_companion_generator,
                digital_client=active_digital_client,
                fingerprint_key=resolved_companion_token,
            )
            if request.mode != "digital_help" and response.route != "safety":
                background_tasks.add_task(wake_organizer, request.turn_id)
            return response
        except CompanionSessionNotFound as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="陪伴会话不存在"
            ) from exc
        except (CompanionTurnConflict, CompanionTurnPending) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @api.post(
        "/api/v1/companion/sessions/{session_id}/turns/stream",
        response_class=StreamingResponse,
    )
    def add_companion_turn_stream(
        http_request: Request,
        session_id: UUID,
        request: CompanionMessage,
        background_tasks: BackgroundTasks,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> StreamingResponse:
        require_companion_token(provided_token, http_request)
        try:
            started = start_companion_turn(
                resolved_db_path,
                session_id,
                request,
                fingerprint_key=resolved_companion_token,
            )
        except CompanionSessionNotFound as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="陪伴会话不存在"
            ) from exc
        except (CompanionTurnConflict, CompanionTurnPending) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

        def event(name: str, payload: dict) -> str:
            return (
                f"event: {name}\n"
                f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
            )

        def finish_memory_work() -> None:
            try:
                fail_companion_turn(resolved_db_path, started)
            except CompanionSessionNotFound:
                pass  # Already completed, failed, or deleted; nothing to release.
            if request.mode != "digital_help" and started.route != "safety" and started.existing_response is None:
                wake_organizer(started.turn_id)

        background_tasks.add_task(finish_memory_work)

        # https://fastapi.tiangolo.com/advanced/custom-response/#streamingresponse
        def stream() -> Iterator[str]:
            completed = False
            parts: list[str] = []
            usage = None
            first_token_ms = None
            total_ms = None
            try:
                yield event("meta", {
                    "session_id": str(started.session_id), "turn_id": str(started.turn_id),
                    "route": started.route, "safety_code": started.safety_code,
                })
                if started.existing_response is not None:
                    completed = True
                    yield event("done", {"response": started.existing_response.model_dump(mode="json")})
                    yield event("end", {"ok": True})
                    return
                if started.route == "safety":
                    response = complete_companion_turn(
                        resolved_db_path,
                        started,
                        SAFETY_REPLIES[started.safety_code],
                        generation_mode="safety",
                    )
                    if response.reply:
                        yield event("delta", {"delta": response.reply})
                elif request.mode == "digital_help":
                    response = finish_digital_turn(resolved_db_path, started, active_digital_client)
                    if response.generation_mode == "fallback":
                        completed = True
                        yield event("error", {"message": response.reply, "response": response.model_dump(mode="json")})
                        yield event("end", {"ok": False})
                        return
                elif resolved_companion_generator is None:
                    response = complete_companion_turn(
                        resolved_db_path,
                        started,
                        FALLBACK_REPLY,
                        generation_mode="fallback",
                    )
                    yield event("delta", {"delta": response.reply})
                elif isinstance(resolved_companion_generator, QwenGenerator) or hasattr(
                    resolved_companion_generator, "stream"
                ):
                    prepared = resolved_companion_generator.prepare(started)
                    if not prepared.fits:
                        raise CompanionError("对话上下文超过模型预算")
                    for chunk in resolved_companion_generator.stream(prepared.messages):
                        if chunk.delta:
                            parts.append(chunk.delta)
                            yield event("delta", {"delta": chunk.delta})
                        if chunk.usage is not None:
                            usage = chunk.usage
                        if chunk.first_token_ms is not None:
                            first_token_ms = chunk.first_token_ms
                        if chunk.total_ms is not None:
                            total_ms = chunk.total_ms
                    response = complete_companion_turn(
                        resolved_db_path,
                        started,
                        "".join(parts),
                        usage=usage,
                        first_token_ms=first_token_ms,
                        total_ms=total_ms,
                        summary=prepared.summary,
                        summary_cursor=prepared.summary_cursor,
                    )
                else:
                    candidate = resolved_companion_generator(
                        started.message, started.legacy_history, started.cards
                    )
                    if candidate:
                        yield event("delta", {"delta": candidate})
                    response = complete_companion_turn(
                        resolved_db_path, started, candidate or FALLBACK_REPLY
                    )
                completed = True
                yield event(
                    "done", {"response": response.model_dump(mode="json")}
                )
                if request.mode != "digital_help" and response.route != "safety":
                    wake_organizer(started.turn_id)
                yield event("end", {"ok": True})
            except GeneratorExit:
                if not completed:
                    try:
                        fail_companion_turn(
                            resolved_db_path, started, usage=usage,
                            first_token_ms=first_token_ms, total_ms=total_ms,
                        )
                    except CompanionSessionNotFound:
                        pass
                raise
            except Exception:
                response = fail_companion_turn(
                    resolved_db_path,
                    started,
                    usage=usage,
                    first_token_ms=first_token_ms,
                    total_ms=total_ms,
                )
                yield event(
                    "error",
                    {
                        "message": FALLBACK_REPLY,
                        "response": response.model_dump(mode="json"),
                    },
                )
                yield event("end", {"ok": False})

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
            background=background_tasks,
        )

    def memory_error(exc: Exception) -> HTTPException:
        code = 404 if isinstance(exc, local_memory.MemoryNotFound) else 409
        if isinstance(exc, ValueError) and not isinstance(exc, (local_memory.MemoryConflict, local_memory.MemoryBlocked)):
            code = 422
        return HTTPException(status_code=code, detail=str(exc))

    def check_memory_text(text: str) -> None:
        if not is_safe_memory_text(text):
            raise HTTPException(status_code=422, detail="这段内容不适合保存为陪伴记忆")

    @api.get(
        "/api/v1/companion/memories",
    )
    def get_companion_memories(
        http_request: Request,
        status: Literal["active", "pending", "archived"] = "active",
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> list[dict]:
        require_companion_token(provided_token, http_request)
        return local_memory.list_memories(resolved_db_path, status=status)

    @api.post("/api/v1/companion/digital-cards")
    def local_digital_cards(http_request: Request, question: Annotated[str, Body(embed=True, min_length=1, max_length=1000)],
                            provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None):
        require_companion_token(provided_token, http_request)
        if not question.strip():
            raise HTTPException(422, "请先填写想查的生活问题。")
        text, sensitive = redact_sensitive_text(question)
        if detect_safety_code(text, sensitive):
            return []
        fields = {"card_id", "title", "content", "source_title", "source_org", "source_url", "limitations"}
        return [card.model_dump(include=fields) for card in search_digital_knowledge(resolved_db_path, text)]

    @api.get("/api/v1/companion/profile")
    def get_companion_profile(
        http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        return local_memory.get_profile(resolved_db_path)

    @api.get("/api/v1/companion/memory-status")
    def get_companion_memory_status(
        http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        extraction = get_extraction_status(resolved_db_path)
        return {**local_memory.get_status(resolved_db_path),
                **extraction, "extraction_mode": extraction["mode"], "mode": "local",
                "extraction_enabled": resolved_memory_extractor is not None,
                "storage": storage.get_storage_status(resolved_db_path)}

    @api.get("/api/v1/companion/memory-version")
    def get_memory_version(
        http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        return {"epoch": local_memory.get_epoch(resolved_db_path)}

    @api.post("/api/v1/companion/imports", status_code=202)
    async def upload_companion_document(
        http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
        filename: Annotated[str | None, Header(alias="X-File-Name")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        if not filename or len(filename) > 2048:
            raise HTTPException(status_code=422, detail="请选择要导入的文件。")
        try:
            filename = unquote(filename, errors="strict")
        except UnicodeError as exc:
            raise HTTPException(status_code=422, detail="文件名无效。") from exc
        data = bytearray()
        async for chunk in http_request.stream():
            if len(data) + len(chunk) > document_import.MAX_FILE_BYTES:
                raise HTTPException(status_code=413, detail="文件不能超过10MB。")
            data.extend(chunk)
        try:
            result = await run_in_threadpool(document_import.create_import, resolved_db_path, filename, bytes(data))
        except document_import.DocumentError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        organizer.wake()
        return result

    @api.get("/api/v1/companion/imports")
    def list_companion_imports(
        http_request: Request,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> list[dict]:
        require_companion_token(provided_token, http_request)
        return document_import.list_imports(resolved_db_path)

    @api.get("/api/v1/companion/imports/{document_id}")
    def get_companion_import(
        http_request: Request, document_id: UUID,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        try:
            return document_import.get_import(resolved_db_path, str(document_id))
        except document_import.DocumentError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    @api.post("/api/v1/companion/imports/{document_id}/retry")
    def retry_companion_import(
        http_request: Request, document_id: UUID,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        try:
            result = document_import.retry_import(resolved_db_path, str(document_id))
        except document_import.DocumentError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        organizer.wake()
        return result

    @api.post("/api/v1/companion/memories")
    def add_companion_memory(
        http_request: Request,
        request: CompanionMemoryCreate,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        check_memory_text(request.content)
        if request.fact_key:
            check_memory_text(request.fact_key)
        try:
            return local_memory.save_memory(resolved_db_path, **request.model_dump(mode="json"))
        except (ValueError, local_memory.MemoryConflict, local_memory.MemoryBlocked) as exc:
            raise memory_error(exc) from exc

    @api.get("/api/v1/companion/memories/{memory_id}/history")
    def get_companion_memory_history(
        http_request: Request,
        memory_id: str,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> list[dict]:
        require_companion_token(provided_token, http_request)
        try:
            return local_memory.memory_history(resolved_db_path, memory_id)
        except local_memory.MemoryNotFound as exc:
            raise memory_error(exc) from exc

    @api.get("/api/v1/companion/memories/{memory_id}")
    def get_companion_memory(
        http_request: Request,
        memory_id: str,
        provided_token: Annotated[str | None, Header(alias="X-Companion-Token")] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        try:
            return local_memory.get_memory(resolved_db_path, memory_id)
        except local_memory.MemoryNotFound as exc:
            raise memory_error(exc) from exc

    @api.patch(
        "/api/v1/companion/memories/{memory_id}",
    )
    def patch_companion_memory(
        http_request: Request,
        memory_id: str,
        request: CompanionMemoryPatch,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> dict:
        require_companion_token(provided_token, http_request)
        if request.expected_version is None:
            raise HTTPException(status_code=422, detail="请带上记忆版本号再修改")
        values = request.model_dump(mode="json", exclude_unset=True)
        if "content" in values and values["content"] is not None:
            check_memory_text(values["content"])
        if values.get("fact_key"):
            check_memory_text(values["fact_key"])
        try:
            current = local_memory.get_memory(resolved_db_path, memory_id)
            options = {key: current[key] for key in
                       ("content", "category", "fact_key", "pinned", "status", "expires_at",
                        "evidence", "source_turn_id", "event_at")}
            options.update(values)
            return local_memory.save_memory(resolved_db_path, memory_id=memory_id, **options)
        except (ValueError, local_memory.MemoryNotFound, local_memory.MemoryConflict,
                local_memory.MemoryBlocked) as exc:
            raise memory_error(exc) from exc

    @api.delete(
        "/api/v1/companion/memories/{memory_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def remove_companion_memory(
        http_request: Request,
        memory_id: str,
        expected_version: int | None = Query(default=None, ge=1),
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> Response:
        require_companion_token(provided_token, http_request)
        if expected_version is None:
            raise HTTPException(status_code=422, detail="请带上记忆版本号再删除")
        try:
            local_memory.delete_memory(resolved_db_path, memory_id, expected_version=expected_version)
        except (local_memory.MemoryNotFound, local_memory.MemoryConflict) as exc:
            raise memory_error(exc) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @api.delete(
        "/api/v1/companion/memories",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def clear_companion_memories(
        http_request: Request,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> Response:
        require_companion_token(provided_token, http_request)
        local_memory.clear_memories(resolved_db_path)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @api.delete(
        "/api/v1/companion/sessions/{session_id}",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    def remove_companion_session(
        http_request: Request,
        session_id: UUID,
        provided_token: Annotated[
            str | None, Header(alias="X-Companion-Token")
        ] = None,
    ) -> Response:
        require_companion_token(provided_token, http_request)
        try:
            delete_companion_session(resolved_db_path, session_id)
        except CompanionSessionNotFound as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="陪伴会话不存在"
            ) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @api.post("/api/v1/sensor-events", response_model=IngestResponse)
    def receive_sensor_event(
        event: SensorEvent,
        provided_token: Annotated[str | None, Header(alias="X-Sensor-Token")] = None,
    ) -> IngestResponse:
        if not secrets.compare_digest(
            (provided_token or "").encode("utf-8"), resolved_sensor_token.encode("utf-8")
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="传感器令牌缺失或错误",
            )
        try:
            return ingest_event(resolved_db_path, event)
        except EventConflict as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @api.get("/api/v1/care-tasks", response_model=list[CareTaskView])
    def get_care_tasks(
        include_closed: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        provided_token: Annotated[str | None, Header(alias="X-Operator-Token")] = None,
    ) -> list[CareTaskView]:
        require_operator_token(provided_token)
        return list_care_tasks(resolved_db_path, include_closed=include_closed, limit=limit)

    @api.get("/api/v1/care-tasks/{task_id}/agent-context", response_model=AgentTaskContext)
    def get_task_agent_context(
        task_id: UUID,
        recent_limit: Annotated[int, Query(ge=1, le=20)] = 5,
        provided_token: Annotated[str | None, Header(alias="X-Operator-Token")] = None,
    ) -> AgentTaskContext:
        require_operator_token(provided_token)
        try:
            return get_agent_task_context(
                resolved_db_path,
                task_id,
                recent_limit=recent_limit,
            )
        except TaskNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="护理任务不存在") from exc

    @api.post("/api/v1/care-tasks/{task_id}/observations", response_model=CareObservation)
    def create_care_observation(
        task_id: UUID,
        observation: CareObservationInput,
        provided_token: Annotated[str | None, Header(alias="X-Operator-Token")] = None,
    ) -> CareObservation:
        require_operator_token(provided_token)
        try:
            return add_care_observation(resolved_db_path, task_id, observation)
        except TaskNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="护理任务不存在") from exc
        except (ObservationNotAllowed, ObservationConflict) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @api.get("/api/v1/care-tasks/{task_id}/agent-brief", response_model=AgentCaseBrief)
    def get_task_agent_brief(
        task_id: UUID,
        provided_token: Annotated[str | None, Header(alias="X-Operator-Token")] = None,
    ) -> AgentCaseBrief:
        require_operator_token(provided_token)
        try:
            context = get_agent_task_context(resolved_db_path, task_id)
        except TaskNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="护理任务不存在") from exc
        return build_fallback_agent_brief(context)

    @api.patch("/api/v1/care-tasks/{task_id}/status", response_model=CareTaskView)
    def update_care_task_status(
        task_id: UUID,
        change: TaskStatusChange,
        provided_token: Annotated[str | None, Header(alias="X-Operator-Token")] = None,
    ) -> CareTaskView:
        require_operator_token(provided_token)
        try:
            return change_care_task_status(resolved_db_path, task_id, change)
        except TaskNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="护理任务不存在") from exc
        except InvalidTaskTransition as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return api


app = create_app()
