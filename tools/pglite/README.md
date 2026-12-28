# tools/pglite — a Postgres for boxes that have none

PostgreSQL 18.3 compiled to WebAssembly ([PGlite](https://pglite.dev),
Apache-2.0 / PostgreSQL licence), with pgvector 0.8.1 and pg_trgm, served on
`127.0.0.1:5439` over the normal wire protocol. It exists because the agent
box (CT 109) has neither Postgres nor Docker and cannot install either, and
the schema and queries still need testing against a real planner.

```bash
cd tools/pglite && npm ci && DATA_DIR=/tmp/zara-pg node server.mjs &
export ZARA_TEST_DSN=postgresql://postgres:x@127.0.0.1:5439/postgres
export ZARA_STATEMENT_CACHE_SIZE=0
.venv/bin/pytest -q
```

## Two quirks, both handled

- **One backend for every connection.** Prepared statements from one
  connection are visible to the next, so asyncpg's named statements collide
  (`prepared statement "__asyncpg_stmt_1__" already exists`). Set
  `ZARA_STATEMENT_CACHE_SIZE=0` and keep pools at size 1.
- **It never answers Terminate.** `Pool.close()` waits forever; the runtime
  closes with a timeout and then terminates, which is why it does.

It is a development tool. Production is PostgreSQL 18 on CT 201; CI can use
the `pg-test` compose profile (`pgvector/pgvector:pg18`) instead.
