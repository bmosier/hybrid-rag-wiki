"""Providers for the four model roles.

``openai`` is the workhorse: one small HTTP client for any server that speaks
the OpenAI API -- llama.cpp's server, Ollama, vLLM, TEI, Infinity, LocalAI.
Plugging a model in later is a config change, never a code change.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from zara.config import ModelConfig, SpaceConfig
from zara.util import truncate_tokens


@dataclass
class CallRecord:
    role: str
    provider: str
    model: str
    template: str | None
    items: int
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    ok: bool
    error: str | None = None


# A sink for CallRecords. The db layer supplies one that inserts into
# llm_call; tests supply a list.append. Providers never import the db.
CallSink = Callable[[CallRecord], Awaitable[None]]


async def _noop_sink(_: CallRecord) -> None:
    return None


class ModelUnavailable(RuntimeError):
    """The role is bound but the model did not answer. Callers degrade."""


# --- embeddings ------------------------------------------------------------------

class Embedder(Protocol):
    space: SpaceConfig

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


class _EmbedderBase:
    def __init__(self, space: SpaceConfig, sink: CallSink = _noop_sink) -> None:
        self.space = space
        self.sink = sink

    def _prep_docs(self, texts: list[str]) -> list[str]:
        return [truncate_tokens(self.space.doc_prefix + t, self.space.max_tokens) for t in texts]

    def _prep_query(self, text: str) -> str:
        return truncate_tokens(self.space.query_prefix + text, self.space.max_tokens)

    async def _logged(self, n: int, fn: Callable[[], Awaitable[list[list[float]]]]) -> list[list[float]]:
        t0 = time.perf_counter()
        try:
            out = await fn()
        except Exception as exc:  # noqa: BLE001
            await self.sink(CallRecord("embed", self.space.provider, self.space.model or self.space.id,
                                       None, n, None, None, _ms(t0), False, repr(exc)[:500]))
            raise ModelUnavailable(f"embedding space {self.space.id}: {exc!r}") from exc
        await self.sink(CallRecord("embed", self.space.provider, self.space.model or self.space.id,
                                   None, n, None, None, _ms(t0), True))
        for v in out:
            if len(v) != self.space.dims:
                raise ModelUnavailable(
                    f"space {self.space.id} declares {self.space.dims} dims, model returned {len(v)}")
        return out

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        prepped = self._prep_docs(texts)
        return await self._logged(len(texts), lambda: self._embed(prepped))

    async def embed_query(self, text: str) -> list[float]:
        prepped = [self._prep_query(text)]
        return (await self._logged(1, lambda: self._embed(prepped)))[0]

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


class HashEmbedder(_EmbedderBase):
    """Feature hashing over unigrams and bigrams. Deterministic and model-free.

    Not a semantic model -- it is lexical similarity in vector clothing. It
    exists so tests and CI exercise the whole dense path (storage, index,
    fusion) without downloading anything.
    """

    _TOK = re.compile(r"[a-z0-9_.\-/]+")

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        d = self.space.dims
        vec = [0.0] * d
        toks = self._TOK.findall(text.lower())
        feats = toks + [f"{a} {b}" for a, b in zip(toks, toks[1:])]
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            vec[h % d] += 1.0 if (h >> 63) & 1 else -1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]


class FastEmbedEmbedder(_EmbedderBase):
    """In-process ONNX. The model loads lazily, once per process, in a thread."""

    _models: dict[str, object] = {}
    _lock = asyncio.Lock()

    def __init__(self, space: SpaceConfig, cache_dir: str | Path | None = None,
                 sink: CallSink = _noop_sink) -> None:
        super().__init__(space, sink)
        self.cache_dir = str(cache_dir) if cache_dir else None

    async def _model(self):
        key = self.space.model
        if key not in self._models:
            async with self._lock:
                if key not in self._models:
                    from fastembed import TextEmbedding  # optional dependency
                    threads = int(self.space.options.get("threads", os.cpu_count() or 2))
                    self._models[key] = await asyncio.to_thread(
                        TextEmbedding, model_name=key, cache_dir=self.cache_dir, threads=threads)
        return self._models[key]

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        model = await self._model()

        def run() -> list[list[float]]:
            return [v.tolist() for v in model.embed(texts, batch_size=self.space.batch)]

        return await asyncio.to_thread(run)


class OpenAIEmbedder(_EmbedderBase):
    """``POST {base_url}/embeddings`` -- llama.cpp --embedding, Ollama, vLLM, TEI, Infinity."""

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        headers = _auth(self.space.api_key_env)
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(f"{_base(self.space.base_url)}/embeddings",
                                  json={"model": self.space.model, "input": texts}, headers=headers)
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d.get("index", 0))
            return [d["embedding"] for d in data]


def make_embedder(space: SpaceConfig, models_dir: str | Path | None = None,
                  sink: CallSink = _noop_sink) -> Embedder:
    if space.provider == "hash":
        return HashEmbedder(space, sink)
    if space.provider == "fastembed":
        return FastEmbedEmbedder(space, models_dir, sink)
    if space.provider == "openai":
        return OpenAIEmbedder(space, sink)
    raise ValueError(f"unknown embedding provider {space.provider!r}")


# --- rerank ------------------------------------------------------------------------

class Reranker(Protocol):
    async def rerank(self, query: str, docs: list[str]) -> list[float]: ...


class FastEmbedReranker:
    _models: dict[str, object] = {}

    def __init__(self, cfg: ModelConfig, cache_dir: str | Path | None = None,
                 sink: CallSink = _noop_sink) -> None:
        self.cfg, self.cache_dir, self.sink = cfg, cache_dir, sink

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        t0 = time.perf_counter()
        try:
            if self.cfg.model not in self._models:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
                self._models[self.cfg.model] = await asyncio.to_thread(
                    TextCrossEncoder, model_name=self.cfg.model,
                    cache_dir=str(self.cache_dir) if self.cache_dir else None)
            model = self._models[self.cfg.model]
            scores = await asyncio.to_thread(lambda: list(model.rerank(query, docs)))
        except Exception as exc:  # noqa: BLE001
            await self.sink(CallRecord("rerank", "fastembed", self.cfg.model, None, len(docs),
                                       None, None, _ms(t0), False, repr(exc)[:500]))
            raise ModelUnavailable(repr(exc)) from exc
        await self.sink(CallRecord("rerank", "fastembed", self.cfg.model, None, len(docs),
                                   None, None, _ms(t0), True))
        return [float(s) for s in scores]


class OpenAIReranker:
    """Cohere/Jina-shaped ``/rerank`` (llama.cpp, Infinity, vLLM) or TEI's own shape."""

    def __init__(self, cfg: ModelConfig, sink: CallSink = _noop_sink) -> None:
        self.cfg, self.sink = cfg, sink

    async def rerank(self, query: str, docs: list[str]) -> list[float]:
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.cfg.timeout_s) as client:
                if self.cfg.flavor == "tei":
                    r = await client.post(f"{_base(self.cfg.base_url)}/rerank",
                                          json={"query": query, "texts": docs},
                                          headers=_auth(self.cfg.api_key_env))
                    r.raise_for_status()
                    pairs = [(d["index"], d["score"]) for d in r.json()]
                else:
                    r = await client.post(f"{_base(self.cfg.base_url)}/rerank",
                                          json={"model": self.cfg.model, "query": query,
                                                "documents": docs, "top_n": len(docs)},
                                          headers=_auth(self.cfg.api_key_env))
                    r.raise_for_status()
                    pairs = [(d["index"], d.get("relevance_score", d.get("score", 0.0)))
                             for d in r.json()["results"]]
        except Exception as exc:  # noqa: BLE001
            await self.sink(CallRecord("rerank", "openai", self.cfg.model, None, len(docs),
                                       None, None, _ms(t0), False, repr(exc)[:500]))
            raise ModelUnavailable(repr(exc)) from exc
        scores = [0.0] * len(docs)
        for i, s in pairs:
            scores[i] = float(s)
        await self.sink(CallRecord("rerank", "openai", self.cfg.model, None, len(docs),
                                   None, None, _ms(t0), True))
        return scores


