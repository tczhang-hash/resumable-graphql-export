# Resumable GraphQL export

What happens if an exporter saves the next cursor, writes the first product on a page, and then dies? On restart it could silently skip the rest of that page.

This small Python exporter stores product IDs and the cursor in one SQLite transaction. The offline demo kills a worker halfway through a page, reopens the database, and compares the recovered export with an uninterrupted run.

## Reproduce the failure

Use Python 3.9 or newer with the standard library. Both commands run offline and clean up their temporary databases.

```sh
python3 demo.py
python3 -m unittest -v
```

The fixture has four products in two pages. A temporary SQLite trigger calls `os._exit(42)` in a child process just after inserting C. The child never reaches the insert for D or the commit.

| Observation | Stored IDs | Cursor | Complete |
| --- | --- | --- | --- |
| First page committed | A, B | c2 | No |
| Database reopened after the crash | A, B | c2 | No |
| One request after restart | A, B, C, D | c4 | Yes |
| Rerun with zero requests | A, B, C, D | c4 | Yes |

The key observation is the second row. Both the tentative cursor update to `c4` and the insert of C disappeared. The next request starts after `c2`.

## How a page commits

1. Read the checkpoint. If the export is complete, return immediately.
2. Fetch outside the write transaction. Reject GraphQL errors, even when the response includes partial data. Check the page size, IDs and cursors.
3. Begin a transaction. Update the checkpoint only if it still matches the cursor used for the request and the export is still open. If another worker advanced it, discard the entire stale response.
4. Insert the IDs and commit. A primary key deduplicates overlapping IDs. If an insert or commit fails, roll back the whole page.

## Why explicit transactions matter

With SQLite `isolation_level=None`, a Python connection context manager can leave each statement to commit separately. In the four-product example, an insert failure on D used to leave A, B and C on disk with `done=True`. A restart made zero requests and silently missed D.

The [recovery tests](test_recovery.py) inject failures before each of four inserts at four page sizes in two transaction modes. All 32 cases reopen the file, check the last complete page, then resume with a different page size. A separate test holds a real read lock during commit and retries on the same writer.

When calling `export()` directly, pass a dedicated, idle connection. Initialization rejects an active transaction because SQLite schema setup could commit the caller’s pending work.

## Use a compatible endpoint

[The query](export_products.py) expects a public Hygraph-style `productsConnection` with `id_ASC` ordering, edge cursors and `pageInfo`. Set `GRAPHQL_ENDPOINT` to your own compatible HTTPS URL. The first invocation stops after one page. The second continues from the same file.

```sh
python3 export_products.py catalog.sqlite --endpoint "$GRAPHQL_ENDPOINT" --max-pages 1
python3 export_products.py catalog.sqlite --endpoint "$GRAPHQL_ENDPOINT"
```

Each run defaults to two products per page and ten requests. If the output says `done=False`, rerun the command. A failed request stops the run and leaves the last committed page intact. The client uses a 15-second socket timeout and a 1 MiB response limit.

Use a dedicated database for each export. A fingerprint binds it to the endpoint and query. A completed export stays closed, so start a new file to refresh it. The source must provide stable, forward-moving cursors. Edits during pagination can change which products are visible, and local transactions cannot guarantee a snapshot of a changing catalog.
