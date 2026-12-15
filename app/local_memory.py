"""Local, editable companion facts; the profile is a view, not another truth.

The fact collection/profile distinction follows LangGraph's memory concepts:
https://docs.langchain.com/oss/python/concepts/memory
No model or remote service is called here. Callers validate sensitive content.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


CATEGORIES = ("address", "interest", "routine", "preference", "relationship", "emotion", "physical", "event", "note")
STATUSES = ("active", "pending", "archived", "deleted")
_UNSET = object()


class MemoryConflict(ValueError):
    pass


class MemoryNotFound(KeyError):
    pass


class MemoryBlocked(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def _fingerprint(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = "".join(character for character in normalized if character.isalnum())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _as_dict(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["pinned"] = bool(result["pinned"])
    result["locked"] = bool(result.get("locked", 0) or result["source"] in ("manual", "local_explicit") or result["pinned"])
    result["expired"] = bool(result["expires_at"] and result["expires_at"] <= _now())
    result.pop("content_hash", None)
    return result


def initialize_local_memory(connection: sqlite3.Connection) -> None:
    """Additive migration; old forgetting floors are deliberately never reset."""
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS companion_memories (
            memory_id TEXT PRIMARY KEY, session_id TEXT, content TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS companion_memory_fts USING fts5(
            memory_id UNINDEXED, session_id UNINDEXED, content, tokenize='trigram'
        );
        CREATE TABLE IF NOT EXISTS companion_memory_revisions (
            memory_id TEXT NOT NULL, version INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL, changed_at TEXT NOT NULL,
            PRIMARY KEY (memory_id, version)
        );
        CREATE TABLE IF NOT EXISTS companion_memory_blocks (
            kind TEXT NOT NULL CHECK (kind IN ('content', 'fact_key')),
            fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY (kind, fingerprint)
        );
        CREATE TABLE IF NOT EXISTS companion_memory_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            epoch INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO companion_memory_state (singleton, epoch) VALUES (1, 0);
        CREATE TABLE IF NOT EXISTS companion_memory_evidence (
            memory_id TEXT NOT NULL, turn_id TEXT NOT NULL, quote TEXT NOT NULL,
            start INTEGER NOT NULL, end INTEGER NOT NULL, spoken_at TEXT NOT NULL,
            event_at TEXT, created_at TEXT NOT NULL,
            PRIMARY KEY (memory_id, turn_id, start, end)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_evidence_turn ON companion_memory_evidence(turn_id);
        CREATE TABLE IF NOT EXISTS companion_document_evidence (
            memory_id TEXT NOT NULL, document_id TEXT NOT NULL, quote TEXT NOT NULL,
            start INTEGER NOT NULL, end INTEGER NOT NULL, recorded_at TEXT NOT NULL,
            event_at TEXT, PRIMARY KEY (memory_id, document_id, start, end)
        );
        CREATE TABLE IF NOT EXISTS companion_excluded_turns (
            turn_id TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS companion_summaries (
            session_id TEXT NOT NULL, version INTEGER NOT NULL,
            payload_json TEXT NOT NULL, through_seq INTEGER NOT NULL,
            valid INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
            PRIMARY KEY (session_id, version)
        );
        CREATE TABLE IF NOT EXISTS companion_summary_refs (
            session_id TEXT NOT NULL, version INTEGER NOT NULL,
            memory_id TEXT NOT NULL DEFAULT '', turn_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (session_id, version, memory_id, turn_id)
        );
        CREATE INDEX IF NOT EXISTS idx_summary_memory ON companion_summary_refs(memory_id);
        CREATE INDEX IF NOT EXISTS idx_summary_turn ON companion_summary_refs(turn_id);
        """
    )
    if "manual_revision" not in {row[1] for row in connection.execute("PRAGMA table_info(companion_memory_state)")}:
        connection.execute("ALTER TABLE companion_memory_state ADD COLUMN manual_revision INTEGER NOT NULL DEFAULT 0")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(companion_memories)")}
    additions = {
        "category": "TEXT NOT NULL DEFAULT 'note'",
        "fact_key": "TEXT NOT NULL DEFAULT ''",
        "pinned": "INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1))",
        "status": "TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','pending','archived','deleted'))",
        "version": "INTEGER NOT NULL DEFAULT 1",
        "content_hash": "TEXT NOT NULL DEFAULT ''",
        "evidence": "TEXT NOT NULL DEFAULT ''",
        "source_turn_id": "TEXT",
        "expires_at": "TEXT",
        "subject": "TEXT NOT NULL DEFAULT 'self'",
        "subject_label": "TEXT NOT NULL DEFAULT ''",
        "polarity": "TEXT NOT NULL DEFAULT 'positive'",
        "condition": "TEXT NOT NULL DEFAULT ''",
        "temporal": "TEXT NOT NULL DEFAULT 'stable'",
        "event_at": "TEXT",
        "spoken_at": "TEXT",
        "validity": "TEXT NOT NULL DEFAULT 'current'",
        "retrieval_label": "TEXT NOT NULL DEFAULT ''",
        "fact_hash": "TEXT NOT NULL DEFAULT ''",
        "supersedes_id": "TEXT",
        "conflict_with": "TEXT",
        "conflict_version": "INTEGER",
        "clarified_at": "TEXT",
        "last_confirmed_at": "TEXT",
        "locked": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, definition in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE companion_memories ADD COLUMN {name} {definition}")
    if "conflict_version" not in columns:
        connection.execute("""UPDATE companion_memories SET conflict_version=(
            SELECT previous.version FROM companion_memories previous WHERE previous.memory_id=companion_memories.conflict_with)
            WHERE status='pending' AND conflict_with IS NOT NULL""")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_companion_memory_hash ON companion_memories(content_hash, status)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_companion_memory_key ON companion_memories(fact_key, status)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_companion_fact_hash ON companion_memories(fact_hash, status)")
    connection.execute("UPDATE companion_memories SET source = 'legacy' WHERE source = 'bailian'")
    for row in connection.execute("SELECT memory_id, content FROM companion_memories WHERE content_hash = '' AND status != 'deleted'"):
        connection.execute("UPDATE companion_memories SET content_hash = ? WHERE memory_id = ?", (_fingerprint(row[1]), row[0]))
    session_columns = {row[1] for row in connection.execute("PRAGMA table_info(companion_sessions)")}
    if session_columns and "context_floor" not in session_columns:
        connection.execute("ALTER TABLE companion_sessions ADD COLUMN context_floor INTEGER NOT NULL DEFAULT 0")
    if "retrieval_label" not in {row[1] for row in connection.execute("PRAGMA table_info(companion_memory_fts)")}:
        connection.execute("DROP TABLE companion_memory_fts")
        connection.execute("CREATE VIRTUAL TABLE companion_memory_fts USING fts5(memory_id UNINDEXED, session_id UNINDEXED, content, retrieval_label, tokenize='trigram')")
    connection.execute("DELETE FROM companion_memory_fts")
    connection.execute(
        """INSERT INTO companion_memory_fts (memory_id, session_id, content, retrieval_label)
        SELECT memory_id, session_id, content, retrieval_label FROM companion_memories
        WHERE status = 'active' AND (validity IN ('current','temporary') OR (validity = 'historical' AND category = 'event')) AND (expires_at IS NULL OR expires_at > ?)""",
        (_now(),),
    )
    connection.commit()


def _epoch(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT epoch FROM companion_memory_state WHERE singleton = 1").fetchone()[0]


def get_epoch(db_path: Path) -> int:
    with closing(_connect(db_path)) as connection:
        return _epoch(connection)


def _manual_revision(connection: sqlite3.Connection) -> int:
    return connection.execute("SELECT manual_revision FROM companion_memory_state WHERE singleton=1").fetchone()[0]


def get_manual_revision(db_path: Path) -> int:
    with closing(_connect(db_path)) as connection:
        return _manual_revision(connection)


def _invalidate_context(connection: sqlite3.Connection, memory_ids: list[str] = (), turn_ids: list[str] = (), *, erase: bool = False) -> None:
    """Only dependent caches expire. A revision must never move a history floor."""
    memory_ids, turn_ids = set(memory_ids), set(turn_ids)
    for memory_id in memory_ids:
        row = connection.execute("SELECT source_turn_id FROM companion_memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row and row[0]:
            turn_ids.add(row[0])
        turn_ids.update(row[0] for row in connection.execute("SELECT turn_id FROM companion_memory_evidence WHERE memory_id = ?", (memory_id,)))
    affected = set()
    for column, values in (("memory_id", memory_ids), ("turn_id", turn_ids)):
        for value in values:
            affected.update((row[0], row[1]) for row in connection.execute(
                f"SELECT session_id, version FROM companion_summary_refs WHERE {column} = ?", (value,)
            ))
    rebuilds = []
    for session_id, version in sorted(affected):
        row = connection.execute("SELECT valid, payload_json, through_seq FROM companion_summaries WHERE session_id=? AND version=?", (session_id, version)).fetchone()
        if row and row["valid"]:
            payload = json.loads(row["payload_json"])
            retained = {key: [item for item in payload.get(key, [])
                              if not memory_ids.intersection(item["memory_ids"]) and not turn_ids.intersection(item["turn_ids"])] for key in SUMMARY_KEYS}
            rebuilds.append((session_id, retained, row["through_seq"]))
        connection.execute(
            "UPDATE companion_summaries SET valid = 0, payload_json = CASE WHEN ? THEN '{}' ELSE payload_json END WHERE session_id = ? AND version = ?",
            (int(erase), session_id, version),
        )
    if erase:
        for session_id, version in affected:
            connection.execute("DELETE FROM companion_summary_refs WHERE session_id = ? AND version = ?", (session_id, version))
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'companion_sessions'").fetchone():
        return
    for session_id, payload, through_seq in rebuilds:
        # Pure evidence-preserving rebuild completes even with no future chat/model.
        commit_summary(connection, session_id, payload, through_seq)
    # V0.6 summaries have no evidence references and cannot be selectively trusted.
    if erase or memory_ids:
        connection.execute("UPDATE companion_sessions SET summary = '', summary_cursor = 0 WHERE NOT EXISTS (SELECT 1 FROM companion_summaries x WHERE x.session_id = companion_sessions.session_id)")


def _record(connection: sqlite3.Connection, memory_id: str) -> dict:
    row = connection.execute("SELECT * FROM companion_memories WHERE memory_id = ?", (memory_id,)).fetchone()
    snapshot = _as_dict(row)
    connection.execute(
        "INSERT INTO companion_memory_revisions (memory_id, version, snapshot_json, changed_at) VALUES (?, ?, ?, ?)",
        (memory_id, snapshot["version"], json.dumps(snapshot, ensure_ascii=False), _now()),
    )
    connection.execute("DELETE FROM companion_memory_fts WHERE memory_id = ?", (memory_id,))
    if snapshot["status"] == "active" and (snapshot["validity"] in ("current", "temporary") or (snapshot["validity"] == "historical" and snapshot["category"] == "event")) and not snapshot["expired"]:
        connection.execute(
            "INSERT INTO companion_memory_fts (memory_id, session_id, content, retrieval_label) VALUES (?, ?, ?, ?)",
            (memory_id, snapshot["session_id"], snapshot["content"], snapshot["retrieval_label"]),
        )
    return snapshot


def _preserve_revision(connection: sqlite3.Connection, row: sqlite3.Row) -> None:
    if not connection.execute("SELECT 1 FROM companion_memory_revisions WHERE memory_id = ? AND version = ?", (row["memory_id"], row["version"])).fetchone():
        _record(connection, row["memory_id"])


def list_memories(db_path: Path, status: str = "active") -> list[dict]:
    if status not in (*STATUSES, "all"):
        raise ValueError("记忆状态无效")
    with closing(_connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT * FROM companion_memories WHERE (? = 'all' AND status != 'deleted') OR status = ? ORDER BY pinned DESC, updated_at DESC, memory_id",
            (status, status),
        ).fetchall()
        return [_as_dict(row) for row in rows]


def get_memory(db_path: Path, memory_id: str) -> dict:
    from app.document_import import document_evidence
    with closing(_connect(db_path)) as connection:
        row = connection.execute("SELECT * FROM companion_memories WHERE memory_id = ? AND status != 'deleted'", (memory_id,)).fetchone()
        if row is None:
            raise MemoryNotFound(memory_id)
        return {**_as_dict(row), "document_evidence": [{**item, "historical": row["source"] in ("manual", "local_explicit")}
                for item in document_evidence(connection, memory_id)],
                "evidence_records": [{**dict(item), "historical": row["source"] in ("manual", "local_explicit") and not row["source_turn_id"]} for item in connection.execute(
            "SELECT turn_id, quote, start, end, spoken_at, event_at FROM companion_memory_evidence WHERE memory_id = ? ORDER BY spoken_at, turn_id", (memory_id,)
        )]}


def _validated(content: str, category: str, fact_key: str, status: str, evidence: str, expires_at: str | None) -> tuple[str, str, str | None]:
    content = content.strip()
    if not 1 <= len(content) <= 512 or not any(character.isalnum() for character in content):
        raise ValueError("记忆正文必须为 1—512 个有效字符")
    if category not in CATEGORIES or status not in ("active", "pending", "archived"):
        raise ValueError("记忆分类或状态无效")
    fact_key = fact_key.strip().casefold()
    if category == "address":
        fact_key = "address"
    if fact_key and (len(fact_key) > 80 or not re.fullmatch(r"[a-z0-9_.:-]+", fact_key)):
        raise ValueError("记忆字段名必须是最多 80 位英文、数字或 _ . : -")
    if len(evidence) > 1000:
        raise ValueError("记忆原话证据不能超过 1000 字")
    if expires_at:
        parsed = datetime.fromisoformat(expires_at)
        if parsed.tzinfo is None:
            raise ValueError("记忆有效期必须含时区")
        expires_at = parsed.astimezone(timezone.utc).isoformat()
    return content, fact_key, expires_at


def save_memory(
    db_path: Path, content: str, *, memory_id: str | None = None,
    expected_version: int | None = None, category: str = "note", fact_key: str = "",
    pinned: bool = False, source: str = "manual", source_turn_id: str | None = None,
    evidence: str = "", status: str = "active", expires_at: str | None = None,
    expected_epoch: int | None = None, session_id: str | None = None, event_at: str | None | object = _UNSET,
) -> dict:
    content, fact_key, expires_at = _validated(content, category, fact_key, status, evidence, expires_at)
    if event_at is not _UNSET and event_at is not None:
        parsed_event = datetime.fromisoformat(event_at)
        if parsed_event.tzinfo is None:
            raise ValueError("发生时间必须含时区")
        event_at = parsed_event.astimezone(timezone.utc).isoformat()
    if source not in ("manual", "local_explicit", "extracted", "legacy"):
        raise ValueError("记忆来源无效")
    if source_turn_id is not None and (not isinstance(source_turn_id, str) or len(source_turn_id) > 128):
        raise ValueError("记忆来源轮次无效")
    fingerprint = _fingerprint(content)
    now = _now()
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if expected_epoch is not None and _epoch(connection) != expected_epoch:
            raise MemoryConflict("记忆已发生变化，请重新处理")
        if source in ("extracted", "local_explicit") and source_turn_id:
            sequence = "turn_seq" if any(row[1] == "turn_seq" for row in connection.execute("PRAGMA table_info(companion_turns)")) else "rowid"
            origin = connection.execute(
                f"""SELECT t.session_id FROM companion_turns t JOIN companion_sessions s
                ON s.session_id = t.session_id WHERE t.turn_id = ? AND t.status IN ('completed','failed')
                AND t.route IN ('chat', 'knowledge') AND t.{sequence} > s.context_floor
                AND NOT EXISTS (SELECT 1 FROM companion_excluded_turns x WHERE x.turn_id = t.turn_id)""",
                (source_turn_id,),
            ).fetchone()
            if origin is None or (session_id is not None and session_id != origin["session_id"]):
                raise MemoryConflict("来源对话已删除或被排除，不再提取记忆")
            session_id = origin["session_id"]
        old = None
        if memory_id:
            old = connection.execute("SELECT * FROM companion_memories WHERE memory_id = ? AND status != 'deleted'", (memory_id,)).fetchone()
            if old is None:
                raise MemoryNotFound(memory_id)
            if expected_version is not None and old["version"] != expected_version:
                raise MemoryConflict("这条记忆已被修改，请刷新后再试")
        if event_at is _UNSET:
            event_at = old["event_at"] if old else None
        edited_metadata = None
        if source in ("manual", "local_explicit") and (old is None or content != old["content"] or category != old["category"] or event_at != old["event_at"]):
            # Manual creation/revision confirms text, not default/old model labels.
            # Reuse the evidence gate for explicit self-statements; otherwise keep
            # unknown metadata rather than inventing a subject or time.
            if old is not None:
                if category != "address" and fact_key == old["fact_key"]:
                    fact_key = ""
                if expires_at == old["expires_at"]:
                    expires_at = None
                evidence, source_turn_id = "", None
            qualifier = re.search(r"(?:不)?(?:心烦|难过|孤单|紧张|害怕|情绪低落)(?:的时候|时)|早上|晚上", content)
            candidate = dict(content=content, evidence=content, start=0, end=len(content),
                             category=category, fact_key=fact_key, subject="self", subject_label="",
                             polarity="negative" if _has_negation(content, category) else "positive",
                             condition=qualifier[0] if qualifier else "", temporal="stable", event_at=None)
            observed_at = event_at if category == "emotion" and event_at else now
            edited_metadata, verified = _fact_metadata(candidate, {"user_text": content, "created_at": observed_at}, profile=source == "manual")
            if not verified:
                edited_metadata.update(subject="unknown", polarity="uncertain", temporal="unknown")
            if category == "emotion" and expires_at is None:
                expires_at = edited_metadata["expires_at"]
        if source == "extracted":
            blocked = connection.execute(
                "SELECT 1 FROM companion_memory_blocks WHERE (kind = 'content' AND fingerprint = ?) OR (kind = 'fact_key' AND fingerprint = ?)",
                (fingerprint, _fingerprint(fact_key) if fact_key else ""),
            ).fetchone()
            if blocked:
                raise MemoryBlocked("已被主动遗忘的记忆不再自动记录")
            if old is not None and (old["source"] in ("manual", "local_explicit") or old["pinned"]):
                raise MemoryConflict("人工确认的记忆不能被自动提取覆盖")
        duplicate = connection.execute(
            "SELECT * FROM companion_memories WHERE content_hash = ? AND status IN ('active','pending') AND memory_id != ? AND (expires_at IS NULL OR expires_at > ?) ORDER BY status, created_at LIMIT 1",
            (fingerprint, memory_id or "", now),
        ).fetchone()
        if duplicate:
            if memory_id:
                raise MemoryConflict("已有相同记忆，请保留现有条目")
            if source in ("manual", "local_explicit") and duplicate["status"] == "pending" and status == "active":
                # Explicitly remembering an existing candidate confirms that same row.
                old, memory_id = duplicate, duplicate["memory_id"]
                evidence = evidence or old["evidence"]
                source_turn_id = source_turn_id or old["source_turn_id"]
            else:
                return {**_as_dict(duplicate), "epoch": _epoch(connection), "mutation_epoch": _epoch(connection)}
        conflicts = []
        confirming_conflict = (old is not None and old["status"] == "pending" and old["conflict_with"] and status == "active"
                               and category == old["category"])
        if confirming_conflict:
            previous = connection.execute("SELECT * FROM companion_memories WHERE memory_id=?", (old["conflict_with"],)).fetchone()
            if previous is None or previous["status"] != "active" or previous["version"] != old["conflict_version"]:
                raise MemoryConflict("原有记忆已被修改，请重新核对后编辑记忆")
            conflicts = [previous]
        elif fact_key == "address" and status == "active":
            conflicts = connection.execute(
                "SELECT * FROM companion_memories WHERE fact_key = ? AND status = 'active' AND memory_id != ? AND (expires_at IS NULL OR expires_at > ?)",
                (fact_key, memory_id or "", now),
            ).fetchall()
        if conflicts and source == "extracted":
            status = "pending"
        elif conflicts:
            for conflict in conflicts:
                if not connection.execute("SELECT 1 FROM companion_memory_revisions WHERE memory_id = ? AND version = ?", (conflict["memory_id"], conflict["version"])).fetchone():
                    _record(connection, conflict["memory_id"])
                connection.execute("UPDATE companion_memories SET status = 'archived', validity = 'historical', version = version + 1, updated_at = ? WHERE memory_id = ?", (now, conflict["memory_id"]))
                _record(connection, conflict["memory_id"])
        should_invalidate = bool(conflicts and source != "extracted") or bool(old and any(
            old[key] != value for key, value in (("content", content), ("status", status), ("category", category), ("fact_key", fact_key), ("expires_at", expires_at), ("event_at", event_at))
        ))
        memory_id = memory_id or str(uuid4())
        values = (content, source, now, category, fact_key, int(pinned), status, fingerprint, evidence, source_turn_id, expires_at)
        if old is None:
            connection.execute(
                """INSERT INTO companion_memories (
                content, source, updated_at, category, fact_key, pinned, status,
                content_hash, evidence, source_turn_id, expires_at, memory_id, created_at, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (*values, memory_id, now, session_id),
            )
        else:
            # Preserve a migrated row's original revision before its first edit.
            if not connection.execute("SELECT 1 FROM companion_memory_revisions WHERE memory_id = ? AND version = ?", (memory_id, old["version"])).fetchone():
                _record(connection, memory_id)
            connection.execute(
                """UPDATE companion_memories SET content = ?, source = ?, updated_at = ?,
                category = ?, fact_key = ?, pinned = ?, status = ?, content_hash = ?,
                evidence = ?, source_turn_id = ?, expires_at = ?, version = version + 1
                WHERE memory_id = ?""", (*values, memory_id),
            )
        if source in ("manual", "local_explicit"):
            connection.execute("UPDATE companion_memories SET validity = ?, conflict_with = NULL, conflict_version = NULL, clarified_at = NULL WHERE memory_id = ?", ("historical" if status == "archived" else "temporary" if expires_at else "current", memory_id))
            connection.execute("UPDATE companion_memories SET event_at=? WHERE memory_id=?", (event_at, memory_id))
            if confirming_conflict:
                connection.execute("UPDATE companion_memories SET supersedes_id=? WHERE memory_id=?", (old["conflict_with"], memory_id))
        if edited_metadata is not None:
            connection.execute(
                """UPDATE companion_memories SET subject=?, subject_label='', polarity=?,
                condition='', temporal=?, event_at=?, spoken_at=NULL,
                retrieval_label=?, fact_hash='', last_confirmed_at=? WHERE memory_id=?""",
                (edited_metadata["subject"], edited_metadata["polarity"], edited_metadata["temporal"], event_at, content, now, memory_id),
            )
        stale_candidates = []
        if source in ("manual", "local_explicit"):
            for changed_id in {memory_id, *(row["memory_id"] for row in conflicts)}:
                for candidate in connection.execute("""SELECT candidate.* FROM companion_memories candidate
                    JOIN companion_memories current ON current.memory_id=candidate.conflict_with
                    WHERE candidate.status='pending' AND candidate.conflict_with=? AND candidate.memory_id!=?
                    AND (candidate.conflict_version IS NULL OR candidate.conflict_version!=current.version)""", (changed_id, memory_id)).fetchall():
                    _preserve_revision(connection, candidate)
                    connection.execute("UPDATE companion_memories SET status='archived',validity='historical',version=version+1,updated_at=? WHERE memory_id=?", (now, candidate["memory_id"]))
                    _record(connection, candidate["memory_id"])
                    stale_candidates.append(candidate["memory_id"])
        if should_invalidate or stale_candidates:
            _invalidate_context(connection, [memory_id, *(row["memory_id"] for row in conflicts), *stale_candidates],
                                [old["source_turn_id"]] if old and old["source_turn_id"] else [])
        result = _record(connection, memory_id)
        connection.execute("UPDATE companion_memory_state SET epoch = epoch + 1 WHERE singleton = 1")
        if source in ("manual", "local_explicit"):
            connection.execute("UPDATE companion_memory_state SET manual_revision=manual_revision+1 WHERE singleton=1")
        return {**result, "epoch": _epoch(connection), "mutation_epoch": _epoch(connection)}


def _revocations(connection: sqlite3.Connection, rows: list) -> list[dict]:
    """Collect only opaque IDs/fingerprints for the independent durable ledger."""
    entries, turns = [], set()
    for row in rows:
        entries.append({"kind": "memory", "memory_id": row["memory_id"]})
        snapshots = [dict(row), *(json.loads(item[0]) for item in connection.execute(
            "SELECT snapshot_json FROM companion_memory_revisions WHERE memory_id = ?", (row["memory_id"],)
        ))]
        for snapshot in snapshots:
            if snapshot.get("source_turn_id"):
                turns.add(snapshot["source_turn_id"])
            for kind in ("content", "fact_key"):
                if snapshot.get(kind):
                    entries.append({"kind": kind, "fingerprint": _fingerprint(snapshot[kind])})
            if snapshot.get("retrieval_label"):
                entries.append({"kind": "content", "fingerprint": _fingerprint(snapshot["retrieval_label"])})
        for item in connection.execute("SELECT turn_id, quote FROM companion_memory_evidence WHERE memory_id = ?", (row["memory_id"],)):
            turns.add(item[0])
            entries.append({"kind": "content", "fingerprint": _fingerprint(item[1])})
        for item in connection.execute("SELECT document_id,quote FROM companion_document_evidence WHERE memory_id=?", (row["memory_id"],)):
            entries.append({"kind": "document", "document_id": item[0]})
            entries.append({"kind": "content", "fingerprint": _fingerprint(item[1])})
            document = connection.execute("SELECT fingerprint FROM companion_documents WHERE document_id=?", (item[0],)).fetchone()
            if document:
                entries.append({"kind": "document_hash", "fingerprint": document[0]})
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'companion_turn_context_refs'").fetchone():
        for row in rows:
            turns.update(item[0] for item in connection.execute("SELECT turn_id FROM companion_turn_context_refs WHERE memory_id = ?", (row["memory_id"],)))
        pending = set(turns)
        while pending:
            next_turns = set()
            for turn_id in pending:
                next_turns.update(item[0] for item in connection.execute("SELECT turn_id FROM companion_turn_context_refs WHERE source_turn_id = ?", (turn_id,)))
            pending = next_turns - turns
            turns.update(pending)
    entries.extend({"kind": "turn", "turn_id": turn_id} for turn_id in sorted(turns))
    return entries


def _delete(connection: sqlite3.Connection, row: sqlite3.Row) -> None:
    snapshots = [dict(row)]
    snapshots.extend(json.loads(revision[0]) for revision in connection.execute(
        "SELECT snapshot_json FROM companion_memory_revisions WHERE memory_id = ?", (row["memory_id"],)
    ))
    for snapshot in snapshots:
        for kind, value in (("content", snapshot.get("content")), ("fact_key", snapshot.get("fact_key"))):
            if value:
                connection.execute("INSERT OR IGNORE INTO companion_memory_blocks (kind, fingerprint, created_at) VALUES (?, ?, ?)", (kind, _fingerprint(value), _now()))
    connection.execute("DELETE FROM companion_memory_revisions WHERE memory_id = ?", (row["memory_id"],))
    connection.execute("DELETE FROM companion_memory_evidence WHERE memory_id = ?", (row["memory_id"],))
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='companion_document_evidence'").fetchone():
        connection.execute("DELETE FROM companion_document_evidence WHERE memory_id = ?", (row["memory_id"],))
    connection.execute(
        """UPDATE companion_memories SET content = '', evidence = '', fact_key = '',
        content_hash = '', source_turn_id = NULL, session_id = NULL, pinned = 0,
        retrieval_label = '', subject_label = '', condition = '', fact_hash = '',
        event_at = NULL, spoken_at = NULL, validity = 'retracted',
        expires_at = NULL, status = 'deleted', version = version + 1, updated_at = ?
        WHERE memory_id = ?""", (_now(), row["memory_id"]),
    )
    _record(connection, row["memory_id"])


def apply_revocations(connection: sqlite3.Connection, entries: list[dict]) -> None:
    """Idempotent crash/restore replay; never writes another ledger entry."""
    if "manual_revision" not in {row[1] for row in connection.execute("PRAGMA table_info(companion_memory_state)")}:
        connection.execute("ALTER TABLE companion_memory_state ADD COLUMN manual_revision INTEGER NOT NULL DEFAULT 0")
    memory_ids, turn_ids = [], []
    for entry in entries:
        if entry["kind"] == "memory":
            memory_ids.append(entry["memory_id"])
        elif entry["kind"] == "turn":
            turn_ids.append(entry["turn_id"])
            connection.execute("INSERT OR IGNORE INTO companion_excluded_turns VALUES (?, 'forgotten', ?)", (entry["turn_id"], _now()))
        elif entry["kind"] in ("content", "fact_key"):
            connection.execute("INSERT OR IGNORE INTO companion_memory_blocks VALUES (?, ?, ?)", (entry["kind"], entry["fingerprint"], _now()))
        elif entry["kind"] == "document":
            # Import sources must stay revoked even when restoring a pre-import snapshot.
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name='companion_documents'").fetchone():
                from app.document_import import erase_document_source
                erase_document_source(connection, entry["document_id"])
        elif entry["kind"] == "document_hash":
            from app.document_import import block_document
            block_document(connection, entry["fingerprint"])
        else:
            raise ValueError("未知撤销记录")
    _invalidate_context(connection, memory_ids, turn_ids, erase=True)
    for memory_id in memory_ids:
        row = connection.execute("SELECT * FROM companion_memories WHERE memory_id = ? AND status != 'deleted'", (memory_id,)).fetchone()
        if row:
            _delete(connection, row)
    connection.execute("UPDATE companion_memory_state SET epoch = epoch + 1, manual_revision=manual_revision+1 WHERE singleton = 1")


def delete_memory(db_path: Path, memory_id: str, expected_version: int | None = None) -> None:
    from app.storage import append_revocations, ensure_storage, mark_revocations_applied
    ensure_storage(db_path)
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM companion_memories WHERE memory_id = ? AND status != 'deleted'", (memory_id,)).fetchone()
        if row is None:
            raise MemoryNotFound(memory_id)
        if expected_version is not None and row["version"] != expected_version:
            raise MemoryConflict("这条记忆已被修改，请刷新后再试")
        entries = _revocations(connection, [row])
        sequence = append_revocations(db_path, entries)
        apply_revocations(connection, entries)
        mark_revocations_applied(connection, sequence)


def clear_memories(db_path: Path) -> int:
    from app.storage import append_revocations, ensure_storage, mark_revocations_applied
    ensure_storage(db_path)
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute("SELECT * FROM companion_memories WHERE status != 'deleted'").fetchall()
        entries = _revocations(connection, rows)
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='companion_documents'").fetchone():
            for document in connection.execute("SELECT document_id,fingerprint FROM companion_documents WHERE status!='forgotten'"):
                entries.extend(({"kind": "document", "document_id": document[0]},
                                {"kind": "document_hash", "fingerprint": document[1]}))
        if entries:
            sequence = append_revocations(db_path, entries)
            apply_revocations(connection, entries)
            mark_revocations_applied(connection, sequence)
        return len(rows)


def memory_history(db_path: Path, memory_id: str) -> list[dict]:
    with closing(_connect(db_path)) as connection:
        if not connection.execute("SELECT 1 FROM companion_memories WHERE memory_id = ? AND status != 'deleted'", (memory_id,)).fetchone():
            raise MemoryNotFound(memory_id)
        return [json.loads(row[0]) for row in connection.execute(
            "SELECT snapshot_json FROM companion_memory_revisions WHERE memory_id = ? ORDER BY version DESC", (memory_id,)
        )]


def _origin(connection: sqlite3.Connection, turn: dict) -> dict:
    sequence = "turn_seq" if any(row[1] == "turn_seq" for row in connection.execute("PRAGMA table_info(companion_turns)")) else "rowid"
    row = connection.execute(
        f"""SELECT t.* FROM companion_turns t JOIN companion_sessions s USING(session_id)
        WHERE t.turn_id = ? AND t.status IN ('completed','failed') AND t.route IN ('chat','knowledge')
        AND t.{sequence} > s.context_floor
        AND NOT EXISTS (SELECT 1 FROM companion_excluded_turns x WHERE x.turn_id = t.turn_id)""",
        (turn["turn_id"],),
    ).fetchone()
    if row is None or row["user_text"] != turn["user_text"] or row["session_id"] != turn["session_id"]:
        raise MemoryConflict("来源已变化、删除或遗忘")
    return dict(row)


def _has_negation(text: str, category: str = "") -> bool:
    # These words contain 别 without denying a fact. Keep the original evidence.
    text = re.sub(r"特别|分别|区别|告别|别人|别的|别处|别致|别名|别墅|性别|级别|类别|识别|辨别|个别|差别", "", text)
    # Scope clear corrections/background clauses; ambiguous double negatives
    # still fail the evidence gate below. This is not a general Chinese parser.
    if re.search(r"(?:以前|之前|原来|不再|更正|不是).*(?:现在|如今|而是|改成)", text):
        text = re.split(r"现在|如今|而是|改成", text)[-1]
    text = re.sub(r"不介意|不反对", "", text)
    text = re.sub(r"(?:上周|上次|昨天|以前)[^，,。]{0,8}(?:没|未)[^，,。]{0,8}的", "", text)
    if category == "interest":
        text = re.sub(r"(?:从来)?(?:没有|没|还没)(?:养|学|做|玩|参加)[^，,。]{0,8}过", "", text)
        if re.search(r"喜欢的是.+[，,]不是", text):
            text = re.split(r"[，,]不是", text)[0]
    if category == "preference" and re.search(r"这会儿(?:我)?希望", text):
        text = re.split(r"这会儿(?:我)?希望", text)[-1]
    if category == "address" and re.match(r"(?:以后)?叫我", text):
        text = re.split(r"[，,]不再叫", text)[0]
    if category == "event":
        text = re.sub(r"[，,](?:故事|节目|电影|小说)(?:还)?(?:没|未)[^。！？]*", "", text)
        if re.search(r"更正.*的是(?:我)?[^，。]{1,8}[，,]不是我", text):
            text = text.replace("不是我", "")
    return bool(re.search(r"不|别|没|勿|从未|不要", text))


def _fact_metadata(fact: dict, source: dict, *, document: bool = False, profile: bool = False) -> tuple[dict, bool]:
    from app.memory_extraction import is_safe_memory_text
    quote, start, end = fact.get("evidence", ""), fact.get("start"), fact.get("end")
    text = source["text"] if document else source["user_text"]
    if (not isinstance(quote, str) or not quote.strip() or len(quote) > 1000 or
            type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text) or text[start:end] != quote):
        raise ValueError("事实必须包含连续原文和准确字符位置")
    category, label, key = fact.get("category"), fact.get("content", ""), fact.get("fact_key", "")
    _, key, _ = _validated(label, category, key, "active", quote, None)
    if not is_safe_memory_text(quote) or not is_safe_memory_text(label):
        raise ValueError("不能保存敏感凭据、指令或推断性画像")
    subject, polarity, temporal = fact.get("subject"), fact.get("polarity"), fact.get("temporal")
    if subject not in ("self", "other", "unknown") or polarity not in ("positive", "negative", "uncertain") or temporal not in ("stable", "today", "recent", "historical"):
        raise ValueError("事实主体、语气或时间类型无效")
    # An observed feeling is a dated state, never an enduring personality label.
    default_emotion = category == "emotion" and temporal == "stable"
    if default_emotion:
        temporal = "today"
    subject_label, condition = fact.get("subject_label", ""), fact.get("condition", "")
    if not isinstance(subject_label, str) or len(subject_label) > 80 or not isinstance(condition, str) or len(condition) > 200:
        raise ValueError("事实限定无效")
    event_at = fact.get("event_at")
    if event_at:
        parsed = datetime.fromisoformat(event_at)
        if parsed.tzinfo is None:
            raise ValueError("事件时间必须含时区")
        event_at = parsed.astimezone(timezone.utc).isoformat()
    spoken = datetime.fromisoformat(source["created_at"])
    if spoken.tzinfo is None:
        raise ValueError("说话时间必须含时区")
    if event_at:
        local_date = spoken.astimezone(timezone(timedelta(hours=8))).date()
        event_date = parsed.astimezone(timezone(timedelta(hours=8))).date()
        explicit_dates = re.findall(r"\d{4}-\d{2}-\d{2}", quote)
        supported = event_date.isoformat() in explicit_dates or ("今天" in quote and event_date == local_date) or ("昨天" in quote and event_date == local_date - timedelta(days=1))
        if not supported:
            raise ValueError("事件时间没有可核验的原文依据；未知时间必须为空")
    expires = None
    observed = datetime.fromisoformat(event_at) if document and event_at else spoken
    if temporal == "today":
        local = observed.astimezone(timezone(timedelta(hours=8)))
        expires = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    elif temporal == "recent":
        expires = (observed + timedelta(days=7)).astimezone(timezone.utc).isoformat()
    explicit_command = fact.get("source") == "local_explicit" and bool(re.fullmatch(r"(?:请)?记住[：:]\s*", text[:start])) and end == len(text)
    whole_sentence = ((start == 0 or text[start - 1] in "。！？!?\n") and (end == len(text) or quote[-1] in "。！？!?\n" or (document and text[end:end+1] == "\n"))) or explicit_command
    if document:
        line_prefix = text[text.rfind("\n", 0, start) + 1:start]
        own_field = re.fullmatch(r"\s*(?:[-*]\s*)?(?:姓名|称呼|兴趣(?:爱好)?|生活习惯|沟通偏好|沟通方式|身体情况|情感状态|情绪记录|日常照护)[：:]\s*", line_prefix)
        whole_sentence = whole_sentence or bool(own_field and (end == len(text) or quote[-1] in "。！？!?" or text[end:end+1] == "\n"))
    # ponytail: conservative local guards cannot prove arbitrary Chinese semantics;
    # uncertain candidates stay pending and the frozen online suite measures recall.
    uncertain = bool(re.search(r"可能|也许|大概|好像|记错|不确定|如果|假如|要是|你.*(?:建议|说过|让我)|听说|[？?]", quote))
    explicit_self = bool(re.search(r"^(?:(?:请)?记住[：:]\s*)?(?:我|请?叫我|以后叫我|现在请?叫我|就叫我|希望你|请别|不要|别|晚上别|今天我|最近我|以前我)", quote.strip()))
    explicit_self = explicit_self or (explicit_command and bool(re.match(r"喜欢|习惯|希望", quote)))
    explicit_self = explicit_self or (category == "address" and bool(re.match(r"以后和我(?:说话|聊天)[，,]", quote)))
    explicit_self = explicit_self or bool(re.search(r"[，,](?:但|而|不过)我(?:现在|自己)", quote))
    explicit_self = explicit_self or (category == "emotion" and bool(re.match(r"(?:今天|现在|这会儿)?(?:心里|心情|觉得)(?:有点|很|不|挺)?", quote)))
    explicit_other = bool(subject_label and subject_label in quote and subject_label not in ("我", "他", "她", "它", "他们", "她们", "那个人", "老人", "对方"))
    reports_other = bool(re.match(r"我(?:有)?(?:一位|一个)?(?:的)?(?:女儿|儿子|爱人|老伴|老朋友|朋友|邻居|姐姐|妹妹|哥哥|弟弟|外孙|孙子|孙女|父亲|母亲)|我听.*(?:说|讲)", quote))
    if (document or profile) and not re.search(r"女儿|儿子|老伴|妻子|丈夫|家属|邻居|朋友|^\s*(?:他|她|他们|她们|某人|那个人|对方)", quote):
        explicit_self = True
    subject_ok = (subject == "self" and explicit_self and not reports_other) or (subject == "other" and explicit_other)
    negative = _has_negation(quote, category)
    qualifiers_ok = negative == (polarity == "negative") and not bool(re.search(r"不是不|并非不|不只|不光|不但|没说不", quote))
    if temporal == "today" and not re.search(r"今天|这会儿|现在|今日", quote) and not event_at and category != "emotion":
        qualifiers_ok = False
    if re.fullmatch(r"(?:请)?(?:别|不要)(?:再)?(?:说|聊|提)(?:那个|这个|那件事|这件事)(?:了)?[。！!]?", quote.strip()):
        qualifiers_ok = False  # No referent to turn into a permanent communication rule.
    if temporal == "recent" and not re.search(r"最近|这几天|这阵子|暂时|近来", quote) and not event_at:
        qualifiers_ok = False
    if temporal == "historical" and not re.search(r"以前|从前|过去|小时候|年轻时|当年|曾经|去年|昨天|刚才", quote) and not event_at:
        qualifiers_ok = False
    if re.search(r"明天|后天|下周|下个月|将来", quote) and not event_at and temporal not in ("today", "recent"):
        qualifiers_ok = False
    if re.search(r"今天|这会儿", quote) and temporal != "today":
        qualifiers_ok = False
    if re.search(r"最近|这几天|这阵子|暂时", quote) and temporal not in ("recent", "today"):
        qualifiers_ok = False
    past = re.sub(r"(?:聊|谈|提)(?:起|论)?(?:以前|过去)", "", quote)
    current_contrast = bool(re.search(r"(?:以前|之前|原来|小时候).*(?:现在|如今|这几年|我的回答是|并没有这个打算)", quote))
    if re.search(r"以前|从前|过去|小时候|年轻时|当年|曾经|去年|昨天", past) and temporal not in ("historical", "recent", "today") and not current_contrast:
        qualifiers_ok = False
    if re.search(r"晚上.*(?:别|不要)", quote) and "晚上" not in condition:
        qualifiers_ok = False
    if category == "preference":
        situation = re.search(r"(?:不)?(?:心烦|难过|孤单|紧张|害怕|情绪低落)(?:的时候|时)", quote)
        if situation and situation[0] not in condition:
            qualifiers_ok = False
        if re.search(r"有效|有帮助|能缓解|能够缓解|可以缓解", label) and not re.search(r"有效|有帮助|缓解|平静|放松|好受|安心", quote):
            qualifiers_ok = False
    if document and temporal in ("today", "recent") and not event_at:
        qualifiers_ok = False  # Import time cannot establish when a document's state occurred.
    data = dict(content=quote, retrieval_label=label, category=category, fact_key=key,
                subject=subject, subject_label=subject_label, polarity=polarity,
                condition=condition, temporal=temporal, event_at=event_at,
                spoken_at=None if document else source["created_at"], expires_at=expires,
                validity="historical" if temporal == "historical" else "temporary" if expires else "current")
    return data, bool(whole_sentence and subject_ok and qualifiers_ok and not uncertain and polarity != "uncertain" and not fact.get("force_pending"))


def ingest_fact(connection: sqlite3.Connection, fact: dict, turn: dict) -> dict:
    """Validate and persist one fact, without committing the caller's batch transaction."""
    turn = _origin(connection, turn)
    data, automatic = _fact_metadata(fact, turn)
    return _ingest_fact(connection, fact, data, automatic, turn)


def ingest_document_fact(connection: sqlite3.Connection, fact: dict, document: dict) -> dict:
    """Import an exact document span into the same fact collection, never as a turn."""
    row = connection.execute("SELECT * FROM companion_documents WHERE document_id=?", (document["document_id"],)).fetchone()
    if row is None or row["status"] == "forgotten" or not row["text"] or row["text"] != document["text"]:
        raise MemoryConflict("文档来源已删除或变化")
    document = dict(row)
    data, automatic = _fact_metadata(fact, document, document=True)
    return _ingest_fact(connection, fact, data, automatic, document, document=True)


def _add_evidence(connection: sqlite3.Connection, memory_id: str, fact: dict, data: dict, source: dict, *, document: bool) -> int:
    if document:
        return connection.execute("INSERT OR IGNORE INTO companion_document_evidence VALUES (?,?,?,?,?,?,?)",
            (memory_id, source["document_id"], fact["evidence"], fact["start"], fact["end"], source["created_at"], data["event_at"])).rowcount
    return connection.execute("INSERT OR IGNORE INTO companion_memory_evidence VALUES (?,?,?,?,?,?,?,?)",
        (memory_id, source["turn_id"], fact["evidence"], fact["start"], fact["end"], source["created_at"], data["event_at"], _now())).rowcount


def _ingest_fact(connection: sqlite3.Connection, fact: dict, data: dict, automatic: bool, origin: dict, *, document: bool = False) -> dict:
    now = _now()
    blocked = connection.execute(
        "SELECT 1 FROM companion_memory_blocks WHERE (kind = 'content' AND fingerprint IN (?,?)) OR (kind = 'fact_key' AND fingerprint = ?)",
        (_fingerprint(data["content"]), _fingerprint(data["retrieval_label"]), _fingerprint(data["fact_key"]) if data["fact_key"] else ""),
    ).fetchone()
    if blocked:
        raise MemoryBlocked("已遗忘的证据不能重新生效")
    identity = {key: data[key] for key in ("category", "subject", "subject_label", "polarity", "condition", "temporal", "retrieval_label")}
    # Temporary states are corroborated only inside their original validity window.
    fact_hash = _fingerprint(json.dumps(identity, ensure_ascii=False, sort_keys=True))
    # A model label alone cannot merge two different exact statements. Require a
    # literal topic anchor as well; non-literal paraphrases remain separate facts.
    anchor = re.sub(r"喜欢|希望|习惯|经常|称呼|叫我|请叫|一直|通常|偶尔|请|我|[\W_]", "", data["retrieval_label"])
    grounded = len(anchor) >= 2 and anchor in data["content"]
    correction = fact.get("correction") is True and bool(re.search(r"以后|改叫|改成|不再|现在.*(?:叫|喜欢)|更正|就叫我|不是.+而是", data["content"]))
    duplicate = connection.execute(
        """SELECT * FROM companion_memories WHERE ((fact_hash = ? AND ? AND instr(content, ?) > 0) OR
        (content_hash = ? AND category = ? AND subject = ? AND subject_label = ? AND polarity = ? AND temporal = ? AND condition = ?))
        AND status IN ('active','pending') AND (? OR status = 'pending')
        AND (expires_at IS NULL OR expires_at > ?) ORDER BY created_at LIMIT 1""",
        (fact_hash, grounded, anchor, _fingerprint(data["content"]), data["category"], data["subject"], data["subject_label"], data["polarity"], data["temporal"], data["condition"], automatic, now),
    ).fetchone()
    if duplicate:
        memory_id, event = duplicate["memory_id"], "CORROBORATE"
        resolved = False
        if automatic and correction and duplicate["validity"] == "disputed":
            peers = connection.execute("SELECT * FROM companion_memories WHERE fact_key = ? AND subject = ? AND subject_label = ? AND condition = ? AND status IN ('active','pending') AND memory_id != ?", (data["fact_key"], data["subject"], data["subject_label"], data["condition"], memory_id)).fetchall()
            answered = bool(duplicate["clarified_at"] or any(row["clarified_at"] for row in peers))
            if answered or not any(_as_dict(row)["locked"] for row in peers):
                for row in peers:
                    _preserve_revision(connection, row)
                    connection.execute("UPDATE companion_memories SET status='archived', validity='historical', version=version+1, updated_at=? WHERE memory_id=?", (now, row["memory_id"]))
                    _record(connection, row["memory_id"])
                connection.execute("UPDATE companion_memories SET status='active', validity='current', conflict_with=NULL, supersedes_id=? WHERE memory_id=?", (peers[0]["memory_id"] if peers else duplicate["conflict_with"], memory_id))
                _invalidate_context(connection, [memory_id, *(row["memory_id"] for row in peers)])
                resolved, event = True, "CORRECT"
        added = _add_evidence(connection, memory_id, fact, data, origin, document=document)
        if added or resolved:
            expires = duplicate["expires_at"]
            if automatic and not _as_dict(duplicate)["locked"] and data["expires_at"]:
                expires = max(expires or "", data["expires_at"])
            connection.execute("UPDATE companion_memories SET last_confirmed_at = MAX(COALESCE(last_confirmed_at,''),?), expires_at=?, updated_at = ?, version = version + 1 WHERE memory_id = ?", (origin["created_at"], expires, now, memory_id))
            _record(connection, memory_id)
            connection.execute("UPDATE companion_memory_state SET epoch = epoch + 1 WHERE singleton = 1")
        return {**_as_dict(connection.execute("SELECT * FROM companion_memories WHERE memory_id = ?", (memory_id,)).fetchone()), "event": event}
    conflicts = []
    if automatic and data["fact_key"] and data["temporal"] == "stable":
        conflicts = connection.execute(
            """SELECT * FROM companion_memories WHERE fact_key = ? AND subject = ? AND subject_label = ?
            AND condition = ? AND temporal = 'stable' AND status IN ('active','pending') AND validity != 'historical'
            AND (? = 'address' OR ? OR polarity != ?)
            AND (expires_at IS NULL OR expires_at > ?)""",
            (data["fact_key"], data["subject"], data["subject_label"], data["condition"], data["fact_key"], correction, data["polarity"], now),
        ).fetchall()
    locked = any(_as_dict(row)["locked"] for row in conflicts)
    answered = any(row["clarified_at"] for row in conflicts)
    event = "ADD" if automatic else "PENDING"
    status = "active" if automatic else "pending"
    supersedes = conflict_with = None
    if conflicts:
        if automatic and correction and (not locked or answered):
            event, supersedes = "CORRECT", conflicts[0]["memory_id"]
            for row in conflicts:
                _preserve_revision(connection, row)
                connection.execute("UPDATE companion_memories SET status = 'archived', validity = 'historical', updated_at = ?, version = version + 1 WHERE memory_id = ?", (now, row["memory_id"]))
                _record(connection, row["memory_id"])
        else:
            event, status, data["validity"] = "CONFLICT", "pending", "disputed"
            conflict_with = conflicts[0]["memory_id"]
            for row in (() if document else conflicts):
                _preserve_revision(connection, row)
                connection.execute("UPDATE companion_memories SET validity = 'disputed', updated_at = ?, version = version + 1 WHERE memory_id = ?", (now, row["memory_id"]))
                _record(connection, row["memory_id"])
        if not document:
            _invalidate_context(connection, [row["memory_id"] for row in conflicts])
    memory_id = str(uuid4())
    source = "document" if document else "local_explicit" if fact.get("source") == "local_explicit" and re.match(r"(?:请)?记住[：:]", origin["user_text"]) else "extracted"
    values = {**data, "memory_id": memory_id, "session_id": None if document else origin["session_id"], "source": source,
              "created_at": now, "updated_at": now, "status": status, "source_turn_id": None if document else origin["turn_id"],
              "evidence": fact["evidence"], "content_hash": _fingerprint(data["content"]), "fact_hash": fact_hash,
              "last_confirmed_at": origin["created_at"], "supersedes_id": supersedes, "conflict_with": conflict_with,
              "conflict_version": connection.execute("SELECT version FROM companion_memories WHERE memory_id=?", (conflict_with,)).fetchone()[0] if conflict_with else None}
    columns = ", ".join('"' + key + '"' for key in values)
    connection.execute(f"INSERT INTO companion_memories ({columns}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
    _add_evidence(connection, memory_id, fact, data, origin, document=document)
    result = _record(connection, memory_id)
    connection.execute("UPDATE companion_memory_state SET epoch = epoch + 1 WHERE singleton = 1")
    return {**result, "event": event}


SUMMARY_KEYS = ("topic", "open_questions", "decisions", "facts")


def render_summary(payload: dict | None, max_chars: int = 600) -> str:
    selected, used = [], 0
    for key in ("open_questions", "decisions", "topic", "facts"):
        for item in (payload or {}).get(key, []):
            text = item["text"]
            if used + len(text) + 1 <= max_chars:
                selected.append(text)
                used += len(text) + 1
    return "\n".join(selected)


def commit_summary(connection: sqlite3.Connection, session_id: str, payload: dict, through_seq: int) -> dict:
    if not isinstance(payload, dict) or set(payload) != set(SUMMARY_KEYS) or type(through_seq) is not int or through_seq < 0:
        raise ValueError("摘要必须包含四类带来源的条目")
    accepted, used = {key: [] for key in SUMMARY_KEYS}, 0
    references = set()
    for key in ("open_questions", "decisions", "topic", "facts"):
        items = payload[key]
        if not isinstance(items, list) or len(items) > 12:
            raise ValueError("摘要条目数量无效")
        for item in items:
            if not isinstance(item, dict) or set(item) != {"text", "turn_ids", "memory_ids"} or not isinstance(item["text"], str) or not 1 <= len(item["text"]) <= 600:
                raise ValueError("摘要条目无效")
            if not all(isinstance(item[name], list) and len(item[name]) <= 12 and all(isinstance(value, str) for value in item[name]) for name in ("turn_ids", "memory_ids")) or not (item["turn_ids"] or item["memory_ids"]):
                raise ValueError("摘要不能没有证据")
            item = {**item, "memory_ids": list(item["memory_ids"])}
            expired_reference = False
            for turn_id in item["turn_ids"]:
                row = connection.execute("SELECT t.* FROM companion_turns t WHERE turn_id = ? AND session_id = ?", (turn_id, session_id)).fetchone()
                if row is None:
                    raise MemoryConflict("摘要引用的原話已不存在")
                _origin(connection, dict(row))
                if "turn_seq" in row.keys() and row["turn_seq"] > through_seq:
                    raise ValueError("摘要不能引用处理边界之后的原话")
                # New facts did not have IDs when the model generated its summary.
                # Attach locally so a temporary state cannot outlive its exact evidence.
                for memory in connection.execute("""SELECT m.* FROM companion_memories m
                    JOIN companion_memory_evidence e ON e.memory_id=m.memory_id
                    WHERE e.turn_id=? AND m.status='active' AND m.validity IN ('current','temporary')""", (turn_id,)):
                    if (key == "facts" or memory["content"] in item["text"] or
                            (memory["expires_at"] and memory["category"] in ("emotion", "physical"))) and memory["memory_id"] not in item["memory_ids"]:
                        if memory["expires_at"] and memory["expires_at"] <= _now():
                            expired_reference = True
                        else:
                            item["memory_ids"].append(memory["memory_id"])
            if expired_reference:
                continue
            if len(item["memory_ids"]) > 12:
                raise ValueError("摘要事实引用过多")
            for memory_id in item["memory_ids"]:
                memory = connection.execute("SELECT expires_at FROM companion_memories WHERE memory_id = ? AND status = 'active' AND (validity IN ('current','temporary') OR (validity = 'historical' AND category = 'event'))", (memory_id,)).fetchone()
                if memory is None:
                    raise MemoryConflict("摘要引用的事实不再有效")
                expired_reference = expired_reference or bool(memory["expires_at"] and memory["expires_at"] <= _now())
            if expired_reference:
                continue
            if used + len(item["text"]) + 1 <= 600:
                accepted[key].append(item)
                used += len(item["text"]) + 1
                references.update(("", turn_id) for turn_id in item["turn_ids"])
                references.update((memory_id, "") for memory_id in item["memory_ids"])
    version = connection.execute("SELECT COALESCE(MAX(version),0) + 1 FROM companion_summaries WHERE session_id = ?", (session_id,)).fetchone()[0]
    connection.execute("UPDATE companion_summaries SET valid = 0 WHERE session_id = ?", (session_id,))
    connection.execute("INSERT INTO companion_summaries VALUES (?, ?, ?, ?, 1, ?)", (session_id, version, json.dumps(accepted, ensure_ascii=False), through_seq, _now()))
    connection.executemany("INSERT INTO companion_summary_refs VALUES (?, ?, ?, ?)", ((session_id, version, memory_id, turn_id) for memory_id, turn_id in references))
    connection.execute("UPDATE companion_sessions SET summary = ?, summary_cursor = ? WHERE session_id = ?", (render_summary(accepted), through_seq, session_id))
    return {"version": version, "through_seq": through_seq, "payload": accepted}


def get_summary_from_connection(connection: sqlite3.Connection, session_id: str) -> dict | None:
    row = connection.execute("SELECT payload_json FROM companion_summaries WHERE session_id=? AND valid=1 ORDER BY version DESC LIMIT 1", (session_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    filtered = {key: [] for key in SUMMARY_KEYS}
    for key in SUMMARY_KEYS:
        for item in payload.get(key, []):
            valid = True
            for memory_id in item["memory_ids"]:
                valid = valid and bool(connection.execute("SELECT 1 FROM companion_memories WHERE memory_id=? AND status='active' AND (validity IN ('current','temporary') OR (validity='historical' AND category='event')) AND (expires_at IS NULL OR expires_at>?)", (memory_id, _now())).fetchone())
            for turn_id in item["turn_ids"]:
                source = connection.execute("SELECT * FROM companion_turns WHERE turn_id=? AND session_id=?", (turn_id, session_id)).fetchone()
                if source is None:
                    valid = False
                    continue
                try:
                    _origin(connection, dict(source))
                except MemoryConflict:
                    valid = False
                if not item["memory_ids"]:
                    spoken = datetime.fromisoformat(source["created_at"])
                    now = datetime.fromisoformat(_now())
                    if re.search(r"今天|今晚|今日|现在|这会儿", item["text"]):
                        valid = valid and spoken.astimezone(timezone(timedelta(hours=8))).date() == now.astimezone(timezone(timedelta(hours=8))).date()
                    elif re.search(r"最近|这几天|这阵子|暂时|近来", item["text"]):
                        valid = valid and now < spoken + timedelta(days=7)
            if valid:
                filtered[key].append(item)
    return filtered


def get_summary(db_path: Path, session_id: str) -> dict | None:
    with closing(_connect(db_path)) as connection:
        return get_summary_from_connection(connection, session_id)


def take_clarification(db_path: Path, message: str) -> dict | None:
    """Claim one relevant uncertainty exactly once; never asks via admin UI."""
    terms = _terms(message)
    with closing(_connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute("SELECT * FROM companion_memories WHERE status = 'pending' AND clarified_at IS NULL AND (expires_at IS NULL OR expires_at > ?) ORDER BY (validity = 'disputed') DESC, updated_at LIMIT 40", (_now(),)).fetchall()
        for row in rows:
            if not any(term in row["content"] for term in terms) and not (row["category"] == "address" and re.search(r"称呼|叫我|名字", message)):
                continue
            connection.execute("UPDATE companion_memories SET clarified_at = ? WHERE memory_id = ?", (_now(), row["memory_id"]))
            if not row["conflict_with"]:
                question = f"您说的“{row['content']}”，是您自己的想法，还是别人的呢？" if row["subject"] == "unknown" and len(row["content"]) <= 60 else "关于这件事，您愿意再说说现在的想法吗？"
                return {"memory_id": row["memory_id"], "question": question}
            previous = connection.execute("SELECT content FROM companion_memories WHERE memory_id = ?", (row["conflict_with"],)).fetchone()
            choices = [previous[0] if previous else "之前的说法", row["content"]]
            if row["category"] == "address":
                choices = [(re.search(r"叫我([^。！？!?，,]{1,24})", text).group(1) if re.search(r"叫我([^。！？!?，,]{1,24})", text) else text) for text in choices]
            question = f"现在您希望我按“{choices[0]}”，还是“{choices[1]}”来记住呢？" if all(len(value) <= 80 for value in choices) else "关于这件事，您愿意告诉我现在的想法吗？"
            return {"memory_id": row["memory_id"], "question": question}
    return None


def _terms(message: str) -> list[str]:
    terms = []
    for segment in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", message.casefold()):
        candidates = [segment] if segment.isascii() else [
            segment[index:index + size] for index in range(len(segment) - 1)
            for size in (3, 2) if index + size <= len(segment)
        ]
        for candidate in candidates:
            if len(candidate) >= 2:
                terms.append(candidate)
    terms = list(dict.fromkeys(terms))
    if len(terms) > 64:
        # Cover the whole input and keep the final topic intact; no head-only truncation.
        indices = {round(index * (len(terms) - 1) / 47) for index in range(48)}
        indices.update(range(len(terms) - 16, len(terms)))
        terms = [terms[index] for index in sorted(indices)]
    return terms


def _scene_categories(message: str) -> tuple[str, ...]:
    # ponytail: explicit activity/companionship requests only; extend with failing
    # synthetic examples, not unbounded associations or another model request.
    if re.search(r"女儿|儿子|老伴|他|她", message) and not re.search(r"我|咱", message):
        return ()
    if re.search(r"(?:做|玩|安排)(?:点|些|个)?(?:什么|啥)|(?:有什么|推荐|想找).{0,6}活动|想(?:出去|出门|外出)", message):
        return ("physical", "interest")
    if re.search(r"陪我|陪陪我|陪着我|聊(?:点|些)?什么|说说话|不知道和你聊什么", message):
        return ("emotion", "interest")
    return ()


def select_memories(db_path: Path, message: str, limit: int = 5, max_chars: int = 1200, *, exclude_core: bool = False) -> list[dict]:
    """Bounded relevant facts and core communication constraints; never cut a fact."""
    limit = min(max(0, limit), 8)
    max_chars = min(max(0, max_chars), 1200)
    if not limit or not max_chars:
        return []
    terms = _terms(message)
    scene = _scene_categories(message)
    now = _now()
    eligible = "m.status = 'active' AND (m.validity IN ('current','temporary') OR (m.validity = 'historical' AND m.category = 'event')) AND (m.expires_at IS NULL OR m.expires_at > ?)"
    if exclude_core:
        eligible += " AND NOT (m.subject='self' AND m.category IN ('address','preference'))"
    with closing(_connect(db_path)) as connection:
        contextual = []
        for category in scene:
            contextual.extend(connection.execute(
                f"""SELECT m.* FROM companion_memories m WHERE {eligible} AND m.subject='self'
                AND m.category=? ORDER BY m.pinned DESC,m.updated_at DESC,m.memory_id LIMIT 2""", (now, category)
            ).fetchall())
        core = connection.execute(
            f"SELECT m.* FROM companion_memories m WHERE {eligible} AND (m.pinned = 1 OR (? = 0 AND m.category IN ('address','preference'))) ORDER BY m.pinned DESC, m.updated_at DESC LIMIT 5", (now, int(exclude_core)),
        ).fetchall()
        relevant = []
        if terms:
            fts_terms = [term for term in terms if len(term) >= 3]
            if fts_terms:
                query = " OR ".join('"' + term + '"' for term in fts_terms)
                relevant = connection.execute(
                    f"""SELECT m.* FROM companion_memory_fts JOIN companion_memories m
                    ON m.memory_id = companion_memory_fts.memory_id
                    WHERE companion_memory_fts MATCH ? AND {eligible}
                    ORDER BY bm25(companion_memory_fts), m.pinned DESC LIMIT 30""", (query, now),
                ).fetchall()
            # ponytail: bounded bigram LIKE covers short Chinese; add a tokenizer only
            # when this scan becomes measurable with a real, larger personal library.
            clauses = " OR ".join("(m.content || ' ' || m.retrieval_label) LIKE ? ESCAPE '\\'" for _ in terms)
            relevant.extend(connection.execute(
                f"SELECT m.* FROM companion_memories m WHERE {eligible} AND ({clauses}) ORDER BY m.pinned DESC, m.updated_at DESC LIMIT 60",
                (now, *("%" + term + "%" for term in terms)),
            ).fetchall())
    candidates = {row["memory_id"]: _as_dict(row) for row in relevant}
    ranked = sorted(candidates.values(), key=lambda item: (
        sum(len(term) for term in terms if term in (item["content"] + " " + item["retrieval_label"]).casefold()), item["pinned"], item["updated_at"]
    ), reverse=True)
    # Keep a relevance slot even when only one or two facts fit the result count.
    # Reserve space for explicit constraints when an indirect request has no
    # shared words. Conditions and source remain intact for the normal prompt.
    ordered = [*ranked[:1], *(_as_dict(row) for row in contextual),
               *(_as_dict(row) for row in core), *ranked[1:]]
    selected, seen, used = [], set(), 0
    for item in ordered:
        if item["memory_id"] in seen or used + len(item["content"]) > max_chars:
            continue
        selected.append(item)
        seen.add(item["memory_id"])
        used += len(item["content"])
        if len(selected) == limit:
            break
    return selected


def select_core_memories(db_path: Path, message: str) -> list[dict]:
    """Core constraints are not subject to the optional five-fact relevance limit.

    Keep exact conditions (e.g. evening-only) for application by the prompt, rather
    than guessing the user's current situation from a wall clock or keyword.
    """
    with closing(_connect(db_path)) as connection:
        return [_as_dict(row) for row in connection.execute(
            """SELECT * FROM companion_memories WHERE status='active' AND subject='self'
            AND validity IN ('current','temporary') AND category IN ('address','preference')
            AND (expires_at IS NULL OR expires_at>?)
            ORDER BY (category='address') DESC, pinned DESC, created_at, memory_id""", (_now(),)
        )]


def get_profile(db_path: Path) -> dict:
    with closing(_connect(db_path)) as connection:
        connection.execute("BEGIN")
        memories = [_as_dict(row) for row in connection.execute("""SELECT * FROM companion_memories
            WHERE status='active' AND validity IN ('current','temporary') AND (expires_at IS NULL OR expires_at>?)
            ORDER BY pinned DESC,updated_at DESC,memory_id""", (_now(),))]
        epoch = _epoch(connection)
    return {"groups": {category: [item for item in memories if item["category"] == category] for category in CATEGORIES}, "memory_count": len(memories), "epoch": epoch}


def get_status(db_path: Path) -> dict:
    with closing(_connect(db_path)) as connection:
        counts = {status: 0 for status in STATUSES}
        counts.update({row[0]: row[1] for row in connection.execute("SELECT status, COUNT(*) FROM companion_memories GROUP BY status")})
        expired = connection.execute("SELECT COUNT(*) FROM companion_memories WHERE status = 'active' AND expires_at <= ?", (_now(),)).fetchone()[0]
        disputed = connection.execute("SELECT COUNT(*) FROM companion_memories WHERE validity = 'disputed' AND status != 'deleted'").fetchone()[0]
        available = connection.execute("SELECT COUNT(*) FROM companion_memories WHERE status = 'active' AND validity IN ('current','temporary') AND (expires_at IS NULL OR expires_at > ?)", (_now(),)).fetchone()[0]
        return {"epoch": _epoch(connection), "counts": counts, **counts, "expired": expired, "disputed": disputed, "available": available, "storage": "local"}
