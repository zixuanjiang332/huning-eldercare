import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import local_memory, storage


class StorageV07Test(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.db = self.root / "runtime.sqlite3"
        self.now = datetime(2026, 9, 7, tzinfo=timezone.utc)
        storage.initialize_storage(self.db, now=self.now)
        with closing(storage.connect(self.db)) as connection:
            local_memory.initialize_local_memory(connection)

    def snapshots(self, kind="hourly"):
        return sorted(storage._backup_dir(self.db).glob(f"*-{kind}-*.sqlite3"))

    def test_paths_prioritize_explicit_and_environment(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "HUNING_DB_PATH": "configured.db"}):
            self.assertEqual((Path.cwd() / "configured.db").resolve(), storage.resolve_database_path())
            self.assertEqual(self.db.resolve(), storage.resolve_database_path(self.db))
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "HUNING_DB_PATH": ""}):
            self.assertEqual(self.root / "Huning" / "runtime" / "huning.db", storage.resolve_database_path())

    def test_default_migration_is_consistent_and_keeps_original(self):
        old = self.root / "legacy.db"
        with closing(sqlite3.connect(old)) as connection, connection:
            connection.execute("CREATE TABLE old_data(value TEXT)")
            connection.execute("INSERT INTO old_data VALUES('合成原话')")
        original = hashlib.sha256(old.read_bytes()).hexdigest()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "HUNING_DB_PATH": ""}):
            target = storage.resolve_database_path()
            result = storage.initialize_storage(target, legacy_path=old)
            self.assertTrue(result["healthy"])
            with closing(storage.connect(target)) as connection:
                self.assertEqual("合成原话", connection.execute("SELECT value FROM old_data").fetchone()[0])
                self.assertEqual("delete", connection.execute("PRAGMA journal_mode").fetchone()[0])
                self.assertEqual(2, connection.execute("PRAGMA synchronous").fetchone()[0])
            self.assertEqual(original, hashlib.sha256(old.read_bytes()).hexdigest())
            storage.initialize_storage(target, legacy_path=old)

    def test_corrupt_or_missing_existing_runtime_never_becomes_empty_database(self):
        broken = self.root / "broken.db"
        broken.write_bytes(b"this is not a database")
        original = broken.read_bytes()
        with self.assertRaises(storage.StorageError):
            storage.initialize_storage(broken)
        self.assertEqual(original, broken.read_bytes())
        self.assertFalse(storage.get_storage_status(broken)["healthy"])
        self.db.unlink()
        with self.assertRaises(storage.StorageError):
            storage.initialize_storage(self.db)
        self.assertFalse(self.db.exists())

    def test_hourly_changes_retention_and_daily_checks(self):
        first = storage.maintenance(self.db, now=self.now)
        self.assertTrue(first["healthy"])
        self.assertEqual(1, len(self.snapshots()))
        storage.maintenance(self.db, now=self.now + timedelta(hours=2))
        self.assertEqual(1, len(self.snapshots()), "No changes means no duplicate snapshot")
        for index in range(1, 33):
            local_memory.save_memory(self.db, f"合成兴趣{index}", category="interest")
            storage.maintenance(self.db, now=self.now + timedelta(hours=index * 8))
        self.assertEqual(24, len(self.snapshots()))
        self.assertEqual(7, len(self.snapshots("daily")))
        status = storage.get_storage_status(self.db)
        self.assertEqual(3600, status["backup_rpo_seconds"])
        self.assertEqual("same_disk", status["backup_scope"])
        self.assertGreater(status["last_integrity_check"], self.now.isoformat())
        for snapshot in self.snapshots():
            storage._integrity(snapshot)

    def test_backup_error_keeps_last_valid_copy_and_reports_fault(self):
        storage.maintenance(self.db, now=self.now)
        first = self.snapshots()[0]
        original = first.read_bytes()
        local_memory.save_memory(self.db, "喜欢书法")
        with patch("app.storage._copy_database", side_effect=OSError("disk full")):
            result = storage.maintenance(self.db, now=self.now + timedelta(hours=1))
        self.assertFalse(result["healthy"])
        self.assertTrue(result["maintenance_error"])
        self.assertEqual(original, first.read_bytes())
        self.assertEqual(1, len(self.snapshots()))
        self.assertTrue(storage.maintenance(self.db, now=self.now + timedelta(hours=2))["healthy"])

    def test_forget_is_reapplied_before_old_snapshot_promotion(self):
        fact = local_memory.save_memory(self.db, "喜欢黄梅戏", category="interest")
        kept = local_memory.save_memory(self.db, "喜欢养花", category="interest")
        storage.maintenance(self.db, now=self.now)
        snapshot = self.snapshots()[0]
        local_memory.delete_memory(self.db, fact["memory_id"], expected_version=fact["version"])
        with self.assertRaises(storage.StorageError):
            storage.restore_snapshot(self.db, snapshot)
        self.assertTrue(storage.restore_snapshot(self.db, snapshot, service_stopped=True)["healthy"])
        self.assertEqual([kept["memory_id"]], [row["memory_id"] for row in local_memory.list_memories(self.db)])
        with self.assertRaises(local_memory.MemoryBlocked):
            local_memory.save_memory(self.db, "喜欢黄梅戏", source="extracted")
        with closing(storage.connect(self.db)) as connection:
            self.assertEqual("", connection.execute("SELECT content FROM companion_memories WHERE memory_id = ?", (fact["memory_id"],)).fetchone()[0])

    def test_ledger_first_crash_replays_revocation_and_excluded_turn(self):
        fact = local_memory.save_memory(self.db, "喜欢唱歌", category="interest")
        seq = storage.append_revocations(self.db, [
            {"kind": "memory", "memory_id": fact["memory_id"]},
            {"kind": "turn", "turn_id": "synthetic-turn"},
            {"kind": "content", "fingerprint": local_memory._fingerprint(fact["content"])},
        ])
        self.assertEqual(1, seq)
        self.assertFalse(storage.get_storage_status(self.db)["healthy"])
        storage.initialize_storage(self.db)
        self.assertTrue(storage.replay_revocations(self.db)["healthy"])
        self.assertEqual([], local_memory.list_memories(self.db))
        with closing(storage.connect(self.db)) as connection:
            self.assertEqual("synthetic-turn", connection.execute("SELECT turn_id FROM companion_excluded_turns").fetchone()[0])
        self.assertTrue(storage.replay_revocations(self.db)["healthy"])

    def test_restore_rejects_missing_or_truncated_ledger_without_overwrite(self):
        fact = local_memory.save_memory(self.db, "喜欢围棋")
        storage.maintenance(self.db, now=self.now)
        snapshot = self.snapshots()[0]
        local_memory.delete_memory(self.db, fact["memory_id"])
        before = self.db.read_bytes()
        ledger_path = storage._ledger_path(self.db)
        with closing(storage.connect(ledger_path)) as connection, connection:
            connection.execute("DELETE FROM revocations")
        with self.assertRaises(storage.StorageError):
            storage.restore_snapshot(self.db, snapshot, service_stopped=True)
        self.assertEqual(before, self.db.read_bytes())
        ledger_path.unlink()
        with self.assertRaises(storage.StorageError):
            storage.restore_snapshot(self.db, snapshot, service_stopped=True)
        self.assertEqual(before, self.db.read_bytes())

    def test_corrupt_runtime_restore_quarantines_stale_journal_and_replays_forget(self):
        fact = local_memory.save_memory(self.db, "喜欢折纸")
        storage.maintenance(self.db, now=self.now)
        snapshot = self.snapshots()[0]
        local_memory.delete_memory(self.db, fact["memory_id"])
        self.db.write_bytes(b"simulated damaged database")
        journal = Path(str(self.db) + "-journal")
        journal.write_bytes(b"stale rollback journal must not touch the restored file")
        result = storage.restore_snapshot(self.db, snapshot, service_stopped=True)
        self.assertTrue(result["healthy"])
        self.assertEqual([], local_memory.list_memories(self.db))
        self.assertFalse(journal.exists())
        kept = self.db.parent / result["pre_restore_copy"]
        self.assertEqual(b"simulated damaged database", kept.read_bytes())
        self.assertTrue(Path(str(kept) + "-journal").exists())

    def test_actual_process_exit_recovers_committed_input_only(self):
        program = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA synchronous = FULL')
connection.execute('CREATE TABLE crash_input(value TEXT)')
connection.execute('INSERT INTO crash_input VALUES(?)', ('confirmed input',))
connection.commit()
connection.execute('INSERT INTO crash_input VALUES(?)', ('not confirmed',))
os._exit(17)
"""
        result = subprocess.run([sys.executable, "-c", program, str(self.db)], check=False, capture_output=True)
        self.assertEqual(17, result.returncode)
        storage.initialize_storage(self.db)
        with closing(storage.connect(self.db)) as connection:
            self.assertEqual([("confirmed input",)], [tuple(row) for row in connection.execute("SELECT * FROM crash_input")])


if __name__ == "__main__":
    unittest.main()
