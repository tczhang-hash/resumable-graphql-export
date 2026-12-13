"""Exercise crash recovery, stale writers and rejected responses without a network."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from demo import SOURCE, catalog, interrupt_second_page, run, snapshot
from export_products import Page, export, initialize, parse_page, save_page


class ExportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "export.sqlite"

    def test_process_exit_mid_page_then_restart(self):
        baseline = self.path.with_name("baseline.sqlite")
        self.assertEqual(run(baseline), (4, True, 2))
        self.assertEqual(run(self.path, 1), (2, False, 1))
        interrupt_second_page(self.path)
        self.assertEqual(snapshot(self.path), (["A", "B"], "c2", False))
        request = Mock(wraps=catalog)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(export(db, SOURCE, request=request), (4, True, 1))
        request.assert_called_once_with(SOURCE, "c2", 2)
        self.assertEqual(snapshot(self.path), snapshot(baseline))

    def test_completed_export_never_calls_transport(self):
        run(self.path)
        request = Mock(side_effect=AssertionError("Unexpected request"))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(export(db, SOURCE, request=request), (4, True, 0))
        request.assert_not_called()

    def test_second_insert_failure_rolls_back_first_insert_and_cursor(self):
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db, SOURCE)
            db.execute("""
                CREATE TEMP TRIGGER fail BEFORE INSERT ON products WHEN NEW.id = 'B'
                BEGIN SELECT RAISE(ABORT, 'injected failure'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected failure"):
                export(db, SOURCE, request=catalog)
            self.assertEqual(snapshot(self.path), ([], None, False))
        self.assertEqual(run(self.path), (4, True, 2))

    def test_replayed_and_divergent_stale_responses_are_ignored(self):
        page = parse_page(catalog(SOURCE, None, 2), None, 2)
        with closing(sqlite3.connect(self.path)) as slow:
            initialize(slow, SOURCE)
            after = slow.execute("SELECT cursor FROM checkpoint").fetchone()[0]
            run(self.path, 1)  # A second connection wins the race.
            self.assertFalse(save_page(slow, after, page))
            self.assertFalse(save_page(slow, after, Page(["stale"], "other", True)))
        self.assertEqual(snapshot(self.path), (["A", "B"], "c2", False))

    def test_duplicate_id_across_pages_is_stored_once(self):
        run(self.path, 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertTrue(save_page(db, "c2", Page(["B", "C"], "c4", True)))
        self.assertEqual(snapshot(self.path), (["A", "B", "C"], "c4", True))

    def test_partial_graphql_result_and_timeout_preserve_checkpoint(self):
        run(self.path, 1)
        payload = catalog(SOURCE, "c2", 2)
        payload["errors"] = [{"message": "partial response"}]
        with closing(sqlite3.connect(self.path)) as db:
            for result, error in [(payload, ValueError), (TimeoutError(), TimeoutError)]:
                with self.subTest(error=error), self.assertRaises(error):
                    export(db, SOURCE, request=Mock(side_effect=[result]))
                self.assertEqual(snapshot(self.path), (["A", "B"], "c2", False))
        self.assertEqual(run(self.path), (4, True, 1))

    def test_empty_final_page_keeps_completed_state_even_with_null_cursor(self):
        empty = catalog(SOURCE, "c4", 2)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(export(db, SOURCE, request=Mock(return_value=empty)),
                             (0, True, 1))
            self.assertFalse(save_page(db, None, Page(["late"], "c1", False)))
        self.assertEqual(snapshot(self.path), ([], None, True))

    def test_wrong_source_rejected_before_fetch(self):
        run(self.path, 1)
        request = Mock()
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaisesRegex(ValueError, "Different endpoint"):
                export(db, "other", request=request)
        request.assert_not_called()
        self.assertEqual(snapshot(self.path), (["A", "B"], "c2", False))

    def test_invalid_pagination(self):
        first = catalog(SOURCE, None, 2)
        empty = catalog(SOURCE, "c4", 2)
        empty["data"]["productsConnection"]["pageInfo"]["hasNextPage"] = True
        mismatch = catalog(SOURCE, None, 2)
        mismatch["data"]["productsConnection"]["pageInfo"]["endCursor"] = "wrong"
        for payload, after, size in [(first, "c2", 2), (first, None, 1),
                                     (empty, "c4", 2), (mismatch, None, 2)]:
            with self.subTest(payload=payload, after=after, size=size):
                with self.assertRaises(ValueError):
                    parse_page(payload, after, size)


if __name__ == "__main__":
    unittest.main()
