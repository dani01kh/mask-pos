import importlib.util
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

path = Path(__file__).resolve().parents[1] / "scripts" / "deploy_cloud.py"
spec = importlib.util.spec_from_file_location("deploy_cloud", path)
deployment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deployment)


class CloudMigrationTests(unittest.TestCase):
    def test_migration_is_additive_repeatable_and_preserves_existing_sales(self):
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript("CREATE TABLE sales(id INTEGER PRIMARY KEY,created_at TEXT NOT NULL,total_amount REAL); INSERT INTO sales VALUES(1,'2026-11-20',5);")
            original = "\n".join(connection.iterdump())
            migration = deployment.additive_migration(original)
            self.assertNotIn("DROP ", migration.upper())
            connection.executescript(migration)
            self.assertEqual(connection.execute("SELECT total_amount FROM sales WHERE id=1").fetchone()[0], 5)
            self.assertIn("sale_uid", {row[1] for row in connection.execute("PRAGMA table_info(sales)")})
            self.assertTrue(connection.execute("SELECT 1 FROM sqlite_master WHERE name='customers'").fetchone())
            repeated = deployment.additive_migration("\n".join(connection.iterdump()))
            connection.executescript(repeated)
            self.assertEqual(connection.execute("SELECT count(*) FROM sales").fetchone()[0], 1)
