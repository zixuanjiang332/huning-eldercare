"""Local document parsing and durable staging on the existing organizer worker."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import local_memory, storage

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 50_000
CHUNK_CHARS = 2000
MAX_BLOCK_CHARS = 6000


class DocumentError(ValueError):
    """A fixed, public error code; never expose parser errors or document text."""

    def __init__(self, code: str):
        self.code = code
        self.status_code = 404 if code == "import_not_found" else 409 if code in ("import_not_retryable", "document_forgotten") else 422
        self.message = {
            "invalid_filename": "文件名无效。", "empty_document": "文档没有可读取的文字。",
            "file_too_large": "文件不能超过10MB。", "text_too_long": "文档文字不能超过5万字。",
            "block_too_large": "单段或表格行过长，请分段后导入。",
            "unsupported_text_encoding": "请将文本另存为UTF-8或Unicode编码。",
            "unsupported_file_type": "请选择Word、PDF或TXT文件。",
            "document_too_complex": "文档过于复杂，请另存为简洁文档。",
            "invalid_document": "无法读取文档，请检查文件。", "encrypted_pdf": "请先解除PDF密码保护。",
            "scanned_pdf": "请使用可复制文字的PDF。", "import_not_found": "导入记录不存在。",
            "multiple_people": "检测到多人资料，请只保留当前老人的档案。",
            "import_not_retryable": "该文档暂时无法重试。",
            "document_forgotten": "这份文档已被遗忘，不能重新导入。",
        }.get(code, "文档整理未完成，请稍后重试。")
        super().__init__(self.message)


DocumentImportError = DocumentError


def initialize_documents(connection: sqlite3.Connection) -> None:
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS companion_documents (
            document_id TEXT PRIMARY KEY, filename TEXT NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE, text TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            chunk_count INTEGER NOT NULL, completed_chunks INTEGER NOT NULL DEFAULT 0,
            imported_count INTEGER NOT NULL DEFAULT 0, conflict_count INTEGER NOT NULL DEFAULT 0,
            expected_manual_revision INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT,
            lease_id TEXT, error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_companion_documents_due
            ON companion_documents(status,next_attempt_at);
        CREATE TABLE IF NOT EXISTS companion_document_chunks (
            document_id TEXT NOT NULL REFERENCES companion_documents(document_id) ON DELETE CASCADE,
            chunk_index INTEGER NOT NULL, text TEXT NOT NULL,
            start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
            result_json TEXT, PRIMARY KEY(document_id,chunk_index)
        );
        CREATE TABLE IF NOT EXISTS companion_document_blocks (
            fingerprint TEXT PRIMARY KEY, created_at TEXT NOT NULL
        );
    """)
    if "conflict_count" not in {row[1] for row in connection.execute("PRAGMA table_info(companion_documents)")}:
        connection.execute("ALTER TABLE companion_documents ADD COLUMN conflict_count INTEGER NOT NULL DEFAULT 0")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(companion_documents)")}
    if "locations_json" not in {row[1] for row in connection.execute("PRAGMA table_info(companion_document_chunks)")}:
        connection.execute("ALTER TABLE companion_document_chunks ADD COLUMN locations_json TEXT NOT NULL DEFAULT '[]'")
    if "expected_memory_epoch" in columns and "expected_manual_revision" not in columns:
        connection.execute("ALTER TABLE companion_documents RENAME COLUMN expected_memory_epoch TO expected_manual_revision")
        connection.execute("""UPDATE companion_document_chunks SET result_json=NULL WHERE document_id IN
            (SELECT document_id FROM companion_documents WHERE status NOT IN ('completed','forgotten'))""")
        connection.execute("""UPDATE companion_documents SET expected_manual_revision=?,completed_chunks=0,error='memory_changed'
            WHERE status NOT IN ('completed','forgotten')""", (local_memory._manual_revision(connection),))
    # Only called at startup: an interrupted provider call must not claim completion.
    connection.execute("UPDATE companion_documents SET status='queued',lease_id=NULL,error='interrupted' WHERE status='processing'")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _blocks(filename: str, data: bytes) -> list[tuple[str, str]]:
    suffix = Path(filename).suffix.lower()
    if suffix == ".txt":
        try:
            text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeError as exc:
            raise DocumentError("unsupported_text_encoding") from exc
        return [(line, f"第{index}行") for index, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1)]
    if suffix == ".docx":
        from docx import Document
        from docx.table import Table

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.infolist()) > 5000 or sum(item.file_size for item in archive.infolist()) > 64 * 1024 * 1024:
                raise DocumentError("document_too_complex")
            if "word/document.xml" not in archive.namelist():
                raise DocumentError("invalid_document")
        result = []
        document = Document(io.BytesIO(data))
        paragraph, table = 0, 0
        for item in document.iter_inner_content():
            if isinstance(item, Table):
                table += 1
                rows = list(item.rows)
                if rows and rows[0].cells:
                    headers = [cell.text.strip() for cell in rows[0].cells]
                    for column, header in enumerate(headers):
                        if header in ("姓名", "老人姓名", "住户", "住户姓名", "档案对象"):
                            people = {row.cells[column].text.strip() for row in rows[1:] if column < len(row.cells)} - {""}
                            if len(people) > 1:
                                raise DocumentError("multiple_people")
                for index, row in enumerate(rows, 1):
                    # Merged columns repeat the same XML cell in row.cells.
                    cells = {cell._tc: cell.text.replace("\n", " ") for cell in row.cells}
                    result.append((" | ".join(cells.values()), f"表{table}第{index}行"))
            else:
                paragraph += 1
                result.append((item.text, f"第{paragraph}段"))
        return result
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise DocumentError("encrypted_pdf")
        result, count = [], 0
        for page_number, page in enumerate(reader.pages, 1):
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > 8 * 1024 * 1024:
                raise DocumentError("document_too_complex")
            text = page.extract_text() or ""
            # Reject mixed scans instead of silently importing only their text pages.
            resources = page.get("/Resources")
            resources = resources.get_object() if resources is not None else {}
            if not text.strip() and resources.get("/XObject"):
                raise DocumentError("scanned_pdf")
            count += len(text)
            if count > MAX_TEXT_CHARS:
                raise DocumentError("text_too_long")
            result.extend((part, f"第{page_number}页第{index}段") for index, part in enumerate(re.split(r"\n\s*\n", text), 1))
        if not any(part.strip() for part, _ in result):
            raise DocumentError("scanned_pdf")
        return result
    raise DocumentError("unsupported_file_type")


