"""One process's view of the platform: config, pool, events, models.

Built once per process (worker, API, watcher, CLI). Models load lazily and are
shared; the pool is small on purpose -- the shared Postgres on CT 201 allows
100 connections and this project's budget is ten (ADR 0001).
"""

from __future__ import annotations

import asyncio
import logging
import os

import asyncpg

from zara import config as config_mod
from zara.config import Config
from zara.corpus.source import GitSource
from zara.db import migrate
from zara.db.pool import pool as make_pool
from zara.events import Events
from zara.llm.providers import (CallRecord, ChatModel, Embedder, Reranker, make_chat,
                                make_embedder, make_reranker)

log = logging.getLogger("zara.runtime")


class Runtime:
    def __init__(self, cfg: Config | None = None, name: str = "hybrid-rag-wiki", pool_max: int | None = None,
                 statement_cache_size: int | None = None) -> None:
        self.cfg = cfg or config_mod.load()
        self.name = name
        self.pool_max = pool_max or self.cfg.pool_max
        # 0 for PGlite (one backend shared by every connection, so named
        # prepared statements collide) and for any transaction-mode pooler.
        env_cache = os.environ.get("ZARA_STATEMENT_CACHE_SIZE")
        self.statement_cache_size = statement_cache_size if statement_cache_size is not None else (
            int(env_cache) if env_cache else None)
        self.pool: asyncpg.Pool | None = None
        self.events = Events(self.cfg, source=name)
        self._embedders: dict[str, Embedder] = {}
        self._reranker: Reranker | None = None
        self._chat: ChatModel | None = None

    async def start(self, check_schema: bool = True) -> "Runtime":
        dsn = self.cfg.dsn
        if not dsn:
            raise RuntimeError(f"no database: set {self.cfg.database_dsn_env}")
        if self.statement_cache_size is not None:
            self.pool = await asyncpg.create_pool(
                dsn, min_size=1, max_size=self.pool_max, statement_cache_size=self.statement_cache_size,
                init=_init_conn, server_settings={"application_name": f"zara/{self.name}"})
        else:
            self.pool = await make_pool(dsn, self.pool_max)
        if check_schema:
            async with self.pool.acquire() as conn:
                await migrate.check(conn)
        return self

    async def close(self) -> None:
        await self.events.close()
        if self.pool is not None:
            try:
                await asyncio.wait_for(self.pool.close(), 10)
            except asyncio.TimeoutError:
                # A server that never answers Terminate (PGlite) would hang
                # the process on exit; the connections are ours to drop.
                self.pool.terminate()

    # --- models ---------------------------------------------------------------------

    async def record_call(self, rec: CallRecord) -> None:
        """Every model call → ledger.llm_call; chat and rerank calls → the spine too."""
        if self.pool is None:
            return
        try:
            async with self.pool.acquire() as conn:
                await conn.execute(
                    """INSERT INTO ledger.llm_call (role, provider, model, template_sha, items,
                         input_tokens, output_tokens, latency_ms, ok, error)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                    rec.role, rec.provider, rec.model, rec.template, rec.items, rec.input_tokens,
                    rec.output_tokens, rec.latency_ms, rec.ok, rec.error)
        except Exception as exc:  # noqa: BLE001 -- the ledger must never fail the call
            log.warning("llm_call not recorded: %r", exc)
        if rec.role in ("chat", "rerank"):
            asyncio.create_task(self.events.publish("llm.call.completed", {
                "role": rec.role, "model": rec.model, "template": rec.template, "ok": rec.ok,
                "latency_ms": rec.latency_ms, "input_tokens": rec.input_tokens,
                "output_tokens": rec.output_tokens, "error": rec.error}))

    def embedder(self, space_id: str) -> Embedder:
        if space_id not in self._embedders:
            self._embedders[space_id] = make_embedder(self.cfg.space(space_id), self.cfg.models_dir,
                                                      self.record_call)
        return self._embedders[space_id]

    def embedders(self) -> dict[str, Embedder]:
        return {s.id: self.embedder(s.id) for s in self.cfg.spaces}

    @property
    def reranker(self) -> Reranker | None:
        if self._reranker is None and self.cfg.rerank.provider != "none":
            self._reranker = make_reranker(self.cfg.rerank, self.cfg.models_dir, self.record_call)
        return self._reranker

    @property
    def chat(self) -> ChatModel | None:
        if self._chat is None and self.cfg.chat.provider != "none":
            self._chat = make_chat(self.cfg.chat, self.record_call)
        return self._chat

    def git(self, source_id: str) -> GitSource:
        return GitSource(self.cfg.source(source_id), self.cfg.sources_dir)

    def gits(self) -> dict[str, GitSource]:
        return {s.id: GitSource(s, self.cfg.sources_dir) for s in self.cfg.sources}


async def _init_conn(conn: asyncpg.Connection) -> None:
    from zara.db.pool import _init
    await _init(conn)
