"""Seven simulated days; does not claim seven days of wall-clock field use."""
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import document_import as documents, local_memory as memory, storage
from app.companion import initialize_companion_database
from app.memory_extraction import initialize_extraction, get_extraction_status
from tests.test_document_import import extracted


class EnduranceV010Test(unittest.TestCase):
    def test_seven_days_restart_staging_expiry_revision_quota_and_revocation(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HUNING_MEMORY_EXTRACTION_ENABLED": "true"}):
            db = Path(folder) / "synthetic.db"
            storage.initialize_storage(db)
            initialize_companion_database(db, Path(__file__).resolve().parents[1] / "data/companion_knowledge.json")
            start = datetime(2026, 9, 1, 2, tzinfo=timezone.utc)
            forgotten_document = None
            for day in range(7):
                now = start + timedelta(days=day)
                with patch.object(memory, "_now", return_value=now.isoformat()), patch.object(documents, "_now", return_value=now):
                    storage.initialize_storage(db, now=now)
                    with closing(storage.connect(db)) as connection, connection:
                        initialize_extraction(connection)
                        documents.initialize_documents(connection)
                    profile = memory.get_profile(db)
                    self.assertFalse(profile["groups"]["emotion"], "Yesterday's state must expire without needing a write")
                    mood = memory.save_memory(db, f"我心里有点孤单，今天是合成观察第{day}天。", category="emotion")
                    text = f"我喜欢合成活动{day}。" + "资料内容" * 500 + f"\n我喜欢合成话题{day}。"
                    item = documents.create_import(db, f"合成第{day}天.txt", text.encode())
                    self.assertEqual(2, item["chunk_count"])
                    documents.process_one_document(db, extracted, now=now)
                    self.assertEqual(1, documents.get_import(db, item["document_id"])["completed_chunks"])
                    self.assertFalse(any(m["source"] == "document" and m["created_at"] == now.isoformat()
                                         for m in memory.list_memories(db)))
                    # Same persisted state after a worker restart, with no repeated first chunk.
                    with closing(storage.connect(db)) as connection, connection:
                        documents.initialize_documents(connection)
                    documents.process_one_document(db, extracted, now=now)
                    self.assertEqual("completed", documents.get_import(db, item["document_id"])["status"])
                    self.assertEqual(2, get_extraction_status(db, now=now)["quota"]["requests"])
                    self.assertEqual(item["document_id"], documents.create_import(db, "重复.txt", text.encode())["document_id"])
                    document_memory = next(m for m in memory.list_memories(db) if m["content"] == f"我喜欢合成活动{day}。")
                    if day == 2:
                        snapshot_status = storage.maintenance(db, now=now, force=True)
                        snapshot = storage._backup_dir(db) / snapshot_status["last_backup_name"]
                        memory.delete_memory(db, document_memory["memory_id"])
                        storage.restore_snapshot(db, snapshot, service_stopped=True)
                        forgotten_document = item["document_id"]
                        self.assertEqual("forgotten", documents.get_import(db, forgotten_document)["status"])
                        with closing(storage.connect(db)) as connection:
                            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM companion_document_chunks WHERE document_id=?", (forgotten_document,)).fetchone()[0])
                    elif day == 4:
                        edited = memory.save_memory(db, "我现在更喜欢坐着看花。", category="interest",
                            memory_id=document_memory["memory_id"], expected_version=document_memory["version"])
                        self.assertEqual(edited["content"], memory.get_memory(db, document_memory["memory_id"])["content"])
                    self.assertEqual("active", memory.get_memory(db, mood["memory_id"])["status"])
                    self.assertTrue(storage.maintenance(db, now=now, force=True)["healthy"])
                    if forgotten_document:
                        self.assertEqual("forgotten", documents.get_import(db, forgotten_document)["status"])
            with closing(storage.connect(db)) as connection:
                self.assertEqual("ok", connection.execute("PRAGMA integrity_check").fetchone()[0])
                self.assertEqual(7, connection.execute("SELECT COUNT(*) FROM companion_organization_quota").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
