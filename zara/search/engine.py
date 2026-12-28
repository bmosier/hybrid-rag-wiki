"""The search orchestrator. Pure retrieval: no logging, no HTTP, no Hatchet."""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, dataclass, field

import asyncpg

from zara.config import Config, Profile
from zara.llm.providers import Embedder, ModelUnavailable, Reranker
from zara.search import fuse as F
from zara.search import retrieve as R
from zara.search.query import AliasIndex, Query, analyze
from zara.site.paths import atlas_url, chunk_url


@dataclass
class Result:
    chunk_id: str
    path: str
    title: str
    heading: str
    anchor: str
    kind: str
    section: str | None
    row_key: str | None
    url: str
    snippet: str
    content: str
    context: str
    tier: str
    subject_state: str
    doc_state: str
    state_why: str | None
    asserted_at: str | None
    meta: bool
    content_sha: str
    tokens: int
    passes_floor: bool
    score: float
    why: dict


@dataclass
class Card:
    kind: str
    key: str
    name: str
    state: str | None
    url: str
    members: list[dict] = field(default_factory=list)
    facts: dict = field(default_factory=dict)


@dataclass
class SearchResponse:
    query: str
    space: str | None
    profile: str
    results: list[Result]
    history: list[Result]
    card: Card | None
    literals: list[dict]
    links: list[dict]
    intent: dict
    timings_ms: dict
    degraded: list[str]

    def as_dict(self) -> dict:
        return asdict(self)


_HYDRATE = """
SELECT c.id, c.kind, c.anchor, c.heading, c.section, c.row_key, c.content, c.context,
       c.subject_state AS chunk_state, c.asserted_at, c.tokens, c.content_sha,
       d.path, d.title, d.subject_state AS doc_subject_state, d.doc_state, d.state_why,
       d.meta, d.source_id,
       coalesce((SELECT array_agg(m.entity_id) FROM zara.mention m WHERE m.chunk_id = c.id),
                '{}'::bigint[]) AS entities
FROM zara.chunk c JOIN zara.doc d ON d.id = c.doc_id
WHERE c.id = ANY($1::uuid[]) AND d.deleted_at IS NULL
"""


