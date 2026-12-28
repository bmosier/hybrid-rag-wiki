"""zara-api: one origin for the wiki, the search page, the ask page and the API.

One hostname (wiki.example.internal) so the pages and the API are same-origin and
there is no CORS story.

Fences, each from the architecture review (ADR 0001):

* **Only Caddy may connect.** Requests must come from a trusted proxy
  (ZARA_TRUSTED_PROXIES, default loopback); otherwise port
  8080 would bypass whatever gate Caddy carries, and X-Forwarded-For could be
  forged. /healthz* stays open for Gatus.
* **Ask is rationed.** Hatchet queues work but never refuses it, so the API
  does: one pending answer per client and three in total, then 429 -- with
  the extractive answer, which is always free.
* **POST starts work, GET only reads it.** A cross-site page can make a
  browser GET a URL; it cannot make it POST JSON without a preflight this API
  never approves. So nothing a link can trigger costs CPU.
* **A strict CSP**: script-src 'self'. Inline scripts are disallowed so an
  inline script under that policy renders perfectly and does nothing.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import time
from collections import defaultdict, deque
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from zara import ops
from zara.runtime import Runtime
from zara.search.engine import SearchEngine
from zara.site.paths import doc_url
from zara.util import sha256

log = logging.getLogger("zara.api")

FINAL = {"grounded", "partial", "ungrounded", "not-in-sources", "extractive", "failed", "refused"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class AskBody(BaseModel):
    q: str = Field(min_length=2, max_length=500)


class FeedbackBody(BaseModel):
    answer_id: int | None = None
    query_log_id: int | None = None
    verdict: int = Field(ge=-1, le=1)
    note: str | None = Field(default=None, max_length=1000)


class Limiter:
    """Sliding-window rate limits per client. In memory: one API process."""

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque] = defaultdict(deque)

    def allow(self, bucket: str, client: str, per_minute: int) -> bool:
        q = self.hits[(bucket, client)]
        now = time.monotonic()
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= per_minute:
            return False
        q.append(now)
        return True


def _networks(spec: str) -> list:
    out = []
    for part in [p.strip() for p in spec.split(",") if p.strip()]:
        out.append(ipaddress.ip_network(part if "/" in part else f"{part}/32", strict=False))
    return out


def create_app(rt: Runtime | None = None) -> FastAPI:
    app = FastAPI(title="hybrid-rag-wiki", docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    state: dict = {"rt": rt}
    trusted = _networks(os.environ.get("ZARA_TRUSTED_PROXIES", "127.0.0.1,::1"))
    allow_direct = os.environ.get("ZARA_ALLOW_DIRECT") == "1"
    limiter = Limiter()

    @app.on_event("startup")
    async def _startup() -> None:
        if state["rt"] is None:
            state["rt"] = await Runtime(name="api", pool_max=int(os.environ.get("ZARA_API_POOL", "4"))).start()
        r: Runtime = state["rt"]
        state["engine"] = SearchEngine(r.cfg, r.pool, r.embedders(), r.reranker)
        # Warm the active space's model so the first query does not pay for loading it.
        try:
            space = await state["engine"].active_space()
            if space and space in r.embedders():
                await r.embedder(space).embed_query("warm up")
        except Exception as exc:  # noqa: BLE001
            log.warning("could not warm the embedding model: %r", exc)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        if state.get("rt") is not None:
            await state["rt"].close()

    def client_of(request: Request) -> tuple[str, bool]:
        peer = request.client.host if request.client else "0.0.0.0"
        try:
            is_trusted = any(ipaddress.ip_address(peer) in n for n in trusted)
        except ValueError:
            is_trusted = False
        if is_trusted:
            fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            return (fwd or peer), True
        return peer, False

    @app.middleware("http")
    async def fences(request: Request, call_next):
        client, via_proxy = client_of(request)
        if not via_proxy and not allow_direct and not request.url.path.startswith("/healthz"):
            return PlainTextResponse("connect through the configured reverse proxy\n", status_code=403)
        request.state.client = sha256("zara-client", client)[:16]   # a hash in the ledger, never an address
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    # --- health ----------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        """Static build info -- the page Gatus reads through Caddy."""
        p = _site_file("healthz/build.json")
        if p is None:
            return JSONResponse({"ok": False, "error": "no site built yet"}, status_code=503)
        return JSONResponse(json.loads(p.read_text()) | {"ok": True})

    @app.get("/healthz/api")
    async def healthz_api():
        r: Runtime = state["rt"]
        try:
            async with r.pool.acquire() as conn:
                space = await conn.fetchval("SELECT key FROM ledger.embed_space WHERE state='active'")
                chunks = await conn.fetchval("SELECT count(*) FROM zara.chunk")
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": f"database: {exc!r}"[:300]}, status_code=503)
        ok = bool(space) and chunks > 0
        return JSONResponse({"ok": ok, "space": space, "chunks": chunks,
                             "events": {"published": r.events.published, "failures": r.events.failures,
                                        "last_error": r.events.last_error}},
                            status_code=200 if ok else 503)

    @app.get("/healthz/ingest")
    async def healthz_ingest():
        """Watch-for-absence: 503 when the watcher has not polled for 20 minutes,
        or a source has been behind its Gitea head for over an hour."""
        r: Runtime = state["rt"]
        async with r.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT id, head_sha, watermark_sha, polled_at, poll_error,
                          extract(epoch FROM now() - polled_at) AS poll_age,
                          extract(epoch FROM now() - coalesce(watermark_at, 'epoch')) AS wm_age
                   FROM zara.source""")
        problems, out = [], []
        for s in rows:
            behind = s["head_sha"] and s["head_sha"] != s["watermark_sha"]
            if s["poll_age"] is None or s["poll_age"] > 1200:
                problems.append(f"{s['id']}: not polled for {int(s['poll_age'] or -1)} s")
            if behind and (s["wm_age"] or 0) > 3600:
                problems.append(f"{s['id']}: behind Gitea for over an hour")
            out.append({"id": s["id"], "head": s["head_sha"], "watermark": s["watermark_sha"],
                        "poll_age_s": int(s["poll_age"] or -1), "poll_error": s["poll_error"]})
        if not rows:
            problems.append("no sources have been polled yet")
        return JSONResponse({"ok": not problems, "problems": problems, "sources": out},
                            status_code=200 if not problems else 503)

    # --- search -----------------------------------------------------------------------

    @app.get("/api/search")
    async def search(request: Request, q: str, k: int = 10, history: bool | None = None,
                     superseded: bool = False, space: str | None = None, profile: str = "default"):
        r: Runtime = state["rt"]
        if not limiter.allow("search", request.state.client, 60):
            raise HTTPException(429, "slow down: 60 searches a minute")
        q = q.strip()[: r.cfg.max_query_chars]
        if not q:
            raise HTTPException(400, "empty query")
        t0 = time.perf_counter()
        res = await state["engine"].search(q, k=min(max(k, 1), 30), history=history,
                                           include_superseded=superseded, space=space, profile=profile)
        body = res.as_dict()
        async with r.pool.acquire() as conn:
            qid = await conn.fetchval(
                """INSERT INTO ledger.query_log (query, mode, space, profile, latency_ms, results, client)
                   VALUES ($1,'search',$2,$3,$4,$5,$6) RETURNING id""",
                q, res.space, profile, int((time.perf_counter() - t0) * 1000),
                [{"chunk_id": x.chunk_id, "path": x.path, "anchor": x.anchor, "content_sha": x.content_sha,
                  "tier": x.tier, "score": x.score} for x in res.results], request.state.client)
        body["query_log_id"] = qid
        asyncio.create_task(r.events.publish("search.query.answered", {
            "query_log_id": qid, "results": len(res.results), "history": len(res.history),
            "card": res.card.key if res.card else None, "ms": res.timings_ms.get("total"),
            "degraded": res.degraded}))
        return body

    # --- ask ----------------------------------------------------------------------------

    @app.post("/api/ask")
    async def ask(request: Request, body: AskBody):
        r: Runtime = state["rt"]
        client = request.state.client
        if not limiter.allow("ask", client, r.cfg.ask_rate_per_min):
            raise HTTPException(429, f"slow down: {r.cfg.ask_rate_per_min} questions a minute")
        out = await ops.answer_start(r, state["engine"], body.q.strip(), client)
        if out["status"] != "pending":
            out["note"] = {"extractive": "no chat model is plugged in — this is the extractive answer",
                           "not-in-sources": "nothing in the documents passed the relevance floor"}.get(out["status"])
            return out
        async with r.pool.acquire() as conn:
            pending_mine = await conn.fetchval(
                "SELECT count(*) FROM ledger.answer WHERE status IN ('pending','streaming') AND client=$1 AND id<>$2",
                client, out["answer_id"])
            pending_all = await conn.fetchval(
                "SELECT count(*) FROM ledger.answer WHERE status IN ('pending','streaming') AND id<>$1 "
                "AND at > now() - interval '15 minutes'", out["answer_id"])
        if pending_mine >= 1 or pending_all >= 3:
            await _set_status(r, out["answer_id"], "refused")
            out.update(status="refused", note="the model is busy — here is the extractive answer")
            return JSONResponse(out, status_code=429)
        try:
            from zara.hatchet_app.workflows import GenerateInput, generate
            ref = await asyncio.wait_for(generate.aio_run_no_wait(
                GenerateInput(answer_id=out["answer_id"], model=r.cfg.chat.model)), 3)
            async with r.pool.acquire() as conn:
                await conn.execute("UPDATE ledger.answer SET hatchet_run_id=$2 WHERE id=$1",
                                   out["answer_id"], ref.workflow_run_id)
            out["stream_url"] = f"/api/ask/{out['answer_id']}/stream"
        except Exception as exc:  # noqa: BLE001 -- Hatchet down: the floor stands
            log.warning("generate not triggered: %r", exc)
            await _set_status(r, out["answer_id"], "extractive")
            out.update(status="extractive", note="generation is unavailable right now — extractive answer only")
        return out

    @app.get("/api/ask/{answer_id}/stream")
    async def ask_stream(answer_id: int):
        r: Runtime = state["rt"]
        return StreamingResponse(_sse(r, answer_id), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/answer/{answer_id}")
    async def answer(answer_id: int):
        r: Runtime = state["rt"]
        async with r.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM ledger.answer WHERE id=$1", answer_id)
        if row is None:
            raise HTTPException(404, "no such answer")
        d = dict(row)
        d["sources"] = [{k: v for k, v in s.items() if k != "text"} for s in d["sources"]]
        return d

    @app.post("/api/feedback")
    async def feedback(request: Request, body: FeedbackBody):
        r: Runtime = state["rt"]
        if not limiter.allow("feedback", request.state.client, 30):
            raise HTTPException(429, "slow down")
        async with r.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO ledger.feedback (query_log_id, answer_id, verdict, note, client)
                   VALUES ($1,$2,$3,$4,$5)""",
                body.query_log_id, body.answer_id, body.verdict, body.note, request.state.client)
        asyncio.create_task(r.events.publish("feedback.recorded", body.model_dump()))
        return {"ok": True}

    # --- the graph and crawl surfaces -----------------------------------------------------

    @app.get("/api/entity/{kind}/{key:path}")
    async def entity(kind: str, key: str):
        r: Runtime = state["rt"]
        async with r.pool.acquire() as conn:
            e = await conn.fetchrow("SELECT * FROM zara.entity WHERE kind=$1 AND key=$2", kind, key)
            if e is None:
                raise HTTPException(404, "no such entity")
            edges = await conn.fetch(
                """SELECT ed.rel, ed.src = $1 AS outgoing, o.kind, o.key, o.name, o.state
                   FROM zara.edge ed JOIN zara.entity o ON o.id = CASE WHEN ed.src=$1 THEN ed.dst ELSE ed.src END
                   WHERE $1 IN (ed.src, ed.dst) ORDER BY ed.rel, o.key""", e["id"])
            mentions = await conn.fetch(
                """SELECT d.path, c.anchor, c.heading, m.count FROM zara.mention m
                   JOIN zara.chunk c ON c.id=m.chunk_id JOIN zara.doc d ON d.id=c.doc_id
                   WHERE m.entity_id=$1 ORDER BY m.count DESC LIMIT 50""", e["id"])
        return {"entity": dict(e), "edges": [dict(x) for x in edges], "mentions": [dict(x) for x in mentions]}

    @app.get("/api/graph")
    async def graph(center: str | None = None, depth: int = 1):
        """The neighbourhood of one entity (``kind:key``), walked with a recursive CTE."""
        r: Runtime = state["rt"]
        if not center or ":" not in center:
            raise HTTPException(400, "center=kind:key")
        kind, key = center.split(":", 1)
        depth = min(max(depth, 1), 3)
        async with r.pool.acquire() as conn:
            rows = await conn.fetch(
                """WITH RECURSIVE walk(id, d) AS (
                     SELECT id, 0 FROM zara.entity WHERE kind=$1 AND key=$2
                     UNION
                     SELECT CASE WHEN e.src = w.id THEN e.dst ELSE e.src END, w.d + 1
                     FROM walk w JOIN zara.edge e ON w.id IN (e.src, e.dst)
                     WHERE w.d < $3 AND e.rel <> 'co_mentioned'
                   ) CYCLE id SET is_cycle USING path
                   SELECT DISTINCT en.id, en.kind, en.key, en.name, en.state FROM walk
                   JOIN zara.entity en ON en.id = walk.id LIMIT 400""", kind, key, depth)
            ids = [x["id"] for x in rows]
            edges = await conn.fetch(
                "SELECT src, dst, rel FROM zara.edge WHERE src = ANY($1::bigint[]) AND dst = ANY($1::bigint[])", ids)
        return {"nodes": [dict(x) for x in rows], "edges": [dict(x) for x in edges]}

    @app.get("/api/crawl")
    async def crawl(limit: int = 500):
        """Documents in PageRank order, with content hashes: fetch hubs first,
        re-fetch only what changed."""
        r: Runtime = state["rt"]
        async with r.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT d.source_id, d.path, d.title, d.subject_state, d.doc_state, d.blob_sha,
                          d.last_commit_at, coalesce(e.pagerank, 0) AS pagerank
                   FROM zara.doc d LEFT JOIN zara.entity e ON e.kind='doc' AND e.key=d.path
                   WHERE d.deleted_at IS NULL ORDER BY pagerank DESC LIMIT $1""", min(limit, 5000))
        return [{"url": doc_url(x["source_id"], x["path"]), "path": x["path"], "title": x["title"],
                 "subject_state": x["subject_state"], "doc_state": x["doc_state"], "etag": x["blob_sha"],
                 "last_commit_at": x["last_commit_at"], "pagerank": round(float(x["pagerank"]), 6)}
                for x in rows]

    # --- the static wiki ---------------------------------------------------------------------

    def _site_root() -> Path | None:
        r: Runtime = state["rt"]
        cur = r.cfg.site_dir / "current"
        return cur.resolve() if cur.exists() else None

    def _site_file(rel: str) -> Path | None:
        root = _site_root()
        if root is None:
            return None
        p = (root / rel).resolve()
        if root not in p.parents and p != root:
            return None
        if p.is_dir():
            p = p / "index.html"
        return p if p.is_file() else None

    @app.get("/{path:path}")
    async def static(path: str):
        # The symlink is resolved per request, so a site swap takes effect at
        # once and a request in flight keeps reading the build it started on.
        p = _site_file(path)
        if p is None:
            if path and not path.endswith("/") and _site_file(path + "/") is not None:
                return Response(status_code=308, headers={"Location": f"/{path}/"})
            nf = _site_file("404.html")
            return Response(nf.read_text() if nf else "not found", status_code=404, media_type="text/html")
        headers = {"Cache-Control": "no-cache" if p.suffix in (".html", ".json", ".txt", ".xml") else "max-age=3600"}
        return FileResponse(p, headers=headers)

    return app


