import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app.persistence.storage import migrate_database


class StorageTests(unittest.TestCase):
    def test_existing_sqlite_data_is_copied_to_trusted_location(self):
        with TemporaryDirectory(prefix="RepoCoderStorageTest-") as temp:
            source = Path(temp) / "old.db"
            destination = Path(temp) / "trusted" / "new.db"
            conn = sqlite3.connect(source)
            try:
                conn.execute("CREATE TABLE sample (value TEXT)")
                conn.execute("INSERT INTO sample VALUES ('preserved')")
                conn.commit()
            finally:
                conn.close()
            migrate_database(source, destination)
            conn = sqlite3.connect(destination)
            try:
                self.assertEqual(conn.execute("SELECT value FROM sample").fetchone()[0],
                                 "preserved")
            finally:
                conn.close()
            self.assertTrue(source.exists())


if __name__ == "__main__":
    unittest.main()