class SearchEngine:
    def __init__(self, cfg: Config, pool: asyncpg.Pool, embedders: dict[str, Embedder],
                 reranker: Reranker | None = None) -> None:
        self.cfg, self.pool, self.embedders, self.reranker = cfg, pool, embedders, reranker
        self.aliases: AliasIndex | None = None
        self._aliases_at = 0.0

    async def refresh(self, max_age_s: float = 60.0) -> None:
        """Reload the alias index when it is older than ``max_age_s``.

        Cheap (a few hundred rows) and the simplest correct cache: an ingest
        changes aliases at most every few minutes.
        """
        if self.aliases is not None and time.monotonic() - self._aliases_at < max_age_s:
            return
        async with self.pool.acquire() as conn:
            self.aliases = await AliasIndex.load(conn)
        self._aliases_at = time.monotonic()

    async def active_space(self) -> str | None:
        async with self.pool.acquire() as conn:
            return await conn.fetchval("SELECT key FROM ledger.embed_space WHERE state='active'")

    async def search(self, text: str, *, k: int = 10, profile: str = "default",
                     space: str | None = None, include_superseded: bool = False,
                     history: bool | None = None, use_rerank: bool = True,
                     retrievers: set[str] | None = None) -> SearchResponse:
        t0 = time.perf_counter()
        timings: dict[str, int] = {}
        degraded: list[str] = []
        prof: Profile = self.cfg.profiles.get(profile) or Profile()
        await self.refresh()
        q: Query = analyze(text[: self.cfg.max_query_chars], self.aliases)
        timings["analyze"] = _ms(t0)
        space = space or await self.active_space()
        want = retrievers or {"lexical", "literal", "dense", "entities"}

        async def run(name: str, coro_fn):
            t = time.perf_counter()
            try:
                async with self.pool.acquire() as conn:
                    out = await coro_fn(conn)
            except ModelUnavailable as exc:
                degraded.append(f"{name}: {exc}"[:200])
                out = []
            timings[name] = _ms(t)
            return name, out

        tasks = []
        if "lexical" in want:
            tasks.append(run("lexical", lambda c: R.lexical(c, q.text, prof.n_lexical)))
        if "literal" in want and q.literals:
            tasks.append(run("literal", lambda c: R.literal(c, q.literals, prof.n_literal)))
        if "entities" in want and q.links:
            eids = sorted({l.entity_id for l in q.links})
            tasks.append(run("entities", lambda c: R.entities(c, eids, prof.n_entities)))
        if "dense" in want and space and space in self.embedders:
            emb = self.embedders[space]

            async def run_dense():
                t = time.perf_counter()
                try:
                    vec = await emb.embed_query(q.text)
                    async with self.pool.acquire() as conn:
                        out = await R.dense(conn, space, vec, prof.n_dense)
                except ModelUnavailable as exc:
                    degraded.append(f"dense: {exc}"[:200])
                    out = []
                timings["dense"] = _ms(t)
                return "dense", out

            tasks.append(run_dense())
        elif "dense" in want:
            degraded.append("dense: no embedding space available")
        lists = dict(await asyncio.gather(*tasks))

        cands = F.collect(lists)
        if cands:
            async with self.pool.acquire() as conn:
                rows = await conn.fetch(_HYDRATE, list(cands.keys()))
            info = {r["id"]: dict(r) for r in rows}
            cands = {cid: c for cid, c in cands.items() if cid in info}
            for cid, c in cands.items():
                c.info = info[cid]

        newer: dict[int, str] = {}
        for c in cands.values():
            if c.info.get("kind") in ("note", "row") and c.info.get("asserted_at"):
                for eid in c.info.get("entities") or []:
                    d = str(c.info["asserted_at"])
                    if d > newer.get(eid, ""):
                        newer[eid] = d
        F.offsets(cands, newer)

        weights = {"lexical": prof.lexical, "dense": prof.dense,
                   "literal": prof.literal if q.typed_literals else prof.literal * 0.5,
                   "entities": prof.entities}
        ranked = F.fuse(cands, weights, prof.k)

        history_ok = bool(history) if history is not None else (
            q.history or any(l.state in ("retired", "never-built", "resolved") for l in q.links))
        F.assign_tiers(ranked, history_ok=history_ok, include_superseded=include_superseded)
        top_lex = max((c.scores.get("lexical", 0.0) for c in ranked), default=0.0)
        for c in ranked:
            c.passes_floor = F.floor(c, prof, top_lex)

        main = [c for c in ranked if c.tier == "main"]
        hist = [c for c in ranked if c.tier == "history"]
        main = F.diversify(main, prof.per_doc_cap)

        if use_rerank and self.reranker is not None and main:
            t = time.perf_counter()
            head = main[: prof.rerank_top]
            try:
                scores = await self.reranker.rerank(q.text, [f"{c.info['context']}\n{c.info['content']}"
                                                             for c in head])
                main = F.apply_rerank(head, scores, prof.k) + main[prof.rerank_top:]
            except ModelUnavailable as exc:
                degraded.append(f"rerank: {exc}"[:200])
            timings["rerank"] = _ms(t)

        results = [self._result(c, q) for c in main[:k]]
        history_results = [self._result(c, q) for c in hist[: max(3, k // 3)]]
        if results or history_results:
            await self._snippets(results + history_results, q.text)
        card = await self._card(q)
        timings["total"] = _ms(t0)
        return SearchResponse(
            query=q.text, space=space, profile=profile, results=results, history=history_results,
            card=card, literals=[{"kind": l.kind, "norm": l.norm} for l in q.literals],
            links=[{"kind": l.kind, "key": l.key, "name": l.name, "state": l.state, "alias": l.alias}
                   for l in q.links],
            intent={"history": q.history, "lookup": q.lookup, "history_shown_inline": history_ok},
            timings_ms=timings, degraded=degraded)

    def _result(self, c: F.Candidate, q: Query) -> Result:
        i = c.info
        subj = i.get("chunk_state") or i.get("doc_subject_state") or "live"
        why = {name: {"rank": c.ranks[name], "score": round(c.scores[name], 4), **c.details.get(name, {})}
               for name in c.ranks}
        why["delta"] = c.delta
        return Result(
            chunk_id=str(c.chunk_id), path=i["path"], title=i["title"], heading=i["heading"],
            anchor=i["anchor"], kind=i["kind"], section=i["section"], row_key=i["row_key"],
            url=chunk_url(i["source_id"], i["path"], i["anchor"]), snippet="",
            content=i["content"], context=i["context"], tier=c.tier, subject_state=subj,
            doc_state=i["doc_state"], state_why=i["state_why"],
            asserted_at=str(i["asserted_at"]) if i.get("asserted_at") else None,
            meta=bool(i["meta"]), content_sha=i["content_sha"], tokens=i["tokens"],
            passes_floor=c.passes_floor, score=round(c.fused, 6), why=why)

    async def _snippets(self, results: list[Result], text: str) -> None:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT id, ts_headline('english', content,
                            replace(plainto_tsquery('english', $2)::text, ' & ', ' | ')::tsquery,
                            'MaxWords=38, MinWords=14, ShortWord=2, MaxFragments=2,
                             FragmentDelimiter=" … ", StartSel=«, StopSel=»') AS h
                   FROM zara.chunk WHERE id = ANY($1::uuid[])""",
                [r.chunk_id for r in results], text)
        heads = {str(r["id"]): r["h"] for r in rows}
        for r in results:
            r.snippet = heads.get(r.chunk_id) or r.content[:280]

    async def _card(self, q: Query) -> Card | None:
        """The entity the question is about, pinned above the results."""
        if not q.links:
            return None
        # A link that belongs to a service wins, and among those a guest or a
        # route over a database or a config row: "postgres" is a route label
        # and also the name of the default database, and the question means
        # the service.
        rank = {"service": 0, "guest": 1, "route": 2}
        with_service = sorted((l for l in q.links if l.service_id or l.kind == "service"),
                              key=lambda l: rank.get(l.kind, 9))
        link = with_service[0] if with_service else q.links[0]
        if link.kind == "service":
            link.service_id = link.entity_id
        async with self.pool.acquire() as conn:
            if link.service_id:
                svc = await conn.fetchrow("SELECT * FROM zara.entity WHERE id=$1", link.service_id)
                members = await conn.fetch(
                    """SELECT kind, key, name, state, attrs FROM zara.entity
                       WHERE service_id=$1 ORDER BY kind, key""", link.service_id)
                return Card(kind="service", key=svc["key"], name=svc["name"], state=svc["state"],
                            url=atlas_url("guest", svc["key"]),
                            members=[{"kind": m["kind"], "key": m["key"], "name": m["name"],
                                      "state": m["state"], "url": atlas_url(m["kind"], m["key"]),
                                      "facts": _facts(m["kind"], m["attrs"])} for m in members],
                            facts=_facts("guest", svc["attrs"]))
            e = await conn.fetchrow("SELECT * FROM zara.entity WHERE id=$1", link.entity_id)
            if e is None:
                return None
            return Card(kind=e["kind"], key=e["key"], name=e["name"], state=e["state"],
                        url=atlas_url(e["kind"], e["key"]), facts=_facts(e["kind"], e["attrs"]))


_FACT_KEYS = {
    "guest": ["addr", "ports", "res", "state"],
    "route": ["backend"],
    "database": ["owner", "consumer"],
    "mount": ["device", "size"],
    "config": ["host", "path"],
}


def _facts(kind: str, attrs: dict | None) -> dict:
    attrs = attrs or {}
    keys = _FACT_KEYS.get(kind, [])
    return {k: attrs[k] for k in keys if attrs.get(k) and attrs[k] != "-"}


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)
