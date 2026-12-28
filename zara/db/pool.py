"""The connection pool, with pgvector codecs registered on every connection.

The shared instance on CT 201 allows 100 connections and other services share it by
other tenants, Hatchet's broker being the biggest. This project's budget is
ten: a pool of at most five in the worker and five in the API. The pool is
created lazily so importing this module never dials the database.
"""

from __future__ import annotations

import asyncio
import json

import asyncpg
from pgvector.asyncpg import register_vector

_pools: dict[str, asyncpg.Pool] = {}
_lock = asyncio.Lock()


async def _init(conn: asyncpg.Connection) -> None:
    await register_vector(conn)
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def pool(dsn: str, max_size: int = 5) -> asyncpg.Pool:
    if dsn not in _pools:
        async with _lock:
            if dsn not in _pools:
                _pools[dsn] = await asyncpg.create_pool(
                    dsn, min_size=1, max_size=max_size, init=_init,
                    command_timeout=120, max_inactive_connection_lifetime=300,
                    server_settings={"application_name": "hybrid-rag-wiki"})
    return _pools[dsn]


async def close_all() -> None:
    for p in list(_pools.values()):
        await p.close()
    _pools.clear()
