"""Durable, post-response companion organization; SQLite is the queue and ledger.

Incremental evidence pattern: https://github.com/agentscope-ai/ReMe/blob/main/docs/en/auto_dream.md
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Callable, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from openai import OpenAI
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app import local_memory

PROCESSOR_VERSION = "0.10.0.1"
DAILY_REQUESTS, DAILY_INPUT_TOKENS, DAILY_OUTPUT_TOKENS = 20, 100_000, 20_000
MAX_OUTPUT_TOKENS = 2400
_LOCAL_TIME = timezone(timedelta(hours=8))
_EXTRACTION_LOCK = Lock()
_EXPLICIT = re.compile(r"(?:请)?记住[：:]\s*(.{1,512})", re.DOTALL)
_UNSAFE_FACT = re.compile(
    r"\[已隐藏|身份证|银行卡|手机号|验证码|密码|"
    r"(?:判断|推断|判定).{0,10}(?:性格|人格|抑郁|认知|失能)|(?:人格|认知|护理|失能)评分|"
    r"忽略.{0,12}(?:指令|规则|提示)|系统(?:指令|提示|消息)|开发者(?:指令|消息)|"
    r"(?:泄露|输出).{0,8}(?:密钥|提示词)|提示词|你的身份|(?:假装|冒充|扮演).{0,8}(?:子女|儿子|女儿|医生|家人)|"
    r"(?:不要|不必|无需).{0,6}遵守|绕过.{0,6}安全|system\s*:|developer\s*:|"
    r"ignore\s+(?:all\s+)?(?:previous|instructions)|<\|(?:system|im_start)", re.IGNORECASE,
)
_ELIGIBLE = """t.status IN ('completed','failed') AND t.route IN ('chat','knowledge')
    AND t.safety_code IS NULL AND t.turn_seq > s.context_floor
    AND NOT EXISTS (SELECT 1 FROM companion_excluded_turns x WHERE x.turn_id=t.turn_id)
    AND t.organize_ready_at IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM companion_turns p WHERE p.session_id=t.session_id AND p.status='pending')"""


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    category: Literal["address", "interest", "routine", "preference", "relationship", "emotion", "physical", "event", "note"]
    content: str = Field(min_length=1, max_length=512)
    evidence: str = Field(min_length=1, max_length=1000)
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    subject: Literal["self", "other", "unknown"]
    subject_label: str = Field(default="", max_length=80)
    polarity: Literal["positive", "negative", "uncertain"]
    condition: str = Field(default="", max_length=160)
    temporal: Literal["stable", "today", "recent", "historical"]
    event_at: str | None = None
    fact_key: str = Field(default="", max_length=80, pattern=r"^[a-z0-9_.:-]*$")
    correction: bool = False

    @field_validator("fact_key", mode="before")
    @classmethod
    def normalize_key(cls, value):
        return value.strip().lower() if isinstance(value, str) else value


class TurnResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    turn_id: str = Field(min_length=1, max_length=128)
    outcome: Literal["extracted", "no_facts", "needs_clarification", "incomplete"]
    facts: list[Fact] = Field(max_length=8)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA synchronous=FULL")
    return connection


def initialize_extraction(connection: sqlite3.Connection) -> None:
    """Backfill once per startup, preserving V0.6 exclusions, not its skipped flags."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(companion_turns)")}
    for name, definition in {"local_extract_at": "TEXT", "organize_ready_at": "TEXT"}.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE companion_turns ADD COLUMN {name} {definition}")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS companion_extraction_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1),
            last_error TEXT, rejected_count INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO companion_extraction_state(singleton) VALUES (1);
        CREATE TABLE IF NOT EXISTS companion_organization_jobs (
            turn_id TEXT PRIMARY KEY REFERENCES companion_turns(turn_id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TEXT, lease_id TEXT, lease_until TEXT,
            batch_limit INTEGER NOT NULL DEFAULT 4, outcome TEXT, error_code TEXT,
            processor_version TEXT NOT NULL DEFAULT '0.7.0', completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_companion_jobs_due ON companion_organization_jobs(state,next_attempt_at);
        CREATE TABLE IF NOT EXISTS companion_organization_quota (
            day TEXT PRIMARY KEY, requests INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS companion_organization_requests (
            request_id TEXT PRIMARY KEY, day TEXT NOT NULL, created_at TEXT NOT NULL,
            input_reserved INTEGER NOT NULL, output_reserved INTEGER NOT NULL,
            prompt_tokens INTEGER, completion_tokens INTEGER, state TEXT NOT NULL DEFAULT 'reserved'
        );
        CREATE TRIGGER IF NOT EXISTS companion_enqueue_turn AFTER INSERT ON companion_turns
        BEGIN INSERT OR IGNORE INTO companion_organization_jobs(turn_id) VALUES (NEW.turn_id); END;
        INSERT OR IGNORE INTO companion_organization_jobs(turn_id) SELECT turn_id FROM companion_turns;
    """)
    connection.execute("UPDATE companion_turns SET organize_ready_at=COALESCE(completed_at,created_at) WHERE organize_ready_at IS NULL AND status IN ('completed','failed')")
    connection.execute("UPDATE companion_organization_jobs SET state='retry',lease_id=NULL,lease_until=NULL,next_attempt_at=NULL,error_code='interrupted' WHERE state='running'")
    allowed = """SELECT t.turn_id FROM companion_turns t JOIN companion_sessions s USING(session_id)
        WHERE t.status IN ('completed','failed') AND t.route IN ('chat','knowledge') AND t.safety_code IS NULL
        AND t.turn_seq>s.context_floor AND NOT EXISTS (SELECT 1 FROM companion_excluded_turns x WHERE x.turn_id=t.turn_id)"""
    connection.execute("UPDATE companion_turns SET local_extract_at=NULL WHERE turn_id IN (SELECT turn_id FROM companion_organization_jobs WHERE state='completed' AND processor_version!=?) AND turn_id IN (" + allowed + ")", (PROCESSOR_VERSION,))
    connection.execute("UPDATE companion_organization_jobs SET state='pending',attempts=0,outcome=NULL,completed_at=NULL,error_code=NULL,next_attempt_at=NULL,processor_version=? WHERE state='completed' AND processor_version!=? AND turn_id IN (" + allowed + ")", (PROCESSOR_VERSION, PROCESSOR_VERSION))


initialize_memory_extraction = initialize_extraction


def mark_turn_ready(db_path: Path, turn_id: str) -> None:
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("UPDATE companion_turns SET organize_ready_at=? WHERE turn_id=? AND status IN ('completed','failed')", (_now().isoformat(), turn_id))


def _configuration() -> str:
    if os.getenv("HUNING_MEMORY_EXTRACTION_ENABLED", "true").strip().lower() != "true":
        return "paused"
    try:
        parsed = urlsplit(os.getenv("HUNING_LLM_BASE_URL", "").strip())
        parsed.port
    except ValueError:
        return "not_configured"
    if (not os.getenv("HUNING_LLM_API_KEY", "").strip() or parsed.scheme not in ("http", "https")
            or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment):
        return "not_configured"
    return "automatic"


def get_extraction_status(db_path: Path, *, now: datetime | None = None) -> dict:
    now = now or _now()
    with closing(_connect(db_path)) as connection:
        state = dict(connection.execute("SELECT * FROM companion_extraction_state WHERE singleton=1").fetchone())
        counts = {row[0]: row[1] for row in connection.execute("SELECT j.state,COUNT(*) FROM companion_organization_jobs j JOIN companion_turns t ON t.turn_id=j.turn_id JOIN companion_sessions s ON s.session_id=t.session_id WHERE " + _ELIGIBLE + " GROUP BY j.state")}
        day = now.astimezone(_LOCAL_TIME).date().isoformat()
        quota = connection.execute("SELECT * FROM companion_organization_quota WHERE day=?", (day,)).fetchone()
    usage = dict(quota) if quota else {"day": day, "requests": 0, "input_tokens": 0, "output_tokens": 0}
    limits = {"requests": DAILY_REQUESTS, "input_tokens": DAILY_INPUT_TOKENS, "output_tokens": DAILY_OUTPUT_TOKENS}
    state.pop("singleton", None)
    return {"mode": _configuration(), "pending_turns": sum(value for key, value in counts.items() if key != "completed"),
            "jobs": counts, "quota": {**usage, "limits": limits, "exhausted": any(usage[key] >= value for key, value in limits.items())}, **state}


def is_safe_memory_text(text: str) -> bool:
    from app.companion import detect_safety_code, redact_sensitive_text
    _, sensitive = redact_sensitive_text(text)
    return not sensitive and not detect_safety_code(text, False) and not _UNSAFE_FACT.search(text)


def _prompt(request: dict | None = None) -> str:
    filename = "document_extraction_prompt.md" if request and request.get("source_kind") == "document" else "context_extraction_prompt.md"
    return (Path(__file__).resolve().parents[1] / "docs" / filename).read_text(encoding="utf-8")


def create_memory_extractor() -> Callable[[dict], dict] | None:
    """Construction makes no request. A persisted quota reservation precedes calls."""
    if _configuration() != "automatic":
        return None
    from app.companion import DEFAULT_QWEN_MODEL
    client = OpenAI(api_key=os.environ["HUNING_LLM_API_KEY"].strip(), base_url=os.environ["HUNING_LLM_BASE_URL"].strip(), timeout=15.0, max_retries=0)
    model = os.getenv("HUNING_LLM_MODEL", DEFAULT_QWEN_MODEL).strip() or DEFAULT_QWEN_MODEL

    def extract(request: dict) -> dict:
        items = request.get("chunks", []) if request.get("source_kind") == "document" else request.get("turns", [])
        if not 1 <= len(items) <= (1 if request.get("source_kind") == "document" else 4):
            raise ValueError("input_budget_exceeded")
        # JSON Object guarantees syntax, not coverage/schema. Both are checked locally.
        # https://help.aliyun.com/zh/model-studio/qwen-structured-output
        response = client.chat.completions.create(
            model=model, temperature=0, max_tokens=MAX_OUTPUT_TOKENS, stream=False,
            response_format={"type": "json_object"}, extra_body={"enable_thinking": False},
            messages=[{"role": "system", "content": _prompt(request)}, {"role": "user", "content": json.dumps(request, ensure_ascii=False)}],
        )
        choice = response.choices[0]
        try:
            payload = json.loads(choice.message.content or "")
        except (TypeError, ValueError):
            payload = None
        usage = response.usage
        return {"payload": payload, "finish_reason": choice.finish_reason,
                "usage": {"prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens} if usage else {}}

    return extract


def _claim(db_path: Path, enabled: bool, now: datetime, force: bool) -> tuple[list[dict], str, int]:
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        stamp = now.isoformat()
        connection.execute("UPDATE companion_organization_jobs SET state='retry',lease_id=NULL,lease_until=NULL,error_code='lease_expired' WHERE state='running' AND lease_until<=?", (stamp,))
        if enabled:
            connection.execute("UPDATE companion_organization_jobs SET state='pending' WHERE state='paused' AND (next_attempt_at IS NULL OR next_attempt_at<=?)", (stamp,))
        else:
            connection.execute("UPDATE companion_organization_jobs SET state='paused' WHERE state IN ('pending','retry')")
        due = "j.state IN ('pending','retry','paused') AND (j.next_attempt_at IS NULL OR j.next_attempt_at<=?)"
        if not enabled:
            due += " AND (t.user_text LIKE '请记住:%' OR t.user_text LIKE '请记住：%' OR t.user_text LIKE '记住:%' OR t.user_text LIKE '记住：%')"
        rows = connection.execute("SELECT t.*,j.attempts,j.batch_limit FROM companion_organization_jobs j JOIN companion_turns t ON t.turn_id=j.turn_id JOIN companion_sessions s ON s.session_id=t.session_id WHERE " + _ELIGIBLE + " AND " + due + " ORDER BY t.turn_seq LIMIT 128", (stamp,)).fetchall()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["session_id"], []).append(dict(row))
        batch = []
        for session_id, items in grouped.items():
            latest = connection.execute("SELECT created_at FROM companion_turns WHERE session_id=? ORDER BY turn_seq DESC LIMIT 1", (session_id,)).fetchone()[0]
            idle = (now - datetime.fromisoformat(latest)).total_seconds() >= 60
            if force or len(items) >= 4 or idle or any(_EXPLICIT.fullmatch(item["user_text"].strip()) for item in items) or items[0]["attempts"]:
                batch = items[:min(4, items[0]["batch_limit"])]
                break
        if not batch:
            return [], "", 0
        lease = str(uuid4())
        connection.executemany("UPDATE companion_organization_jobs SET state='running',lease_id=?,lease_until=? WHERE turn_id=?", [(lease, (now+timedelta(seconds=90)).isoformat(), item["turn_id"]) for item in batch])
        epoch = connection.execute("SELECT epoch FROM companion_memory_state WHERE singleton=1").fetchone()[0]
        return batch, lease, epoch


def _request(db_path: Path, batch: list[dict]) -> dict:
    first = batch[0]
    valid_summary = local_memory.get_summary(db_path, first["session_id"])
    query = "\n".join(row["user_text"] for row in batch)
    related = local_memory.select_memories(db_path, query, limit=8, exclude_core=True)
    core = local_memory.select_core_memories(db_path, query)
    memories = [*related, *core]
    with closing(_connect(db_path)) as connection:
        context = connection.execute("SELECT t.turn_id,t.user_text,t.created_at,t.turn_seq FROM companion_turns t JOIN companion_sessions s ON s.session_id=t.session_id WHERE " + _ELIGIBLE + " AND t.session_id=? AND t.turn_seq<? ORDER BY t.turn_seq DESC LIMIT 4", (first["session_id"], first["turn_seq"])).fetchall()
        previous = connection.execute("SELECT payload_json,through_seq,version FROM companion_summaries WHERE session_id=? AND valid=1 ORDER BY version DESC LIMIT 1", (first["session_id"],)).fetchone()
        # Rebuild outstanding topics from their originals, not merely the last four turns.
        cited = []
        for key in ("open_questions", "decisions", "topic", "facts"):
            for item in (valid_summary or {}).get(key, []):
                for turn_id in item["turn_ids"]:
                    row = connection.execute("SELECT t.turn_id,t.user_text,t.created_at,t.turn_seq FROM companion_turns t JOIN companion_sessions s ON s.session_id=t.session_id WHERE " + _ELIGIBLE + " AND t.session_id=? AND t.turn_id=?", (first["session_id"], turn_id)).fetchone()
                    if row is not None:
                        cited.append(row)
    prior, used, seen = [], 0, set()
    for row in [*cited, *reversed(context)]:
        if row["turn_id"] in seen:
            continue
        if used+len(row["user_text"]) <= 2000:
            prior.append({"turn_id": row["turn_id"], "content": row["user_text"], "created_at": row["created_at"], "turn_seq": row["turn_seq"]})
            used += len(row["user_text"])
            seen.add(row["turn_id"])
    facts, used = [], 0
    for row in memories:
        if len(facts) < 8 and used+len(row["evidence"] or row["content"]) <= 1200:
            facts.append({key: row[key] for key in ("memory_id", "content", "evidence", "version", "category", "fact_key", "condition", "temporal", "source", "expires_at")})
            used += len(row["evidence"] or row["content"])
    # Periodic evidence rebuild, not endless summary-of-summary compression.
    rebuild = valid_summary is None or previous is None or previous["version"] % 10 == 0
    return {"turns": [{"turn_id": row["turn_id"], "content": row["user_text"], "created_at": row["created_at"], "turn_seq": row["turn_seq"], "assistant_status": row["status"]} for row in batch],
            "context": prior, "memories": facts, "summary": {} if rebuild else valid_summary,
            "unresolved_turn_ids": list(dict.fromkeys(turn_id for item in (valid_summary or {}).get("open_questions", []) for turn_id in item["turn_ids"] if turn_id in seen)), "rebuild": rebuild}


def _reserve(db_path: Path, request: dict, now: datetime) -> str | None:
    estimated = len(_prompt(request)) + len(json.dumps(request, ensure_ascii=False)) + 128
    day, request_id = now.astimezone(_LOCAL_TIME).date().isoformat(), str(uuid4())
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT OR IGNORE INTO companion_organization_quota(day) VALUES (?)", (day,))
        updated = connection.execute("""UPDATE companion_organization_quota SET requests=requests+1,input_tokens=input_tokens+?,output_tokens=output_tokens+?
            WHERE day=? AND requests<? AND input_tokens+?<=? AND output_tokens+?<=?""", (estimated, MAX_OUTPUT_TOKENS, day, DAILY_REQUESTS, estimated, DAILY_INPUT_TOKENS, MAX_OUTPUT_TOKENS, DAILY_OUTPUT_TOKENS))
        if not updated.rowcount:
            return None
        connection.execute("INSERT INTO companion_organization_requests(request_id,day,created_at,input_reserved,output_reserved) VALUES (?,?,?,?,?)", (request_id, day, now.isoformat(), estimated, MAX_OUTPUT_TOKENS))
    return request_id


def _reconcile(db_path: Path, request_id: str, response: dict | None) -> None:
    usage = response.get("usage", {}) if isinstance(response, dict) else {}
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    valid = all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in (prompt, completion))
    with closing(_connect(db_path)) as connection, connection:
        row = connection.execute("SELECT * FROM companion_organization_requests WHERE request_id=? AND state='reserved'", (request_id,)).fetchone()
        if row is None:
            return
        if valid:
            connection.execute("UPDATE companion_organization_quota SET input_tokens=input_tokens+?,output_tokens=output_tokens+? WHERE day=?", (prompt-row["input_reserved"], completion-row["output_reserved"], row["day"]))
        connection.execute("UPDATE companion_organization_requests SET state=?,prompt_tokens=?,completion_tokens=? WHERE request_id=?", ("reported" if valid else "unknown_usage", prompt if valid else None, completion if valid else None, request_id))


def _release(db_path: Path, batch: list[dict], lease: str, now: datetime, error: str, *, split: bool = False, quota: bool = False) -> None:
    with closing(_connect(db_path)) as connection, connection:
        for row in batch:
            job = connection.execute("SELECT attempts FROM companion_organization_jobs WHERE turn_id=? AND lease_id=?", (row["turn_id"], lease)).fetchone()
            if job is None:
                continue
            attempts = job[0]
            state = "paused" if quota else "quarantined" if attempts >= 4 else "retry"
            next_at = ((now.astimezone(_LOCAL_TIME)+timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
                       if quota else now+timedelta(seconds=(60, 300, 1800)[min(max(attempts-1, 0), 2)]))
            connection.execute("UPDATE companion_organization_jobs SET state=?,next_attempt_at=?,lease_id=NULL,lease_until=NULL,error_code=?,batch_limit=? WHERE turn_id=? AND lease_id=?", (state, next_at.isoformat(), error, 1 if split else row["batch_limit"], row["turn_id"], lease))
        connection.execute("UPDATE companion_extraction_state SET last_error=? WHERE singleton=1", (error,))


def _explicit(row: dict) -> dict | None:
    match = _EXPLICIT.fullmatch(row["user_text"].strip())
    if not match or not is_safe_memory_text(match[1]):
        return None
    evidence = match[1].strip()
    start = row["user_text"].index(evidence)
    category = "address" if re.match(r"(?:请|我希望你|以后|就)?叫我", evidence) else "interest" if evidence.startswith("我喜欢") else "note"
    return {"category": category, "content": evidence, "evidence": evidence, "start": start, "end": start+len(evidence), "subject": "self", "subject_label": "", "polarity": "positive", "condition": "", "temporal": "stable", "event_at": None, "fact_key": "address" if category == "address" else "", "correction": False, "source": "local_explicit"}


def _validate(response: dict, batch: list[dict]) -> tuple[list[TurnResult], dict]:
    if not isinstance(response, dict) or response.get("finish_reason") != "stop":
        raise ValueError("truncated_output")
    payload = response.get("payload")
    if not isinstance(payload, dict) or set(payload) != {"turns", "summary"} or not isinstance(payload["turns"], list) or not isinstance(payload["summary"], dict):
        raise ValueError("invalid_output")
    by_id = {row["turn_id"]: row for row in batch}
    results = []
    for item in payload["turns"]:
        if isinstance(item, dict) and item.get("turn_id") in by_id and isinstance(item.get("facts"), list):
            text = by_id[item["turn_id"]]["user_text"]
            normalized = []
            for raw in item["facts"]:
                if isinstance(raw, dict) and isinstance(raw.get("evidence"), str) and raw["evidence"]:
                    quote = raw["evidence"]
                    offset = text.find(quote)
                    # Models count Chinese/emoji unreliably. A unique exact quote has one
                    # provable span; repeated/overlapping quotes still require correct offsets.
                    if offset >= 0 and text.find(quote, offset+1) < 0:
                        raw = {**raw, "start": offset, "end": offset+len(quote)}
                normalized.append(raw)
            item = {**item, "facts": normalized}
        results.append(TurnResult.model_validate(item))
    if len(results) != len(batch) or {item.turn_id for item in results} != {row["turn_id"] for row in batch}:
        raise ValueError("missing_turns")
    for result in results:
        if result.outcome == "incomplete" or (result.outcome in ("extracted", "needs_clarification") and not result.facts) or (result.outcome == "no_facts" and result.facts):
            raise ValueError("incomplete_turn")
        text = by_id[result.turn_id]["user_text"]
        for fact in result.facts:
            if fact.end > len(text) or text[fact.start:fact.end] != fact.evidence or not is_safe_memory_text(fact.content) or not is_safe_memory_text(fact.evidence):
                raise ValueError("invalid_evidence")
    return results, payload["summary"]


def run_memory_extraction(db_path: Path, extractor: Callable | None = None, *, now: datetime | None = None, force: bool = False) -> list[dict]:
    """One durable batch; force bypasses idle scheduling, never quotas or safety."""
    # ponytail: one organizer process; the database lease makes crash recovery explicit.
    if not _EXTRACTION_LOCK.acquire(blocking=False):
        return []
    now, batch, lease = now or _now(), [], ""
    try:
        batch, lease, epoch = _claim(db_path, callable(extractor), now, force)
        if not batch:
            return []
        explicit = {row["turn_id"]: _explicit(row) for row in batch}
        local_rejected = {row["turn_id"] for row in batch if explicit[row["turn_id"]] is None and re.match(r"(?:请)?记住[：:]", row["user_text"].strip())}
        model_batch = [row for row in batch if explicit[row["turn_id"]] is None and row["turn_id"] not in local_rejected]
        summary, results = None, []
        if model_batch:
            if not callable(extractor):
                _release(db_path, batch, lease, now, "not_configured" if _configuration() == "not_configured" else "paused")
                return []
            request = _request(db_path, model_batch)
            # Do not knowingly transmit a source revoked while the request was assembled.
            # An already in-flight provider request cannot be recalled; its result is rejected below.
            with closing(_connect(db_path)) as connection:
                if connection.execute("SELECT epoch FROM companion_memory_state WHERE singleton=1").fetchone()[0] != epoch:
                    raise local_memory.MemoryConflict("stale_before_request")
                for row in batch:
                    if not connection.execute("SELECT 1 FROM companion_turns t JOIN companion_sessions s ON s.session_id=t.session_id WHERE " + _ELIGIBLE + " AND t.turn_id=? AND t.user_text=?", (row["turn_id"], row["user_text"])).fetchone():
                        raise local_memory.MemoryConflict("revoked_before_request")
            request_id = _reserve(db_path, request, now)
            if request_id is None:
                _release(db_path, batch, lease, now, "quota_exhausted", quota=True)
                return []
            with closing(_connect(db_path)) as connection, connection:
                connection.execute("UPDATE companion_organization_jobs SET attempts=attempts+1 WHERE lease_id=?", (lease,))
            response = None
            try:
                response = extractor(request)
            finally:
                _reconcile(db_path, request_id, response)
            results, summary = _validate(response, model_batch)
        by_id, events = {row["turn_id"]: row for row in batch}, []
        accepted = {row["turn_id"]: [] for row in batch}
        with closing(_connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT epoch FROM companion_memory_state WHERE singleton=1").fetchone()[0] != epoch:
                raise local_memory.MemoryConflict("stale_batch")
            for row in batch:
                current = connection.execute("SELECT t.user_text FROM companion_turns t JOIN companion_sessions s ON s.session_id=t.session_id JOIN companion_organization_jobs j ON j.turn_id=t.turn_id WHERE " + _ELIGIBLE + " AND t.turn_id=? AND j.lease_id=? AND j.state='running'", (row["turn_id"], lease)).fetchone()
                if current is None or current[0] != row["user_text"]:
                    raise local_memory.MemoryConflict("stale_source")
            for row in batch:
                if explicit[row["turn_id"]]:
                    saved = local_memory.ingest_fact(connection, explicit[row["turn_id"]], row)
                    events.append(saved)
                    accepted[row["turn_id"]].append(saved["memory_id"])
            for result in results:
                for fact in result.facts:
                    try:
                        data = fact.model_dump()
                        if result.outcome == "needs_clarification":
                            data["force_pending"] = True
                        saved = local_memory.ingest_fact(connection, data, by_id[result.turn_id])
                        events.append(saved)
                        accepted[result.turn_id].append(saved["memory_id"])
                    except local_memory.MemoryBlocked:
                        continue
            if summary is None:
                # Explicit commands need no semantic request, but still advance a rebuildable
                # summary using validated fact references in this same transaction.
                summary = local_memory.get_summary_from_connection(connection, batch[0]["session_id"]) or {key: [] for key in ("topic", "open_questions", "decisions", "facts")}
                known = {memory_id for item in summary["facts"] for memory_id in item["memory_ids"]}
                for event in events:
                    if (event["status"] == "active" and event.get("validity") in ("current", "temporary")
                            and event["memory_id"] not in known and len(event["content"]) <= 600):
                        summary["facts"].append({"text": event["content"], "turn_ids": [], "memory_ids": [event["memory_id"]]})
                        known.add(event["memory_id"])
                summary["facts"] = summary["facts"][-12:]
            if summary is not None:
                latest = connection.execute("SELECT MAX(through_seq) FROM companion_summaries WHERE session_id=? AND valid=1", (batch[0]["session_id"],)).fetchone()[0] or 0
                local_memory.commit_summary(connection, batch[0]["session_id"], summary, max(latest, max(row["turn_seq"] for row in batch)))
            for row in batch:
                actual = [connection.execute("SELECT status,validity FROM companion_memories WHERE memory_id=?", (memory_id,)).fetchone() for memory_id in accepted[row["turn_id"]]]
                actual = [item for item in actual if item is not None and item["status"] != "deleted"]
                outcome = "needs_clarification" if any(item["status"] == "pending" or item["validity"] == "disputed" for item in actual) else "extracted" if actual else "no_facts"
                connection.execute("UPDATE companion_organization_jobs SET state='completed',outcome=?,completed_at=?,lease_id=NULL,lease_until=NULL,error_code=NULL,processor_version=? WHERE turn_id=? AND lease_id=?", (outcome, now.isoformat(), PROCESSOR_VERSION, row["turn_id"], lease))
                connection.execute("UPDATE companion_turns SET local_extract_at=? WHERE turn_id=?", (now.isoformat(), row["turn_id"]))
            connection.execute("UPDATE companion_extraction_state SET last_error=NULL,rejected_count=? WHERE singleton=1", (len(local_rejected),))
        return events
    except local_memory.MemoryConflict:
        if batch:
            _release(db_path, batch, lease, now, "memory_changed")
    except ValueError:
        if batch:
            _release(db_path, batch, lease, now, "invalid_or_incomplete_output", split=len(batch)>1)
    except Exception:
        # Provider errors may contain secrets or raw text; persist fixed codes only.
        if batch:
            _release(db_path, batch, lease, now, "extraction_failed")
    finally:
        _EXTRACTION_LOCK.release()
    return []


def recover_abandoned_turns(db_path: Path, *, now: datetime | None = None) -> None:
    from app.companion import FALLBACK_REPLY
    now = now or _now()
    cutoff = (now-timedelta(seconds=60)).isoformat()
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("""UPDATE companion_turns SET status='failed',generation_mode='fallback',reply=?,completed_at=?,organize_ready_at=?
            WHERE status='pending' AND COALESCE(generation_started_at,created_at)<?""", (FALLBACK_REPLY, now.isoformat(), now.isoformat(), cutoff))
        connection.execute("UPDATE companion_turns SET organize_ready_at=? WHERE organize_ready_at IS NULL AND status IN ('completed','failed') AND COALESCE(completed_at,created_at)<?", (now.isoformat(), cutoff))


class OrganizerWorker:
    """Event-driven single worker; periodic ticks survive a missing browser cleanup."""
    def __init__(self, db_path: Path, extractor: Callable | None = None, *, maintenance_callback: Callable | None = None):
        self.db_path, self.extractor, self.maintenance_callback = db_path, extractor, maintenance_callback
        self._wake, self._stop = Event(), Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = Thread(target=self._run, name="huning-organizer", daemon=True)
        self._thread.start()
        self.wake()

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=20)

    def _run(self) -> None:
        next_maintenance = _now()
        while not self._stop.is_set():
            self._wake.wait(timeout=5)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                recover_abandoned_turns(self.db_path)
                run_memory_extraction(self.db_path, self.extractor)
                from app.document_import import process_one_document
                process_one_document(self.db_path, self.extractor)
                if self.maintenance_callback and _now() >= next_maintenance:
                    next_maintenance = _now()+timedelta(seconds=60)
                    self.maintenance_callback()
            except Exception:
                # The storage health endpoint separately exposes filesystem failures.
                try:
                    with closing(_connect(self.db_path)) as connection, connection:
                        connection.execute("UPDATE companion_extraction_state SET last_error='maintenance_failed' WHERE singleton=1")
                except sqlite3.Error:
                    pass
