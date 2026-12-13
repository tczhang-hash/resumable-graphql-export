"""Inject failures at insert and commit boundaries using real SQLite files."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from demo import SOURCE, catalog, run, snapshot
from export_products import export, initialize

PRODUCTS = ["A", "B", "C", "D"]
MODES = {"implicit": {}, "autocommit": {"isolation_level": None}}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_initialization_preserves_pending_work(self):
        path = self.root / "pending.sqlite"
        request = Mock(wraps=catalog)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE staging (id TEXT)")
            db.execute("BEGIN")
            db.execute("INSERT INTO staging VALUES ('pending')")
            with self.assertRaisesRegex(ValueError, "idle connection"):
                export(db, SOURCE, request=request)
            request.assert_not_called()
            self.assertTrue(db.in_transaction)
            db.rollback()
            self.assertEqual(db.execute("SELECT * FROM staging").fetchall(), [])

    def test_failure_before_each_insert_then_resume_with_new_page_size(self):
        # Four page sizes place each injected failure at different offsets.
        for mode, options in MODES.items():
            for size in range(1, len(PRODUCTS) + 1):
                for index, product in enumerate(PRODUCTS):
                    with self.subTest(mode=mode, size=size, fail_before=product):
                        path = self.root / f"{mode}-{size}-{product}.sqlite"
                        self.check_recovery(path, options, size, index, product)

    def check_recovery(self, path, options, size, index, product):
        with closing(sqlite3.connect(path, **options)) as db:
            # Keep the trigger local to this connection so a restart
            # removes the fault without changing the database.
            db.create_function("should_fail", 1, lambda value: value == product)
            initialize(db, SOURCE)
            db.execute("""
                CREATE TEMP TRIGGER fail BEFORE INSERT ON products
                WHEN should_fail(NEW.id)
                BEGIN SELECT RAISE(ABORT, 'failed insert'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "failed insert"):
                export(db, SOURCE, first=size, request=catalog)
            self.assertFalse(db.in_transaction)

        # Only whole pages before the failed page can be visible.
        committed = index // size * size
        cursor = f"c{committed}" if committed else None
        self.assertEqual(snapshot(path), (PRODUCTS[:committed], cursor, False))
        request = Mock(wraps=catalog)
        retry_size = 2 if size == 1 else 1
        with closing(sqlite3.connect(path, **options)) as db:
            export(db, SOURCE, first=retry_size, request=request)
        self.assertEqual(request.call_args_list[0].args, (SOURCE, cursor, retry_size))
        self.assertEqual(snapshot(path), (PRODUCTS, "c4", True))

    def test_reader_blocks_commit_then_same_writer_can_retry(self):
        for mode, options in MODES.items():
            with self.subTest(mode=mode):
                path = self.root / f"{mode}.sqlite"
                run(path, max_pages=1)
                with closing(sqlite3.connect(path, timeout=0, **options)) as writer, \
                        closing(sqlite3.connect(path)) as reader:
                    writer.execute("PRAGMA journal_mode = DELETE")
                    staged = []
                    writer.create_function("observe", 1, staged.append)
                    writer.execute("""
                        CREATE TEMP TRIGGER observe_insert AFTER INSERT ON products
                        BEGIN SELECT observe(NEW.id); END
                    """)

                    def hold_read_lock(source, after, first):
                        # Acquire a shared lock after initialization. The writer
                        # can stage changes but cannot commit while it is held.
                        reader.execute("BEGIN")
                        reader.execute("SELECT id FROM products").fetchall()
                        return catalog(source, after, first)

                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        export(writer, SOURCE, request=hold_read_lock)
                    self.assertEqual(staged, ["C", "D"])
                    self.assertFalse(writer.in_transaction)
                    reader.rollback()
                    self.assertEqual(snapshot(path), (["A", "B"], "c2", False))
                    self.assertEqual(export(writer, SOURCE, request=catalog), (4, True, 1))
                self.assertEqual(snapshot(path), (PRODUCTS, "c4", True))


if __name__ == "__main__":
    unittest.main()