def parse_document(filename: str, data: bytes) -> tuple[str, list[dict]]:
    from app.companion import redact_sensitive_text

    if not isinstance(filename, str) or not filename.strip() or len(filename) > 200 or any(ord(char) < 32 for char in filename):
        raise DocumentError("invalid_filename")
    if not isinstance(data, bytes) or not data:
        raise DocumentError("empty_document")
    if len(data) > MAX_FILE_BYTES:
        raise DocumentError("file_too_large")
    try:
        blocks = _blocks(filename, data)
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError("invalid_document") from exc
    normalized = []
    for block, location in blocks:
        block = block.strip()
        if not block:
            continue
        if "\x00" in block:
            raise DocumentError("invalid_document")
        if len(block) > MAX_BLOCK_CHARS:
            raise DocumentError("block_too_large")
        normalized.append((redact_sensitive_text(block)[0], location))
    text = "\n\n".join(block for block, _ in normalized)
    if not text:
        raise DocumentError("empty_document")
    if len(text) > MAX_TEXT_CHARS:
        raise DocumentError("text_too_long")
    chunks, locations, start, end = [], [], 0, 0
    for block, location in normalized:
        block_end = end + len(block)
        if end > start and block_end - start > CHUNK_CHARS:
            previous_end = end - 2
            chunks.append({"text": text[start:previous_end], "start_offset": start, "end_offset": previous_end, "locations": locations})
            start = end
            locations = []
        locations.append({"start": end, "end": block_end, "label": location})
        end = block_end + 2
    chunks.append({"text": text[start:], "start_offset": start, "end_offset": len(text), "locations": locations})
    return text, chunks


def document_evidence(connection: sqlite3.Connection, memory_id: str) -> list[dict]:
    rows = [dict(row) for row in connection.execute("""SELECT document_id,quote,start,end,recorded_at,event_at
        FROM companion_document_evidence WHERE memory_id=? ORDER BY recorded_at,document_id,start""", (memory_id,))]
    for row in rows:
        document = connection.execute("SELECT filename FROM companion_documents WHERE document_id=?", (row["document_id"],)).fetchone()
        row["filename"] = document[0] if document else "文档"
        row["locations"] = [location for chunk in connection.execute("""SELECT locations_json FROM companion_document_chunks
            WHERE document_id=? AND start_offset<? AND end_offset>? ORDER BY chunk_index""", (row["document_id"], row["end"], row["start"]))
            for location in json.loads(chunk[0]) if location["start"] < row["end"] and location["end"] > row["start"]]
    return rows


