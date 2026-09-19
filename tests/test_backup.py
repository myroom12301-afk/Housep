import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from db.backup import copy_database


class BackupTests(unittest.TestCase):
    def test_wal_snapshot_can_be_restored_without_pending_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            source, backup, restored = [Path(folder) / name for name in ('source.db', 'backup.db', 'restored.db')]
            connection = sqlite3.connect(source)
            try:
                connection.execute('PRAGMA journal_mode=WAL')
                for table in ('users', 'trackers', 'house_trackers', 'house_seen_ads'):
                    connection.execute(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)')
                    connection.execute(f'INSERT INTO {table} VALUES (1)')
                connection.commit()
                connection.execute('INSERT INTO users VALUES (2)')  # Not committed.
                copy_database(source, backup)
                copy_database(backup, restored)
                with closing(sqlite3.connect(restored)) as check:
                    for table in ('users', 'trackers', 'house_trackers', 'house_seen_ads'):
                        self.assertEqual(check.execute(f'SELECT id FROM {table}').fetchall(), [(1,)])
                    self.assertEqual(check.execute('PRAGMA journal_mode').fetchone(), ('delete',))
                self.assertFalse(Path(str(backup) + '-wal').exists())
                original = restored.read_bytes()
                with self.assertRaises(FileExistsError):
                    copy_database(backup, restored)
                self.assertEqual(restored.read_bytes(), original)
            finally:
                connection.close()

    def test_missing_or_unrelated_database_does_not_create_destination(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / 'source.db', Path(folder) / 'target.db'
            with self.assertRaises(FileNotFoundError):
                copy_database(source, target)
            with closing(sqlite3.connect(source)) as connection:
                connection.execute('CREATE TABLE unrelated (id INTEGER)')
            with self.assertRaises(ValueError):
                copy_database(source, target)
            self.assertFalse(target.exists())
