"""Single-process SQLite durability, validated snapshots and independent revocations.

Backup copies are made through SQLite, never by copying a live database file:
https://docs.python.org/3.12/library/sqlite3.html#sqlite3.Connection.backup
https://www.sqlite.org/pragma.html#pragma_synchronous
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


class StorageError(RuntimeError):
    """Persistence is unavailable; do not acknowledge unsaved data."""


# ponytail: one process and one maintenance lock; use process coordination before scaling.
_LOCK = threading.RLock()
_FAULTS: dict[str, str] = {}


def _time(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _default_path() -> Path:
    local = os.getenv("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / ".local" / "state"
    return (base / "Huning" / "runtime" / "huning.db").resolve()


def resolve_database_path(explicit: str | Path | None = None) -> Path:
    configured = explicit if explicit is not None else os.getenv("HUNING_DB_PATH")
    return Path(configured).expanduser().resolve() if configured else _default_path()


def _ledger_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".revocations.sqlite3")


def _backup_dir(db_path: Path) -> Path:
    if db_path == _default_path():
        return db_path.parent.parent / "backups"
    return db_path.with_name(db_path.name + ".backups")


def connect(db_path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    """FULL is connection-specific; application connections should reuse this helper."""
    path = Path(db_path).resolve()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5) if readonly else sqlite3.connect(path, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if not readonly:
            connection.execute("PRAGMA synchronous = FULL")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _integrity(path: Path) -> None:
    if not path.exists() or not path.stat().st_size:
        raise StorageError("数据库缺失或为空；未创建替代空库")
    with closing(connect(path)) as connection:
        if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
            raise StorageError("数据库完整性校验失败；请停止写入并恢复已验证快照")


def _state(connection: sqlite3.Connection) -> dict | None:
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'companion_storage_state'").fetchone():
        return None
    row = connection.execute("SELECT * FROM companion_storage_state WHERE singleton = 1").fetchone()
    return dict(row) if row else None


def _digest(seq: int, previous: str, payload: str) -> str:
    return hashlib.sha256(f"{seq}\n{previous}\n{payload}".encode()).hexdigest()


def _validate_entries(entries: list[dict]) -> list[dict]:
    if not isinstance(entries, list):
        raise ValueError("撤销记录必须是列表")
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("撤销记录格式无效")
        kind = entry.get("kind")
        key = {"memory": "memory_id", "turn": "turn_id", "document": "document_id"}.get(kind, "fingerprint")
        value = entry.get(key)
        if kind not in ("memory", "turn", "document", "document_hash", "content", "fact_key") or set(entry) != {"kind", key}:
            raise ValueError("撤销记录包含未知字段")
        if not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValueError("撤销标识无效")
        if key == "fingerprint" and not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("撤销指纹无效")
        result.append({"kind": kind, key: value})
    return result


def _read_ledger(db_path: Path, *, instance_id: str | None = None, minimum_seq: int = 0) -> tuple[dict, list[tuple[int, list[dict]]]]:
    path = _ledger_path(db_path)
    _integrity(path)
    with closing(connect(path, readonly=True)) as connection:
        meta_row = connection.execute("SELECT * FROM ledger_state WHERE singleton = 1").fetchone()
        if meta_row is None:
            raise StorageError("独立撤销记录缺少身份标记")
        meta = dict(meta_row)
        if instance_id is not None and instance_id != meta["instance_id"]:
            raise StorageError("快照与撤销记录不属于同一数据库")
        previous = ""
        batches = []
        for expected, row in enumerate(connection.execute("SELECT * FROM revocations ORDER BY seq"), 1):
            if row["seq"] != expected or row["previous_hash"] != previous or row["entry_hash"] != _digest(expected, previous, row["payload"]):
                raise StorageError("撤销记录序号或校验链损坏；旧记忆禁止开放")
            batches.append((expected, _validate_entries(json.loads(row["payload"]))))
            previous = row["entry_hash"]
        if meta["head_seq"] != len(batches) or meta["head_hash"] != previous or meta["head_seq"] < minimum_seq:
            raise StorageError("撤销记录缺失或被截断；旧记忆禁止开放")
        return meta, batches


def _create_ledger(db_path: Path, instance_id: str) -> None:
    path = _ledger_path(db_path)
    if path.exists():
        raise StorageError("已有撤销记录，禁止覆盖")
    with closing(connect(path)) as connection, connection:
        connection.execute("PRAGMA journal_mode = DELETE")
        connection.executescript("""
            CREATE TABLE ledger_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                instance_id TEXT NOT NULL, head_seq INTEGER NOT NULL DEFAULT 0,
                head_hash TEXT NOT NULL DEFAULT '', maintenance_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE revocations (
                seq INTEGER PRIMARY KEY, payload TEXT NOT NULL, previous_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL, created_at TEXT NOT NULL
            );
        """)
        connection.execute("INSERT INTO ledger_state(singleton, instance_id) VALUES(1, ?)", (instance_id,))


def _record_fault(db_path: Path, error: BaseException) -> StorageError:
    # Do not expose paths, input text or SQL details in the management API.
    message = str(error) if isinstance(error, StorageError) else "存储维护失败；可能是空间不足、权限或数据库故障，请检查后重试"
    _FAULTS[str(db_path)] = message
    return StorageError(message)


def _copy_database(source: Path, destination: Path) -> None:
    """Destination must be a new staging/snapshot path, not the running database."""
    if destination.exists():
        raise StorageError("快照目标已经存在，未覆盖")
    _integrity(source)
    with closing(connect(source, readonly=True)) as original, closing(connect(destination)) as copy:
        original.backup(copy, pages=256)
    _integrity(destination)
    with destination.open("r+b") as stream:
        os.fsync(stream.fileno())


def _staging_path(directory: Path, prefix: str) -> Path:
    descriptor, filename = tempfile.mkstemp(prefix=prefix, suffix=".sqlite3", dir=directory)
    os.close(descriptor)
    path = Path(filename)
    path.unlink()  # Only our just-created empty staging file; backup requires a new target.
    return path


def _migrate(old_path: Path, db_path: Path) -> None:
    staging = _staging_path(db_path.parent, ".huning-migrate-")
    try:
        _copy_database(old_path, staging)
        with closing(connect(staging, readonly=True)) as connection:
            existing = _state(connection)
        if existing:
            _read_ledger(old_path, instance_id=existing["instance_id"], minimum_seq=existing["revoked_seq"])
            _copy_database(_ledger_path(old_path), _ledger_path(db_path))
        os.replace(staging, db_path)
    finally:
        if staging.exists():
            staging.unlink()


def initialize_storage(db_path: str | Path, *, legacy_path: str | Path | None = None, now: datetime | None = None) -> dict:
    """Validate before schema migration. Call replay_revocations after memory migration."""
    path = Path(db_path).resolve()
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                if _ledger_path(path).exists():
                    raise StorageError("运行数据库缺失但撤销记录仍在；请恢复快照，不可创建空库")
                legacy = Path(legacy_path).resolve() if legacy_path else Path(__file__).resolve().parents[1] / "data" / "huning.db"
                if path == _default_path() and legacy.exists() and legacy != path:
                    _migrate(legacy, path)
            if path.exists():
                _integrity(path)
            with closing(connect(path)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                existing = _state(connection)
                if existing is None:
                    if _ledger_path(path).exists():
                        raise StorageError("数据库身份缺失但撤销记录存在；需人工检查迁移状态")
                    instance_id = str(uuid4())
                    _create_ledger(path, instance_id)
                    connection.execute("""CREATE TABLE IF NOT EXISTS companion_storage_state (
                        singleton INTEGER PRIMARY KEY CHECK(singleton = 1), instance_id TEXT NOT NULL,
                        revoked_seq INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)""")
                    connection.execute("INSERT INTO companion_storage_state VALUES(1, ?, 0, ?)", (instance_id, _time(now).isoformat()))
                else:
                    _read_ledger(path, instance_id=existing["instance_id"], minimum_seq=existing["revoked_seq"])
            _write_maintenance(path, last_integrity_check=_time(now).isoformat())
            _FAULTS.pop(str(path), None)
            return get_storage_status(path)
        except (sqlite3.Error, OSError, ValueError, StorageError) as error:
            raise _record_fault(path, error) from error


def ensure_storage(db_path: str | Path) -> None:
    """Bootstrap standalone memory CRUD before it opens its write transaction."""
    path = Path(db_path).resolve()
    with closing(connect(path, readonly=True)) as connection:
        initialized = _state(connection)
    if initialized is None:
        initialize_storage(path)


def append_revocations(db_path: str | Path, entries: list[dict]) -> int:
    """Commit hashes/IDs independently BEFORE the fact deletion transaction commits."""
    path = Path(db_path).resolve()
    values = _validate_entries(entries)
    with _LOCK:
        try:
            with closing(connect(path, readonly=True)) as connection:
                state = _state(connection)
            if state is None:
                raise StorageError("删除前尚未初始化可靠存储")
            meta, _ = _read_ledger(path, instance_id=state["instance_id"], minimum_seq=state["revoked_seq"])
            if not values:
                return meta["head_seq"]
            seq = meta["head_seq"] + 1
            payload = json.dumps(values, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            digest = _digest(seq, meta["head_hash"], payload)
            with closing(connect(_ledger_path(path))) as ledger, ledger:
                ledger.execute("BEGIN IMMEDIATE")
                ledger.execute("INSERT INTO revocations VALUES(?, ?, ?, ?, ?)", (seq, payload, meta["head_hash"], digest, _time().isoformat()))
                ledger.execute("UPDATE ledger_state SET head_seq = ?, head_hash = ? WHERE singleton = 1", (seq, digest))
            return seq
        except (sqlite3.Error, OSError, ValueError, StorageError) as error:
            raise _record_fault(path, error) from error


def mark_revocations_applied(connection: sqlite3.Connection, seq: int) -> None:
    connection.execute("UPDATE companion_storage_state SET revoked_seq = MAX(revoked_seq, ?) WHERE singleton = 1", (seq,))


def _replay(connection: sqlite3.Connection, batches: list[tuple[int, list[dict]]], *, after: int) -> None:
    from app.local_memory import apply_revocations

    for seq, entries in batches:
        if seq > after:
            apply_revocations(connection, entries)
            mark_revocations_applied(connection, seq)


def replay_revocations(db_path: str | Path) -> dict:
    """Finish a forget interrupted after ledger commit; run before exposing memory."""
    path = Path(db_path).resolve()
    with _LOCK:
        try:
            with closing(connect(path)) as connection, connection:
                state = _state(connection)
                if state is None:
                    raise StorageError("存储身份尚未初始化")
                _, batches = _read_ledger(path, instance_id=state["instance_id"], minimum_seq=state["revoked_seq"])
                connection.execute("BEGIN IMMEDIATE")
                _replay(connection, batches, after=state["revoked_seq"])
            return get_storage_status(path)
        except (sqlite3.Error, OSError, ValueError, StorageError) as error:
            raise _record_fault(path, error) from error


def _write_maintenance(db_path: Path, **updates) -> None:
    with closing(connect(_ledger_path(db_path))) as connection, connection:
        row = connection.execute("SELECT maintenance_json FROM ledger_state WHERE singleton = 1").fetchone()
        data = json.loads(row[0])
        data.update(updates)
        connection.execute("UPDATE ledger_state SET maintenance_json = ? WHERE singleton = 1", (json.dumps(data, ensure_ascii=False),))


def get_storage_status(db_path: str | Path) -> dict:
    path = Path(db_path).resolve()
    result = {"healthy": False, "maintenance_error": _FAULTS.get(str(path)), "backup_rpo_seconds": 3600,
              "backup_scope": "same_disk", "journal_mode": "delete", "synchronous": "FULL"}
    try:
        with closing(connect(path, readonly=True)) as connection:
            state = _state(connection)
        if state is None:
            result["maintenance_error"] = "可靠存储尚未初始化"
            return result
        with closing(connect(_ledger_path(path), readonly=True)) as ledger:
            meta = ledger.execute("SELECT * FROM ledger_state WHERE singleton = 1").fetchone()
        if meta is None or meta["instance_id"] != state["instance_id"] or meta["head_seq"] < state["revoked_seq"]:
            raise StorageError("撤销记录缺失或身份不匹配")
        result.update(json.loads(meta["maintenance_json"]))
        result["revocations_pending"] = meta["head_seq"] - state["revoked_seq"]
        result["healthy"] = not result["maintenance_error"] and not result["revocations_pending"]
        return result
    except (sqlite3.Error, OSError, ValueError, StorageError):
        result["maintenance_error"] = result["maintenance_error"] or "无法读取可靠存储状态；旧记忆禁止开放"
        return result


def _signature(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def maintenance(db_path: str | Path, *, now: datetime | None = None, force: bool = False) -> dict:
    """Called by the app worker; idle databases do not generate redundant snapshots."""
    path, current = Path(db_path).resolve(), _time(now)
    with _LOCK:
        try:
            status = get_storage_status(path)
            if status.get("revocations_pending"):
                raise StorageError("撤销记录尚未应用；暂停快照并等待启动恢复")
            last_check = status.get("last_integrity_check")
            if force or not last_check or (current - datetime.fromisoformat(last_check)).total_seconds() >= 86400:
                _integrity(path)
                with closing(connect(path, readonly=True)) as connection:
                    state = _state(connection)
                _read_ledger(path, instance_id=state["instance_id"], minimum_seq=state["revoked_seq"])
                _write_maintenance(path, last_integrity_check=current.isoformat())
            signature = _signature(path)
            last_backup = status.get("last_backup_at")
            due = not last_backup or (current - datetime.fromisoformat(last_backup)).total_seconds() >= 3600
            if force or (due and signature != status.get("last_backup_signature")):
                with closing(connect(path, readonly=True)) as connection:
                    state = _state(connection)
                folder = _backup_dir(path)
                folder.mkdir(parents=True, exist_ok=True)
                prefix = state["instance_id"]
                stamp = current.strftime("%Y%m%dT%H%M%S%fZ")
                target = folder / f"{prefix}-hourly-{stamp}.sqlite3"
                staging = _staging_path(folder, ".huning-backup-")
                try:
                    _copy_database(path, staging)
                    os.replace(staging, target)
                finally:
                    if staging.exists():
                        staging.unlink()
                day = current.strftime("%Y%m%d")
                daily = folder / f"{prefix}-daily-{day}.sqlite3"
                if not daily.exists():
                    daily_staging = _staging_path(folder, ".huning-daily-")
                    try:
                        _copy_database(target, daily_staging)
                        os.replace(daily_staging, daily)
                    finally:
                        if daily_staging.exists():
                            daily_staging.unlink()
                # Restrict pruning to this identity's validated snapshot names.
                for kind, keep in (("hourly", 24), ("daily", 7)):
                    snapshots = sorted(folder.glob(f"{prefix}-{kind}-*.sqlite3"), reverse=True)
                    for old in snapshots[keep:]:
                        if old.resolve().parent != folder.resolve() or old.is_symlink():
                            raise StorageError("快照清理路径异常，未删除")
                        old.unlink()
                _write_maintenance(path, last_backup_at=current.isoformat(), last_backup_signature=signature,
                                   last_backup_name=target.name, hourly_snapshots=len(list(folder.glob(f"{prefix}-hourly-*.sqlite3"))),
                                   daily_snapshots=len(list(folder.glob(f"{prefix}-daily-*.sqlite3"))))
            _FAULTS.pop(str(path), None)
            return get_storage_status(path)
        except (sqlite3.Error, OSError, ValueError, StorageError) as error:
            _record_fault(path, error)
            return get_storage_status(path)


def restore_snapshot(db_path: str | Path, snapshot: str | Path, *, service_stopped: bool = False) -> dict:
    """Offline restore only. Reapply the latest independent ledger before promotion."""
    path, source = Path(db_path).resolve(), Path(snapshot).resolve()
    if not service_stopped:
        raise StorageError("恢复前必须停止服务，并明确传入 service_stopped=True")
    with _LOCK:
        staging = None
        try:
            if source == path:
                raise StorageError("恢复来源不能是运行数据库本身")
            _integrity(source)
            with closing(connect(source, readonly=True)) as connection:
                state = _state(connection)
            if state is None:
                raise StorageError("快照缺少可靠撤销身份，不开放旧记忆")
            minimum = state["revoked_seq"]
            if path.exists():
                try:
                    with closing(connect(path, readonly=True)) as connection:
                        live_state = _state(connection)
                    if live_state and live_state["instance_id"] != state["instance_id"]:
                        raise StorageError("恢复来源不属于当前运行数据库")
                    if live_state:
                        minimum = max(minimum, live_state["revoked_seq"])
                except sqlite3.DatabaseError:
                    pass  # A corrupt runtime is recoverable only with the intact independent ledger.
            _, batches = _read_ledger(path, instance_id=state["instance_id"], minimum_seq=minimum)
            staging = _staging_path(path.parent, ".huning-restore-")
            _copy_database(source, staging)
            with closing(connect(staging)) as connection, connection:
                connection.execute("BEGIN IMMEDIATE")
                _replay(connection, batches, after=state["revoked_seq"])
            _integrity(staging)
            with staging.open("r+b") as stream:
                os.fsync(stream.fileno())
            # An old hot journal must never be replayed onto the restored database.
            # Preserve the failed runtime and its sidecars together for inspection.
            quarantine = path.with_name(path.name + f".before-restore-{uuid4()}")
            moved = []
            try:
                for suffix in ("-journal", "-wal", "-shm", ""):
                    old = Path(str(path) + suffix)
                    if old.exists():
                        kept = Path(str(quarantine) + suffix)
                        os.replace(old, kept)
                        moved.append((old, kept))
                os.replace(staging, path)
            except OSError:
                for old, kept in reversed(moved):
                    os.replace(kept, old)
                raise
            _write_maintenance(path, last_restore_at=_time().isoformat(), last_backup_signature=None,
                               pre_restore_copy=quarantine.name if moved else None)
            _FAULTS.pop(str(path), None)
            return get_storage_status(path)
        except (sqlite3.Error, OSError, ValueError, StorageError) as error:
            raise _record_fault(path, error) from error
        finally:
            if staging and staging.exists():
                staging.unlink()
