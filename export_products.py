"""Export product IDs from a Hygraph-style GraphQL connection into SQLite."""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import sqlite3
import sys
from typing import NamedTuple, Optional
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

QUERY = """
query ExportProducts($first: Int!, $after: String) {
  productsConnection(first: $first, after: $after, orderBy: id_ASC) {
    edges { cursor node { id } }
    pageInfo { hasNextPage endCursor }
  }
}
"""
MAX_BYTES = 1 << 20


class Page(NamedTuple):
    ids: list[str]
    end: Optional[str]
    done: bool


def fetch(endpoint, after, first):
    body = json.dumps({"query": QUERY, "variables": {"first": first, "after": after}})
    request = Request(endpoint, data=body.encode(), headers={
        "Accept": "application/json", "Content-Type": "application/json",
    })
    with urlopen(request, timeout=15) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Response exceeds 1 MiB")
    return json.loads(data)


def parse_page(payload, after, first):
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("Missing response or GraphQL errors")
    try:
        connection = payload["data"]["productsConnection"]
        edges, info = connection["edges"], connection["pageInfo"]
        has_next, end = info["hasNextPage"], info["endCursor"]
        if not isinstance(edges, list) or len(edges) > first or type(has_next) is not bool:
            raise ValueError("Invalid edges or page information")
        ids = [edge["node"]["id"] for edge in edges]
        cursors = [edge["cursor"] for edge in edges]
    except (KeyError, TypeError) as exc:
        raise ValueError("Malformed product connection") from exc
    if any(not isinstance(s, str) or not s for s in ids + cursors):
        raise ValueError("Invalid product ID or cursor")
    if not ids:
        if has_next or end is not None:
            raise ValueError("Expected an empty final page")
    elif end != cursors[-1] or after in cursors or len(set(cursors)) != len(cursors):
        raise ValueError("Inconsistent or repeated cursor")
    return Page(ids, end, not has_next)


def initialize(db, source):
    # executescript can implicitly commit pending work in the caller's connection.
    if db.in_transaction:
        raise ValueError("Use an idle connection with no active transaction")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS products (id TEXT PRIMARY KEY NOT NULL);
        CREATE TABLE IF NOT EXISTS checkpoint (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            source TEXT NOT NULL,
            cursor TEXT,
            done INTEGER NOT NULL DEFAULT 0 CHECK (done IN (0, 1))
        );
    """)
    fingerprint = sha256((source + "\n" + QUERY).encode()).hexdigest()
    with db:
        db.execute("INSERT OR IGNORE INTO checkpoint (singleton, source) VALUES (1, ?)",
                   (fingerprint,))
        if db.execute("SELECT source FROM checkpoint").fetchone()[0] != fingerprint:
            raise ValueError("Different endpoint or query. Use a fresh database.")


@contextmanager
def page_transaction(db):
    """Group writes even when the connection disables implicit transactions."""
    db.execute("BEGIN")
    try:
        yield
        # A reader can block COMMIT after every insert has succeeded.
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:  # Some SQLite errors already roll back the transaction.
            db.execute("ROLLBACK")
        raise


def save_page(db, after, page):
    # The conditional update and all inserts share a transaction. A stale
    # response loses the update and must not contribute even a single ID.
    with page_transaction(db):
        updated = db.execute(
            "UPDATE checkpoint SET cursor = ?, done = ? "
            "WHERE singleton = 1 AND cursor IS ? AND done = 0",
            (page.end, page.done, after),
        )
        if updated.rowcount == 0:
            return False
        db.executemany(
            "INSERT INTO products VALUES (?) ON CONFLICT(id) DO NOTHING",
            ((item,) for item in page.ids),
        )
    return True


def export(db, source, first=2, max_pages=10, *, request=fetch):
    if not 1 <= first <= 100 or not 1 <= max_pages <= 100:
        raise ValueError("Page size and request budget must each be between 1 and 100")
    initialize(db, source)
    requests = 0
    while requests < max_pages:
        after, done = db.execute("SELECT cursor, done FROM checkpoint").fetchone()
        if done:
            break
        payload = request(source, after, first)
        requests += 1
        save_page(db, after, parse_page(payload, after, first))
    count, done = db.execute(
        "SELECT (SELECT count(*) FROM products), done FROM checkpoint"
    ).fetchone()
    return count, bool(done), requests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="Dedicated SQLite file for this export")
    parser.add_argument("--endpoint", required=True, help="Public HTTPS GraphQL endpoint")
    parser.add_argument("--page-size", type=int, default=2)
    parser.add_argument("--max-pages", type=int, default=10, help="Request budget per run")
    args = parser.parse_args()
    try:
        url = urlsplit(args.endpoint)
        if url.scheme != "https" or not url.hostname or url.username is not None:
            parser.error("Provide a public HTTPS endpoint without credentials")
        with closing(sqlite3.connect(args.database)) as db:
            count, done, requests = export(db, args.endpoint, args.page_size, args.max_pages)
    except (OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"Export stopped: {exc}")
    print(f"products={count} done={done} requests={requests}")


if __name__ == "__main__":
    main()