async def _set_status(r: Runtime, answer_id: int, status: str) -> None:
    async with r.pool.acquire() as conn:
        await conn.execute("UPDATE ledger.answer SET status=$2, finished_at=now() WHERE id=$1", answer_id, status)


async def _sse(r: Runtime, answer_id: int):
    def fmt(event: str, data: dict) -> str:
        return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"

    async with r.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT status, text, unsupported, support_ratio, hatchet_run_id "
                                  "FROM ledger.answer WHERE id=$1", answer_id)
    if row is None:
        yield fmt("final", {"status": "failed", "text": "no such answer", "unsupported": []})
        return
    if row["status"] in FINAL or not row["hatchet_run_id"]:
        yield fmt("final", {"status": row["status"], "text": row["text"] or "",
                            "unsupported": row["unsupported"], "support_ratio": row["support_ratio"]})
        return

    queue: asyncio.Queue = asyncio.Queue()
    run_id = row["hatchet_run_id"]

    async def pump():
        from zara.hatchet_app.client import hatchet
        try:
            async for chunk in hatchet.runs.subscribe_to_stream(run_id):
                try:
                    await queue.put(("snapshot", json.loads(chunk)))
                except json.JSONDecodeError:
                    continue
        except Exception as exc:  # noqa: BLE001 -- the stream is a view; Postgres is the record
            log.info("stream for %s ended: %r", run_id, exc)

    async def watch():
        from zara.hatchet_app.client import hatchet
        ticks = 0
        while True:
            await asyncio.sleep(1)
            ticks += 1
            async with r.pool.acquire() as conn:
                cur = await conn.fetchrow("SELECT status, text, unsupported, support_ratio FROM ledger.answer "
                                          "WHERE id=$1", answer_id)
            if cur["status"] in FINAL:
                await queue.put(("final", {"status": cur["status"], "text": cur["text"] or "",
                                           "unsupported": cur["unsupported"],
                                           "support_ratio": cur["support_ratio"]}))
                return
            if ticks % 3 == 0 and cur["status"] == "pending":
                try:
                    st = await hatchet.runs.aio_get_status(run_id)
                    await queue.put(("queue", {"state": str(getattr(st, "value", st)).lower()}))
                except Exception:  # noqa: BLE001
                    pass

    tasks = [asyncio.create_task(pump()), asyncio.create_task(watch())]
    deadline = time.monotonic() + 12 * 60
    try:
        while time.monotonic() < deadline:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), 15)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield fmt(kind, payload)
            if kind == "final":
                return
        yield fmt("final", {"status": "failed", "text": "timed out waiting for the model", "unsupported": []})
    finally:
        for t in tasks:
            t.cancel()


def main() -> None:
    import uvicorn
    logging.basicConfig(level=os.environ.get("ZARA_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("ZARA_BIND", "0.0.0.0"),
                port=int(os.environ.get("ZARA_PORT", "8080")), proxy_headers=False,
                log_level=os.environ.get("ZARA_LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
