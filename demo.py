"""Interrupt a local export during a write and inspect it from a fresh connection."""

from contextlib import closing
from multiprocessing import get_context
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from export_products import export

SOURCE = "offline-catalog"
CRASH_CODE = 42


def catalog(source, after, first):
    rows = [("c1", "A"), ("c2", "B"), ("c3", "C"), ("c4", "D")]
    start = [None] + [cursor for cursor, _ in rows]
    offset = start.index(after)
    batch = rows[offset:offset + first]
    return {"data": {"productsConnection": {
        "edges": [{"cursor": c, "node": {"id": product}} for c, product in batch],
        "pageInfo": {
            "endCursor": batch[-1][0] if batch else None,
            "hasNextPage": offset + len(batch) < len(rows),
        },
    }}}


def _worker(path):
    with closing(sqlite3.connect(path)) as db:
        db.create_function("crash", 0, lambda: os._exit(CRASH_CODE))
        db.execute("""
            CREATE TEMP TRIGGER interrupt AFTER INSERT ON products WHEN NEW.id = 'C'
            BEGIN SELECT crash(); END
        """)
        export(db, SOURCE, request=catalog)


def interrupt_second_page(path):
    worker = get_context("spawn").Process(target=_worker, args=(path,))
    worker.start()
    worker.join()
    if worker.exitcode != CRASH_CODE:
        raise RuntimeError(f"Expected exit {CRASH_CODE}, got {worker.exitcode}")


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM products ORDER BY id")]
        cursor, done = db.execute("SELECT cursor, done FROM checkpoint").fetchone()
        return ids, cursor, bool(done)


def run(path, max_pages=10):
    with closing(sqlite3.connect(path)) as db:
        return export(db, SOURCE, max_pages=max_pages, request=catalog)


def main():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "resumed.sqlite"
        baseline = Path(directory) / "baseline.sqlite"
        run(baseline)
        run(path, max_pages=1)
        print("First commit    ", snapshot(path))
        interrupt_second_page(path)
        print("After crash     ", snapshot(path))
        run(path)
        print("After restart   ", snapshot(path))
        if snapshot(path) != snapshot(baseline):
            raise RuntimeError("Restart diverged from uninterrupted export")
        print("Requests on rerun:", run(path)[2])


if __name__ == "__main__":
    main()