def _public(row: sqlite3.Row | dict, connection: sqlite3.Connection | None = None, *, details: bool = False) -> dict:
    item = {key: row[key] for key in ("document_id", "filename", "status", "chunk_count", "completed_chunks", "imported_count", "conflict_count", "error", "created_at", "updated_at")}
    if connection is not None and item["status"] == "completed":
        facts = [dict(fact) for fact in connection.execute("""SELECT DISTINCT m.memory_id,m.content,m.category,m.version,m.status,m.updated_at,m.event_at
            FROM companion_memories m JOIN companion_document_evidence e USING(memory_id)
            WHERE e.document_id=? AND m.status IN ('active','pending')""", (item["document_id"],))]
        item["imported_count"] = sum(fact["status"] == "active" for fact in facts)
        conflicts = [fact for fact in facts if fact["status"] == "pending"]
        item["conflict_count"] = len(conflicts)
        if details:
            item["conflicts"] = [{**fact, "document_evidence": document_evidence(connection, fact["memory_id"])} for fact in conflicts]
    elif details:
        item["conflicts"] = []
    if item["status"] == "queued" and (
        item["error"] == "quota_exhausted"
        or os.getenv("HUNING_MEMORY_EXTRACTION_ENABLED", "true").strip().lower() != "true"
    ):
        item["status"] = "paused"
    return item