def make_reranker(cfg: ModelConfig, models_dir: str | Path | None = None,
                  sink: CallSink = _noop_sink) -> Reranker | None:
    if cfg.provider == "none":
        return None
    if cfg.provider == "fastembed":
        return FastEmbedReranker(cfg, models_dir, sink)
    if cfg.provider == "openai":
        return OpenAIReranker(cfg, sink)
    raise ValueError(f"unknown rerank provider {cfg.provider!r}")


# --- chat --------------------------------------------------------------------------

class ChatModel(Protocol):
    cfg: ModelConfig

    def stream(self, messages: list[dict], template: str | None = None) -> AsyncIterator[str]: ...
    async def complete(self, messages: list[dict], template: str | None = None) -> str: ...


class OpenAIChat:
    """Streamed ``/chat/completions``.

    Reasoning models (Qwen3, DeepSeek-R1 distills) stream their thinking as
    ``reasoning_content`` -- dropped here, because an answer box is not the
    place for it. Turning thinking off is a server knob, passed through
    ``extra_body`` (e.g. ``chat_template_kwargs: {enable_thinking: false}``).
    """

    def __init__(self, cfg: ModelConfig, sink: CallSink = _noop_sink) -> None:
        self.cfg, self.sink = cfg, sink

    def _body(self, messages: list[dict], stream: bool) -> dict:
        body = {"model": self.cfg.model, "messages": messages, "stream": stream,
                "temperature": self.cfg.temperature, "max_tokens": self.cfg.max_output_tokens}
        if stream:
            body["stream_options"] = {"include_usage": True}
        body.update(self.cfg.extra_body)
        return body

    async def stream(self, messages: list[dict], template: str | None = None) -> AsyncIterator[str]:
        t0 = time.perf_counter()
        usage: dict = {}
        out_chars = 0
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.cfg.timeout_s, connect=10)) as client:
                async with client.stream("POST", f"{_base(self.cfg.base_url)}/chat/completions",
                                         json=self._body(messages, True),
                                         headers=_auth(self.cfg.api_key_env)) as r:
                    if r.status_code >= 400:
                        body = (await r.aread()).decode(errors="replace")[:300]
                        raise ModelUnavailable(f"HTTP {r.status_code}: {body}")
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            evt = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        if evt.get("usage"):
                            usage = evt["usage"]
                        for ch in evt.get("choices") or []:
                            piece = (ch.get("delta") or {}).get("content")
                            if piece:
                                out_chars += len(piece)
                                yield piece
        except ModelUnavailable as exc:
            await self._record(template, t0, usage, out_chars, False, str(exc))
            raise
        except Exception as exc:  # noqa: BLE001
            await self._record(template, t0, usage, out_chars, False, repr(exc))
            raise ModelUnavailable(repr(exc)) from exc
        await self._record(template, t0, usage, out_chars, True, None)

    async def complete(self, messages: list[dict], template: str | None = None) -> str:
        return "".join([p async for p in self.stream(messages, template)])

    async def _record(self, template, t0, usage, out_chars, ok, err) -> None:
        await self.sink(CallRecord("chat", "openai", self.cfg.model, template, 1,
                                   usage.get("prompt_tokens"),
                                   usage.get("completion_tokens") or (out_chars // 4 or None),
                                   _ms(t0), ok, (err or None) and err[:500]))


def make_chat(cfg: ModelConfig, sink: CallSink = _noop_sink) -> ChatModel | None:
    if cfg.provider == "none":
        return None
    if cfg.provider == "openai":
        return OpenAIChat(cfg, sink)
    raise ValueError(f"unknown chat provider {cfg.provider!r}")


# --- helpers -------------------------------------------------------------------------

def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def _base(url: str | None) -> str:
    if not url:
        raise ModelUnavailable("no base_url configured")
    return url.rstrip("/")


def _auth(env: str | None) -> dict[str, str]:
    key = os.environ.get(env) if env else None
    return {"Authorization": f"Bearer {key}"} if key else {}
