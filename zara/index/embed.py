"""Embedding spaces and the embedding backlog.

A space is a decision recorded in ``ledger.embed_space``. The first space ever
registered becomes active on its own -- there is nothing to compare it with.
Every later one starts ``building``, is filled by the backlog like any other,
and becomes active only by ``zara spaces activate`` after an evaluation says
it earned it. Rolling back is activating the previous one again; its vectors
are still there.
"""

from __future__ import annotations

import asyncpg

from zara.config import SpaceConfig
from zara.llm.providers import Embedder


async def ensure_space(conn: asyncpg.Connection, space: SpaceConfig) -> str:
    """Register a configured space; return its state."""
    row = await conn.fetchrow("SELECT state, dims FROM ledger.embed_space WHERE key=$1", space.id)
    if row is not None:
        if row["dims"] != space.dims:
            raise RuntimeError(
                f"space {space.id} is registered with {row['dims']} dims but configured with "
                f"{space.dims}. A different model or size is a NEW space: give it a new id.")
        return row["state"]
    async with conn.transaction():
        await conn.execute(
            """INSERT INTO ledger.embed_space (key, provider, model, dims, query_prefix, doc_prefix)
               VALUES ($1,$2,$3,$4,$5,$6)""",
            space.id, space.provider, space.model or space.id, space.dims,
            space.query_prefix, space.doc_prefix)
        has_active = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM ledger.embed_space WHERE state='active')")
        if not has_active:
            await conn.execute(
                "UPDATE ledger.embed_space SET state='active', activated_at=now() WHERE key=$1",
                space.id)
            return "active"
    return "building"


async def active_space(conn: asyncpg.Connection) -> str | None:
    return await conn.fetchval("SELECT key FROM ledger.embed_space WHERE state='active'")


async def activate(conn: asyncpg.Connection, key: str) -> None:
    async with conn.transaction():
        exists = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM ledger.embed_space WHERE key=$1)", key)
        if not exists:
            raise KeyError(f"no embedding space {key!r}")
        await conn.execute(
            "UPDATE ledger.embed_space SET state='building' WHERE state='active' AND key<>$1", key)
        await conn.execute(
            "UPDATE ledger.embed_space SET state='active', activated_at=now() WHERE key=$1", key)


async def backlog(conn: asyncpg.Connection, space: str, limit: int = 10_000) -> list[asyncpg.Record]:
    """Chunks with no embedding in ``space``, or one made from different text."""
    return await conn.fetch(
        """SELECT c.id, c.embed_input_sha, c.context, c.content
           FROM zara.chunk c
           JOIN zara.doc d ON d.id = c.doc_id AND d.deleted_at IS NULL
           LEFT JOIN zara.chunk_embedding e ON e.chunk_id = c.id AND e.space = $1
           WHERE e.chunk_id IS NULL OR e.input_sha IS DISTINCT FROM c.embed_input_sha
           ORDER BY c.id LIMIT $2""", space, limit)


async def backlog_count(conn: asyncpg.Connection, space: str) -> int:
    return await conn.fetchval(
        """SELECT count(*) FROM zara.chunk c
           JOIN zara.doc d ON d.id = c.doc_id AND d.deleted_at IS NULL
           LEFT JOIN zara.chunk_embedding e ON e.chunk_id = c.id AND e.space = $1
           WHERE e.chunk_id IS NULL OR e.input_sha IS DISTINCT FROM c.embed_input_sha""", space)


async def embed_ids(pool: asyncpg.Pool, embedder: Embedder, ids: list) -> int:
    """Embed the given chunks into the embedder's space. Returns rows written.

    The model call happens OUTSIDE any transaction -- a transaction held open
    across a CPU-bound model call is a lock held for seconds on the shared
    instance. The write is guarded on the chunk's current input hash, so a
    chunk that changed while the batch was in flight is skipped, not
    overwritten with a stale vector.
    """
    if not ids:
        return 0
    space = embedder.space
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, embed_input_sha, context, content FROM zara.chunk
               WHERE id = ANY($1::uuid[]) ORDER BY id""", ids)
    if not rows:
        return 0
    texts = [f"{r['context']}\n\n{r['content']}" for r in rows]
    vectors = await embedder.embed_documents(texts)
    async with pool.acquire() as conn:
        result = await conn.executemany(
            """INSERT INTO zara.chunk_embedding (space, dims, chunk_id, input_sha, embedding)
               SELECT $1, $2, $3, $4, $5
               WHERE EXISTS (SELECT 1 FROM zara.chunk WHERE id=$3 AND embed_input_sha=$4)
               ON CONFLICT (space, chunk_id) DO UPDATE
                 SET input_sha=EXCLUDED.input_sha, embedding=EXCLUDED.embedding, created_at=now()""",
            [(space.id, space.dims, r["id"], r["embed_input_sha"], v) for r, v in zip(rows, vectors)])
    return len(rows)


async def embed_backlog(pool: asyncpg.Pool, embedder: Embedder, batch: int = 128,
                        limit: int = 100_000) -> int:
    """Drain the backlog for one space -- the CLI path and the sweep's body."""
    total = 0
    while total < limit:
        async with pool.acquire() as conn:
            todo = await backlog(conn, embedder.space.id, batch)
        if not todo:
            break
        total += await embed_ids(pool, embedder, [r["id"] for r in todo])
    return total
