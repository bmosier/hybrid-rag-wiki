"""Operations: what a Hatchet task or a CLI command actually does.

Every function takes a Runtime and plain arguments and returns a small dict
(Hatchet task outputs must stay small -- ids and counts, never file lists).
zara/hatchet_app wraps these in workflows; zara/cli.py calls them directly, so
the index can always be rebuilt with no engine running at all.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import date, datetime, timezone

from zara import literals
from zara.corpus import lifecycle
from zara.graph.build import rebuild as graph_rebuild
from zara.index import embed as E
from zara.index import ingest as I
from zara.index.staleness import resolve as resolve_doc_state
from zara.runtime import Runtime
from zara.search import answer as A
from zara.search.engine import SearchEngine
from zara.site.paths import chunk_url
from zara.site.render import SiteBuilder

log = logging.getLogger("zara.ops")


# --- ingest --------------------------------------------------------------------------

async def ingest_plan(rt: Runtime, source_id: str, force_full: bool = False,
                      hatchet_run_id: str | None = None) -> dict:
    git = rt.git(source_id)
    async with rt.pool.acquire() as conn:
        p = await I.plan(conn, git, force_full)
        run_id = uuid.uuid4()
        noop = not p.index and not p.tombstone and not force_full
        await conn.execute(
            """INSERT INTO ledger.run (id, kind, source_id, from_sha, to_sha, status, stats, hatchet_run_id)
               VALUES ($1,'ingest',$2,$3,$4,$5,$6,$7)""",
            run_id, source_id, p.from_sha, p.head, "noop" if noop else "running",
            {"index": len(p.index), "tombstone": len(p.tombstone), "full": p.full}, hatchet_run_id)
    if not noop:
        await rt.events.publish(f"ingest.run.started", {
            "run_id": str(run_id), "source": source_id, "from": p.from_sha, "to": p.head,
            "full": p.full, "index": len(p.index), "tombstone": len(p.tombstone)})
    return {"run_id": str(run_id), "source_id": source_id, "head": p.head, "from_sha": p.from_sha,
            "full": p.full, "noop": noop, "n_index": len(p.index), "n_tombstone": len(p.tombstone)}


async def ingest_index(rt: Runtime, plan: dict, force_tombstones: bool = False) -> dict:
    git = rt.git(plan["source_id"])
    await asyncio.to_thread(git.sync)
    async with rt.pool.acquire() as conn:
        index, tomb = await I.paths_for(conn, git, plan["head"], plan["from_sha"], plan["full"])
    stats = await I.index_paths(rt.pool, git, plan["head"], index)
    stats.merge(await I.tombstone(rt.pool, plan["source_id"], tomb, force=force_tombstones))
    await rt.events.publish("ingest.docs.indexed", {
        "run_id": plan["run_id"], "source": plan["source_id"], **stats.as_dict()})
    return stats.as_dict()


async def ingest_graph(rt: Runtime, source_id: str) -> dict:
    cfg = rt.cfg.source(source_id)
    stats = await graph_rebuild(rt.pool, source_id, cfg.registry)
    await rt.events.publish("graph.rebuilt", {"source": source_id, **stats})
    return stats


async def build_site(rt: Runtime, reason: str = "") -> dict:
    t0 = time.perf_counter()
    stats = await SiteBuilder(rt.cfg, rt.pool, rt.gits()).build()
    stats["seconds"] = round(time.perf_counter() - t0, 2)
    await rt.events.publish("site.published", {"reason": reason, **stats})
    return stats


async def ingest_finalize(rt: Runtime, plan: dict, stats: dict) -> dict:
    async with rt.pool.acquire() as conn:
        moved = await I.finalize(conn, plan["source_id"], plan["from_sha"], plan["head"])
        await conn.execute(
            """UPDATE ledger.run SET status='succeeded', finished_at=now(), stats=stats || $2::jsonb
               WHERE id=$1""", uuid.UUID(plan["run_id"]), {"result": stats, "watermark_moved": moved})
    summary = {"run_id": plan["run_id"], "source": plan["source_id"], "to": plan["head"],
               "watermark_moved": moved, **{k: v for k, v in stats.items() if isinstance(v, int)}}
    await rt.events.publish("ingest.run.finished", summary)
    await rt.events.publish("index.completed", summary, lab=True)
    return summary


async def ingest_failed(rt: Runtime, plan: dict, error: str) -> None:
    async with rt.pool.acquire() as conn:
        await conn.execute(
            "UPDATE ledger.run SET status='failed', finished_at=now(), error=$2 WHERE id=$1",
            uuid.UUID(plan["run_id"]), error[:2000])
    await rt.events.publish("ingest.run.failed", {"run_id": plan["run_id"], "source": plan["source_id"],
                                                  "error": error[:500]})
    await rt.events.publish("index.failed", {"source": plan["source_id"], "error": error[:500]}, lab=True)


async def ingest_all(rt: Runtime, source_id: str, force_full: bool = False,
                     force_tombstones: bool = False, site: bool = True) -> dict:
    """The whole pipeline in one process -- what `zara ingest` runs."""
    plan = await ingest_plan(rt, source_id, force_full)
    if plan["noop"]:
        return {"plan": plan}
    try:
        stats = await ingest_index(rt, plan, force_tombstones)
        stats["graph"] = await ingest_graph(rt, source_id)
        if site:
            stats["site"] = await build_site(rt, f"ingest {plan['head'][:10]}")
        await ingest_finalize(rt, plan, stats)
    except Exception as exc:
        await ingest_failed(rt, plan, repr(exc))
        raise
    return {"plan": plan, "stats": stats}


# --- embeddings ------------------------------------------------------------------------

async def ensure_spaces(rt: Runtime) -> dict:
    out = {}
    async with rt.pool.acquire() as conn:
        for space in rt.cfg.spaces:
            out[space.id] = await E.ensure_space(conn, space)
    return out


async def embed_backlog(rt: Runtime, space: str | None = None, limit: int = 100_000) -> dict:
    await ensure_spaces(rt)
    spaces = [space] if space else [s.id for s in rt.cfg.spaces]
    out = {}
    for sid in spaces:
        t0 = time.perf_counter()
        n = await E.embed_backlog(rt.pool, rt.embedder(sid), batch=rt.cfg.space(sid).batch or 64,
                                  limit=limit)
        out[sid] = {"embedded": n, "seconds": round(time.perf_counter() - t0, 1)}
        if n:
            await rt.events.publish("embed.batch.completed", {"space": sid, **out[sid]})
    return out


async def embed_chunk_ids(rt: Runtime, space: str, ids: list[str]) -> dict:
    t0 = time.perf_counter()
    n = await E.embed_ids(rt.pool, rt.embedder(space), [uuid.UUID(i) for i in ids])
    return {"space": space, "embedded": n, "seconds": round(time.perf_counter() - t0, 2)}


async def embed_batches(rt: Runtime, space: str, size: int) -> list[list[str]]:
    async with rt.pool.acquire() as conn:
        todo = await E.backlog(conn, space, 100_000)
    ids = [str(r["id"]) for r in todo]
    return [ids[i:i + size] for i in range(0, len(ids), size)]


# --- the staleness pass -------------------------------------------------------------------

async def staleness_pass(rt: Runtime) -> dict:
    """Recompute every document's state from its freshness source. Daily.

    Transitions are published one per document per change; the day's summary
    goes to the lab's spine as lab.wiki.staleness.reported. Nothing pages --
    doc rot is not a 3am problem.
    """
    transitions = []
    async with rt.pool.acquire() as conn:
        docs = await conn.fetch(
            """SELECT d.id, d.source_id, d.path, d.front_matter, d.doc_state, d.description,
                      s.watermark_sha
               FROM zara.doc d JOIN zara.source s ON s.id=d.source_id WHERE d.deleted_at IS NULL""")
        registry_rows: dict[str, dict[str, str]] = {}
        for src in rt.cfg.sources:
            rows = await conn.fetch(
                """SELECT c.row_key, c.asserted_at FROM zara.chunk c JOIN zara.doc d ON d.id=c.doc_id
                   WHERE d.source_id=$1 AND d.path=$2 AND c.kind='row'""", src.id, src.registry or "")
            registry_rows[src.id] = {r["row_key"]: str(r["asserted_at"]) for r in rows if r["asserted_at"]}
        wanted: dict[str, set[str]] = {}
        for d in docs:
            fr = str((d["front_matter"] or {}).get("freshness") or "")
            if fr.startswith("git:"):
                wanted.setdefault(d["source_id"], set()).update(p.strip() for p in fr[4:].split(","))
        changed_at: dict[str, dict[str, str]] = {}
        for sid, paths in wanted.items():
            git = rt.git(sid)
            head = next((d["watermark_sha"] for d in docs if d["source_id"] == sid), None)
            if head:
                lc = await asyncio.to_thread(git.last_commits, head, sorted(paths))
                changed_at[sid] = {p: v[1] for p, v in lc.items()}
        for d in docs:
            sup = bool(d["description"] and lifecycle.mentions_superseded(d["description"]))
            st = resolve_doc_state(d["front_matter"] or {}, path_changed_at=changed_at.get(d["source_id"], {}),
                                   registry_row_changed_at=registry_rows.get(d["source_id"], {}),
                                   superseded_by_text=sup)
            if st.state != d["doc_state"]:
                transitions.append({"path": d["path"], "from": d["doc_state"], "to": st.state, "why": st.why})
                await conn.execute(
                    """UPDATE zara.doc SET doc_state=$2, state_why=$3, superseded_by=$4, state_at=now()
                       WHERE id=$1""", d["id"], st.state, st.why, st.superseded_by)
            else:
                await conn.execute("UPDATE zara.doc SET state_why=$2 WHERE id=$1 AND state_why IS DISTINCT FROM $2",
                                   d["id"], st.why)
        counts = {r["doc_state"]: r["n"] for r in await conn.fetch(
            "SELECT doc_state, count(*) AS n FROM zara.doc WHERE deleted_at IS NULL GROUP BY 1")}
    for t in transitions:
        await rt.events.publish("doc.state.changed", t)
    await rt.events.publish("staleness.reported", {"counts": counts, "transitions": len(transitions)}, lab=True)
    return {"counts": counts, "transitions": transitions[:50]}


# --- answers ----------------------------------------------------------------------------------

def _source_json(s: A.Source, source_id: str) -> dict:
    return {"n": s.n, "chunk_id": s.chunk_id, "path": s.path, "anchor": s.anchor, "title": s.title,
            "heading": s.heading, "status": s.status, "date": s.date, "tier": s.tier,
            "url": chunk_url(source_id, s.path, s.anchor), "content_sha": s.content_sha, "text": s.text}


async def answer_start(rt: Runtime, engine: SearchEngine, question: str, client: str | None = None) -> dict:
    """Search, pack, write the extractive floor, and record everything -- before any model.

    Returns the row the API hands back at once. Generation, if a chat model is
    bound and anything passed the relevance floor, is the caller's next step.
    """
    t0 = time.perf_counter()
    res = await engine.search(question, k=12)
    hist_ok = res.intent.get("history_shown_inline", False)
    candidates = res.results + (res.history if hist_ok else [])
    profile = rt.cfg.profiles.get("default")
    sources = A.pack_sources(candidates, profile, history_ok=hist_ok)
    extractive = A.extractive(res.card, sources)
    source_id = rt.cfg.sources[0].id if rt.cfg.sources else "source"
    src_json = [_source_json(s, source_id) for s in sources]
    if not sources:
        status = "not-in-sources"
    elif rt.chat is None:
        status = "extractive"
    else:
        status = "pending"
    async with rt.pool.acquire() as conn, conn.transaction():
        qid = await conn.fetchval(
            """INSERT INTO ledger.query_log (query, mode, space, profile, latency_ms, results, client)
               VALUES ($1,'ask',$2,'default',$3,$4,$5) RETURNING id""",
            question, res.space, int((time.perf_counter() - t0) * 1000),
            [{"chunk_id": r.chunk_id, "path": r.path, "anchor": r.anchor, "content_sha": r.content_sha,
              "tier": r.tier, "score": r.score} for r in res.results], client)
        aid = await conn.fetchval(
            """INSERT INTO ledger.answer (query_log_id, query, model, status, extractive, sources, client)
               VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id""",
            qid, question, rt.cfg.chat.model if status == "pending" else None, status, extractive,
            src_json, client)
        await conn.executemany(
            """INSERT INTO ledger.answer_source (answer_id, n, chunk_id, path, anchor, content_sha, quote)
               VALUES ($1,$2,$3::uuid,$4,$5,$6,$7)""",
            [(aid, s.n, s.chunk_id, s.path, s.anchor, s.content_sha, s.text) for s in sources])
    await rt.events.publish("answer.requested", {"answer_id": aid, "status": status, "sources": len(sources),
                                                 "query": question[:300]})
    card = None
    if res.card is not None:
        from dataclasses import asdict
        card = asdict(res.card)
    return {"answer_id": aid, "query_log_id": qid, "status": status, "extractive": extractive,
            "sources": [{k: v for k, v in s.items() if k != "text"} for s in src_json], "card": card,
            "search_ms": res.timings_ms.get("total")}


async def generate(rt: Runtime, answer_id: int, put_snapshot=None, idf: dict | None = None) -> dict:
    """Run the chat model over an answer's sources, streaming cumulative snapshots.

    Cumulative ({seq, text-so-far}) and throttled to ~4 per second: a late
    subscriber or a dropped message loses nothing, and the shared broker sees a
    handful of writes rather than one per token. The validated answer is the
    record; the stream is only the view.
    """
    chat = rt.chat
    async with rt.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM ledger.answer WHERE id=$1", answer_id)
    if row is None:
        raise KeyError(f"no answer {answer_id}")
    if chat is None or row["status"] not in ("pending", "streaming"):
        return {"answer_id": answer_id, "status": row["status"], "skipped": True}
    sources = [A.Source(n=s["n"], chunk_id=s["chunk_id"], path=s["path"], anchor=s["anchor"],
                        title=s["title"], heading=s["heading"], status=s["status"], date=s["date"],
                        text=s["text"], content_sha=s["content_sha"], tier=s["tier"])
               for s in row["sources"]]
    msgs, template = A.messages(row["query"], sources)
    async with rt.pool.acquire() as conn:
        await conn.execute("UPDATE ledger.answer SET status='streaming', template_sha=$2 WHERE id=$1",
                           answer_id, template)
    t0 = time.perf_counter()
    text, seq, ttft, last_push = "", 0, None, 0.0
    try:
        async for piece in chat.stream(msgs, template):
            if ttft is None:
                ttft = int((time.perf_counter() - t0) * 1000)
            text += piece
            now = time.perf_counter()
            if put_snapshot and now - last_push >= 0.25:
                seq += 1
                await put_snapshot(json.dumps({"seq": seq, "text": text}))
                last_push = now
    except Exception as exc:  # noqa: BLE001
        async with rt.pool.acquire() as conn:
            await conn.execute(
                """UPDATE ledger.answer SET status='failed', text=$2, finished_at=now(),
                     latency_ms=$3 WHERE id=$1""",
                answer_id, (text + f"\n\n[generation failed: {exc!r}]")[:8000],
                int((time.perf_counter() - t0) * 1000))
        await rt.events.publish("answer.failed", {"answer_id": answer_id, "error": repr(exc)[:300]})
        raise
    if put_snapshot:
        await put_snapshot(json.dumps({"seq": seq + 1, "text": text, "done": True}))
    v = A.validate(text, sources, idf)
    async with rt.pool.acquire() as conn:
        await conn.execute(
            """UPDATE ledger.answer SET status=$2, text=$3, support_ratio=$4, unsupported=$5,
                 latency_ms=$6, ttft_ms=$7, finished_at=now() WHERE id=$1""",
            answer_id, v.status, text, v.support_ratio, v.unsupported,
            int((time.perf_counter() - t0) * 1000), ttft)
    await rt.events.publish("answer.generated", {"answer_id": answer_id, "status": v.status,
                                                 "support_ratio": v.support_ratio, "model": rt.cfg.chat.model,
                                                 "template": template, "ttft_ms": ttft,
                                                 "unsupported": len(v.unsupported)})
    return {"answer_id": answer_id, "status": v.status, "support_ratio": v.support_ratio}


async def idf_for(rt: Runtime, words: set[str]) -> dict[str, float]:
    """IDF weights for the validator, from the same statistics BM25 uses."""
    if not words:
        return {}
    import math
    async with rt.pool.acquire() as conn:
        n = await conn.fetchval("SELECT value FROM zara.corpus_stat WHERE key='n_chunks'") or 1
        rows = await conn.fetch("SELECT lexeme, df FROM zara.lexeme_df WHERE lexeme = ANY($1::text[])",
                                list(words))
    return {r["lexeme"]: math.log(1 + (n - r["df"] + 0.5) / (r["df"] + 0.5)) for r in rows}