def create_import(db_path: Path, filename: str, data: bytes) -> dict:
    if not isinstance(data, bytes) or not data:
        raise DocumentError("empty_document")
    if len(data) > MAX_FILE_BYTES:
        raise DocumentError("file_too_large")
    fingerprint = hashlib.sha256(data).hexdigest()
    with closing(storage.connect(db_path)) as connection:
        if connection.execute("SELECT 1 FROM companion_document_blocks WHERE fingerprint=?", (fingerprint,)).fetchone():
            raise DocumentError("document_forgotten")
        existing = connection.execute("SELECT * FROM companion_documents WHERE fingerprint=?", (fingerprint,)).fetchone()
        if existing:
            return _public(existing, connection)
    text, chunks = parse_document(filename, data)
    # The original filename may itself contain an identifier; retain a redacted basename.
    from app.companion import redact_sensitive_text
    filename = redact_sensitive_text(filename.replace("\\", "/").rsplit("/", 1)[-1])[0]
    document_id, stamp = str(uuid4()), _now().isoformat()
    with closing(storage.connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM companion_document_blocks WHERE fingerprint=?", (fingerprint,)).fetchone():
            raise DocumentError("document_forgotten")
        existing = connection.execute("SELECT * FROM companion_documents WHERE fingerprint=?", (fingerprint,)).fetchone()
        if existing:
            return _public(existing, connection)
        connection.execute("""INSERT INTO companion_documents(document_id,filename,fingerprint,text,created_at,updated_at,chunk_count,expected_manual_revision)
            VALUES (?,?,?,?,?,?,?,?)""", (document_id, filename, fingerprint, text, stamp, stamp, len(chunks), local_memory._manual_revision(connection)))
        connection.executemany("""INSERT INTO companion_document_chunks(document_id,chunk_index,text,start_offset,end_offset,locations_json)
            VALUES (?,?,?,?,?,?)""", [(document_id, index, chunk["text"], chunk["start_offset"], chunk["end_offset"], json.dumps(chunk["locations"], ensure_ascii=False)) for index, chunk in enumerate(chunks)])
        return _public(connection.execute("SELECT * FROM companion_documents WHERE document_id=?", (document_id,)).fetchone())


def list_imports(db_path: Path) -> list[dict]:
    with closing(storage.connect(db_path)) as connection:
        return [_public(row, connection) for row in connection.execute("SELECT * FROM companion_documents ORDER BY created_at DESC,rowid DESC LIMIT 100")]


def get_import(db_path: Path, document_id: str) -> dict:
    with closing(storage.connect(db_path)) as connection:
        row = connection.execute("SELECT * FROM companion_documents WHERE document_id=?", (document_id,)).fetchone()
        if row is None:
            raise DocumentError("import_not_found")
        return _public(row, connection, details=True)


def retry_import(db_path: Path, document_id: str) -> dict:
    with closing(storage.connect(db_path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM companion_documents WHERE document_id=?", (document_id,)).fetchone()
        if row is None:
            raise DocumentError("import_not_found")
        if row["status"] in ("forgotten", "processing"):
            raise DocumentError("import_not_retryable")
        if row["status"] == "completed":
            return _public(row, connection, details=True)
        connection.execute("UPDATE companion_documents SET status='queued',attempts=0,next_attempt_at=NULL,error=NULL,updated_at=? WHERE document_id=?", (_now().isoformat(), document_id))
        return _public(connection.execute("SELECT * FROM companion_documents WHERE document_id=?", (document_id,)).fetchone())


def erase_document_source(connection: sqlite3.Connection, document_id: str) -> None:
    """Called by the shared revocation replay, including when restoring old snapshots."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='companion_documents'").fetchone():
        return
    connection.execute("DELETE FROM companion_document_chunks WHERE document_id=?", (document_id,))
    connection.execute("UPDATE companion_documents SET text='',filename='已遗忘文档',status='forgotten',lease_id=NULL,error=NULL,updated_at=? WHERE document_id=?", (_now().isoformat(), document_id))


def block_document(connection: sqlite3.Connection, fingerprint: str) -> None:
    """Ledger replay also works against a snapshot taken before document support."""
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("文档指纹无效")
    connection.execute("CREATE TABLE IF NOT EXISTS companion_document_blocks (fingerprint TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
    connection.execute("INSERT OR IGNORE INTO companion_document_blocks VALUES (?,?)", (fingerprint, _now().isoformat()))


def _validated_facts(response: dict, chunk: dict) -> list[dict]:
    from app.memory_extraction import Fact, is_safe_memory_text

    if not isinstance(response, dict) or response.get("finish_reason") != "stop":
        raise DocumentError("incomplete_output")
    payload = response.get("payload")
    if not isinstance(payload, dict) or set(payload) != {"chunks"} or not isinstance(payload["chunks"], list) or len(payload["chunks"]) != 1:
        raise DocumentError("invalid_output")
    result = payload["chunks"][0]
    if (not isinstance(result, dict) or set(result) != {"chunk_index", "outcome", "facts"}
            or type(result["chunk_index"]) is not int or result["chunk_index"] != chunk["chunk_index"]
            or result["outcome"] not in ("extracted", "no_facts") or not isinstance(result["facts"], list)
            or len(result["facts"]) > 16 or bool(result["facts"]) != (result["outcome"] == "extracted")):
        raise DocumentError("incomplete_output")
    facts = []
    for raw in result["facts"]:
        if isinstance(raw, dict) and isinstance(raw.get("evidence"), str) and raw["evidence"]:
            offset = chunk["text"].find(raw["evidence"])
            if offset >= 0 and chunk["text"].find(raw["evidence"], offset + 1) < 0:
                raw = {**raw, "start": offset, "end": offset + len(raw["evidence"])}
        fact = Fact.model_validate(raw).model_dump()
        if (fact["end"] > len(chunk["text"]) or chunk["text"][fact["start"]:fact["end"]] != fact["evidence"]
                or not is_safe_memory_text(fact["content"]) or not is_safe_memory_text(fact["evidence"])):
            raise DocumentError("invalid_evidence")
        fact["start"] += chunk["start_offset"]
        fact["end"] += chunk["start_offset"]
        fact["correction"] = False  # Imported prose never silently replaces a current fact.
        facts.append(fact)
    return facts


def process_one_document(db_path: Path, extractor=None, *, now: datetime | None = None) -> bool:
    """Stage one chunk; only a fully validated document changes shared memory."""
    from app.memory_extraction import _EXTRACTION_LOCK, _LOCAL_TIME, _reconcile, _reserve

    if not callable(extractor) or os.getenv("HUNING_MEMORY_EXTRACTION_ENABLED", "true").strip().lower() != "true":
        return False
    if not _EXTRACTION_LOCK.acquire(blocking=False):
        return False
    now, document, lease, request_id = now or _now(), None, str(uuid4()), None
    try:
        with closing(storage.connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='companion_documents'").fetchone():
                return False
            row = connection.execute("SELECT * FROM companion_documents WHERE status='queued' AND (next_attempt_at IS NULL OR next_attempt_at<=?) ORDER BY created_at,rowid LIMIT 1", (now.isoformat(),)).fetchone()
            if row is None:
                return False
            document = dict(row)
            revision = local_memory._manual_revision(connection)
            if document["expected_manual_revision"] != revision:
                connection.execute("UPDATE companion_document_chunks SET result_json=NULL WHERE document_id=?", (document["document_id"],))
                connection.execute("UPDATE companion_documents SET expected_manual_revision=?,completed_chunks=0 WHERE document_id=?", (revision, document["document_id"]))
                document["expected_manual_revision"] = revision
            connection.execute("UPDATE companion_documents SET status='processing',lease_id=?,error=NULL,updated_at=? WHERE document_id=?", (lease, now.isoformat(), document["document_id"]))
            chunk = dict(connection.execute("SELECT * FROM companion_document_chunks WHERE document_id=? AND result_json IS NULL ORDER BY chunk_index LIMIT 1", (document["document_id"],)).fetchone())
        request = {"source_kind": "document", "document_id": document["document_id"], "created_at": document["created_at"],
                   "chunks": [{"chunk_index": chunk["chunk_index"], "content": chunk["text"], "start_offset": chunk["start_offset"], "end_offset": chunk["end_offset"]}]}
        with closing(storage.connect(db_path)) as connection:
            current = connection.execute("SELECT status,text,lease_id FROM companion_documents WHERE document_id=?", (document["document_id"],)).fetchone()
            if current is None or current["status"] != "processing" or current["lease_id"] != lease or current["text"] != document["text"] or local_memory._manual_revision(connection) != document["expected_manual_revision"]:
                raise local_memory.MemoryConflict("document_changed")
        request_id = _reserve(db_path, request, now)
        if request_id is None:
            raise DocumentError("quota_exhausted")
        response = None
        try:
            response = extractor(request)
        finally:
            _reconcile(db_path, request_id, response)
        facts = _validated_facts(response, chunk)
        with closing(storage.connect(db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute("SELECT * FROM companion_documents WHERE document_id=? AND status='processing' AND lease_id=?", (document["document_id"], lease)).fetchone()
            if current is None or current["text"] != document["text"] or local_memory._manual_revision(connection) != document["expected_manual_revision"]:
                raise local_memory.MemoryConflict("document_changed")
            connection.execute("UPDATE companion_document_chunks SET result_json=? WHERE document_id=? AND chunk_index=?", (json.dumps(facts, ensure_ascii=False), document["document_id"], chunk["chunk_index"]))
            staged = connection.execute("SELECT result_json FROM companion_document_chunks WHERE document_id=? ORDER BY chunk_index", (document["document_id"],)).fetchall()
            completed = sum(row["result_json"] is not None for row in staged)
            imported, conflict_count, status = 0, 0, "queued"
            if completed == document["chunk_count"]:
                saved_ids = {}
                for row in staged:
                    for fact in json.loads(row["result_json"]):
                        try:
                            saved = local_memory.ingest_document_fact(connection, fact, document)
                        except local_memory.MemoryBlocked:
                            continue
                        saved_ids[saved["memory_id"]] = saved["status"]
                imported = sum(status == "active" for status in saved_ids.values())
                conflict_count = sum(status == "pending" for status in saved_ids.values())
                status = "completed"
            connection.execute("""UPDATE companion_documents SET status=?,completed_chunks=?,imported_count=?,conflict_count=?,attempts=0,
                next_attempt_at=NULL,lease_id=NULL,error=NULL,updated_at=? WHERE document_id=?""", (status, completed, imported, conflict_count, now.isoformat(), document["document_id"]))
        return True
    except Exception as exc:
        if document is not None:
            code = "memory_changed" if isinstance(exc, local_memory.MemoryConflict) else exc.code if isinstance(exc, DocumentError) else "extraction_failed"
            with closing(storage.connect(db_path)) as connection, connection:
                current = connection.execute("SELECT attempts FROM companion_documents WHERE document_id=? AND lease_id=? AND status='processing'", (document["document_id"], lease)).fetchone()
                if current is not None:
                    attempts = current["attempts"] + (0 if code in ("quota_exhausted", "memory_changed") else 1)
                    next_at = ((now.astimezone(_LOCAL_TIME) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
                               if code == "quota_exhausted" else now + timedelta(seconds=(60, 300, 1800)[min(max(attempts - 1, 0), 2)]))
                    if code == "memory_changed":
                        connection.execute("UPDATE companion_document_chunks SET result_json=NULL WHERE document_id=?", (document["document_id"],))
                        connection.execute("UPDATE companion_documents SET completed_chunks=0,expected_manual_revision=? WHERE document_id=?", (local_memory._manual_revision(connection), document["document_id"]))
                    connection.execute("UPDATE companion_documents SET status=?,attempts=?,next_attempt_at=?,lease_id=NULL,error=?,updated_at=? WHERE document_id=?", ("failed" if attempts >= 4 else "queued", attempts, next_at.isoformat(), code, now.isoformat(), document["document_id"]))
            return True
        raise
    finally:
        _EXTRACTION_LOCK.release()
