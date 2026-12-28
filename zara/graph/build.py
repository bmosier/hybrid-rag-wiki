"""Rebuild the graph from what the index holds. One transaction, stable ids.

Entities are upserted on (kind, key) so their ids -- and every Atlas URL --
survive a rebuild; mentions and edges are derived wholesale. The whole thing
reads only the `zara` schema, so it runs without the source mirror and
without a model, in a couple of seconds for this corpus.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from itertools import combinations

import asyncpg
import networkx as nx

from zara import literals
from zara.corpus.markdown import resolve_link
from zara.graph.extract import (EntitySpec, Gazetteer, registry_entities, subject_family,
                                SECTION_KIND)

_MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
TYPED_EXPANSION = {"routes.backend", "postgres.consumer", "paths.host", "devtools.where",
                   "guests.doc", "member_of", "links_to"}
CO_MIN_SUPPORT = 3
CO_MIN_NPMI = 0.3
CO_MAX_PER_NODE = 10
CO_MAX_ENTITIES_PER_CHUNK = 8


def pagerank(g: "nx.DiGraph", alpha: float = 0.85, iters: int = 100, tol: float = 1e-8) -> dict:
    """Weighted PageRank by power iteration in numpy.

    networkx 3 delegates pagerank to scipy, a 40 MB dependency for one call
    on a graph of a few thousand nodes.
    """
    import numpy as np
    nodes = list(g.nodes())
    idx = {n: i for i, n in enumerate(nodes)}
    n = len(nodes)
    out_w = np.zeros(n)
    src, dst, w = [], [], []
    for a, b, d in g.edges(data=True):
        src.append(idx[a]); dst.append(idx[b]); w.append(d.get("weight", 1.0))
    src_a, dst_a, w_a = np.array(src, dtype=int), np.array(dst, dtype=int), np.array(w, dtype=float)
    np.add.at(out_w, src_a, w_a)
    rank = np.full(n, 1.0 / n)
    dangling = out_w == 0
    for _ in range(iters):
        contrib = np.zeros(n)
        np.add.at(contrib, dst_a, rank[src_a] * w_a / out_w[src_a])
        new = (1 - alpha) / n + alpha * (contrib + rank[dangling].sum() / n)
        if np.abs(new - rank).sum() < tol:
            rank = new
            break
        rank = new
    return {nodes[i]: float(rank[i]) for i in range(n)}


class _Sec:
    """Registry rows rebuilt from row chunks -- the graph never re-reads git."""

    def __init__(self, title: str) -> None:
        self.title, self.kind, self.rows, self.header = title, "tsv-table", [], []


class _Row:
    def __init__(self, section: str, key: str, fields: dict) -> None:
        self.section, self.key, self.fields = section, key, fields


async def rebuild(pool: asyncpg.Pool, source_id: str, registry_path: str | None) -> dict:
    async with pool.acquire() as conn:
        async with conn.transaction():
            stats = await _rebuild(conn, source_id, registry_path)
        await conn.execute("ANALYZE zara.mention")
        await conn.execute("ANALYZE zara.edge")
    return stats


async def _rebuild(conn: asyncpg.Connection, source_id: str, registry_path: str | None) -> dict:
    docs = await conn.fetch(
        """SELECT id, path, title, subject_state FROM zara.doc
           WHERE source_id=$1 AND deleted_at IS NULL""", source_id)
    doc_by_path = {d["path"]: d for d in docs}
    reg_doc = doc_by_path.get(registry_path or "")

    # --- registry entities ----------------------------------------------------
    specs: list[EntitySpec] = []
    row_chunk: dict[tuple[str, str], str] = {}
    if reg_doc is not None:
        rows = await conn.fetch(
            """SELECT id, section, row_key, fields FROM zara.chunk
               WHERE doc_id=$1 AND kind='row' ORDER BY ordinal""", reg_doc["id"])
        sections: dict[str, _Sec] = {}
        for r in rows:
            sec = sections.setdefault(r["section"], _Sec(r["section"]))
            fields = r["fields"] or {}
            if not sec.header:
                sec.header = list(fields.keys())
            sec.rows.append(_Row(r["section"], r["row_key"], fields))
            row_chunk.setdefault((r["section"], r["row_key"]), str(r["id"]))
        specs = registry_entities(list(sections.values()))

    seen: set[int] = set()
    ids: dict[tuple[str, str], int] = {}

    async def upsert(kind: str, key: str, name: str, state=None, attrs=None, doc_id=None,
                     chunk_id=None) -> int:
        eid = await conn.fetchval(
            """INSERT INTO zara.entity (kind, key, name, state, attrs, doc_id, chunk_id)
               VALUES ($1,$2,$3,$4,$5,$6,$7)
               ON CONFLICT (kind, key) DO UPDATE SET name=EXCLUDED.name, state=EXCLUDED.state,
                 attrs=EXCLUDED.attrs, doc_id=EXCLUDED.doc_id, chunk_id=EXCLUDED.chunk_id,
                 service_id=NULL
               RETURNING id""",
            kind, key, name, state, attrs or {}, doc_id, chunk_id)
        seen.add(eid)
        ids[(kind, key)] = eid
        return eid

    aliases: dict[tuple[str, int], bool] = {}
    for s in specs:
        cid = row_chunk.get(s.chunk_row_key) if s.chunk_row_key else None
        eid = await upsert(s.kind, s.key, s.name, s.state, s.attrs,
                           reg_doc["id"] if reg_doc else None, cid)
        for a, strict in s.aliases.items():
            aliases[(a, eid)] = aliases.get((a, eid), True) and strict

    # Every document is a node too: links between docs are edges, and a
    # registry row's `doc` column points at one.
    for d in docs:
        await upsert("doc", d["path"], d["title"], d["subject_state"], {}, d["id"], None)

    # --- address book: which entity an IP or guest id means --------------------
    by_ip: dict[str, int] = {}
    by_guest: dict[str, int] = {}
    for s in specs:
        if s.kind == "guest":
            by_guest[s.key] = ids[(s.kind, s.key)]
            for ip in re.findall(r"\d+\.\d+\.\d+\.\d+", s.attrs.get("addr", "")):
                by_ip.setdefault(ip, ids[(s.kind, s.key)])
        elif s.kind == "reserved":
            by_ip.setdefault(s.key, ids[(s.kind, s.key)])
    by_route = {s.key.lower(): ids[(s.kind, s.key)] for s in specs if s.kind == "route"}

    def resolve(kind: str, norm: str) -> int | None:
        if kind == "guest":
            return by_guest.get(norm.split(":", 1)[1])
        if kind == "ip":
            return by_ip.get(re.split(r"[/:]", norm)[0])
        if kind == "host":
            return by_route.get(norm)
        if kind == "repo_path":
            e = ids.get(("doc", norm))
            return e
        return None

    # --- typed edges from registry cells -----------------------------------------
    edges: dict[tuple[int, int, str], dict] = {}

    def edge(src: int, dst: int, rel: str, weight: float = 1.0, evidence=None, extractor="registry"):
        if src == dst:
            return
        k = (src, dst, rel)
        if k not in edges:
            edges[k] = {"weight": weight, "evidence": evidence or {}, "extractor": extractor}

    section_of_kind = {v: k for k, v in SECTION_KIND.items()}
    for s in specs:
        src = ids[(s.kind, s.key)]
        section = section_of_kind.get(s.kind, s.kind)
        for col, lkind, norm in s.refs:
            dst = resolve(lkind, norm)
            if dst is not None:
                edge(src, dst, f"{section}.{col}", evidence={"row": s.key, "value": norm})

    # --- services: the card that answers "tell me about X" ------------------------
    member_of: dict[int, int] = {}
    for s in specs:
        if s.kind != "guest":
            continue
        gid = ids[(s.kind, s.key)]
        svc = await upsert("service", s.key, s.name, s.state,
                           {"guest": s.key, "addr": s.attrs.get("addr")}, None, None)
        member_of[gid] = svc
    for (src, dst, rel), meta in list(edges.items()):
        if rel in ("routes.backend", "postgres.consumer") and dst in member_of:
            member_of.setdefault(src, member_of[dst])
    for member, svc in member_of.items():
        edge(member, svc, "member_of")
        await conn.execute("UPDATE zara.entity SET service_id=$2 WHERE id=$1", member, svc)

    # --- mentions -------------------------------------------------------------------
    chunks = await conn.fetch(
        """SELECT c.id, c.kind, c.doc_id, c.content, c.heading, d.path
           FROM zara.chunk c JOIN zara.doc d ON d.id=c.doc_id
           WHERE d.source_id=$1 AND d.deleted_at IS NULL""", source_id)
    lits = defaultdict(list)
    for r in await conn.fetch(
            """SELECT l.chunk_id, l.kind, l.norm FROM zara.chunk_literal l
               JOIN zara.chunk c ON c.id=l.chunk_id JOIN zara.doc d ON d.id=c.doc_id
               WHERE d.source_id=$1 AND d.deleted_at IS NULL""", source_id):
        lits[r["chunk_id"]].append((r["kind"], r["norm"]))

    # Entities prose adds that the registry does not enumerate.
    derived_names = {"fn": "fn", "unit": "unit", "issue": "issue", "subject": "subject", "const": "const"}
    for chunk_lits in lits.values():
        for kind, norm in chunk_lits:
            if kind in derived_names:
                key = subject_family(norm) if kind == "subject" else norm
                if (kind, key) not in ids and key:
                    await upsert(kind, key, key)
                    aliases[(key.lower(), ids[(kind, key)])] = kind == "const"

    loose: dict[str, list[int]] = defaultdict(list)
    strict: dict[str, list[int]] = defaultdict(list)
    for (a, eid), is_strict in aliases.items():
        (strict if is_strict else loose)[a].append(eid)
    gaz = Gazetteer(dict(loose), dict(strict)).compile()

    mentions: dict[tuple[str, int], tuple[int, str]] = {}
    chunk_entities: dict[str, set[int]] = defaultdict(set)
    for c in chunks:
        cid = c["id"]
        found: Counter[int] = Counter()
        how: dict[int, str] = {}
        for kind, norm in lits.get(cid, []):
            key = subject_family(norm) if kind == "subject" else norm
            eid = resolve(kind, norm) if kind in ("guest", "ip", "host", "repo_path") else ids.get((kind, key))
            if eid is not None:
                found[eid] += 1
                how.setdefault(eid, f"literal:{kind}")
        for eid, n in gaz.find(c["content"]).items():
            found[eid] += n
            how.setdefault(eid, "alias")
        # A markdown link to another document is a mention of it.
        for href in _MD_LINK.findall(c["content"]):
            target, _ = resolve_link(c["path"], href)
            if target and ("doc", target) in ids:
                eid = ids[("doc", target)]
                found[eid] += 1
                how.setdefault(eid, "link")
                edge(ids[("doc", c["path"])], eid, "links_to", extractor="markdown")
        for eid, n in found.items():
            mentions[(str(cid), eid)] = (n, how[eid])
            chunk_entities[str(cid)].add(eid)

    # Defining rows mention their own entity, always.
    for s in specs:
        cid = row_chunk.get(s.chunk_row_key) if s.chunk_row_key else None
        if cid:
            eid = ids[(s.kind, s.key)]
            prev = mentions.get((cid, eid), (0, "defines"))
            mentions[(cid, eid)] = (prev[0] + 1, "defines")
            chunk_entities[cid].add(eid)

    # --- co-mention, pruned hard (ADR 0001) ---------------------------------------------
    kinds_by_chunk = {str(c["id"]): c["kind"] for c in chunks}
    eligible = [ents for cid, ents in chunk_entities.items()
                if kinds_by_chunk.get(cid) in ("prose", "row") and 2 <= len(ents) <= CO_MAX_ENTITIES_PER_CHUNK]
    n_chunks = max(1, len(eligible))
    single: Counter[int] = Counter()
    pair: Counter[tuple[int, int]] = Counter()
    for ents in eligible:
        single.update(ents)
        pair.update(combinations(sorted(ents), 2))
    co: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for (a, b), n_ab in pair.items():
        if n_ab < CO_MIN_SUPPORT:
            continue
        p_ab = n_ab / n_chunks
        pmi = math.log(p_ab / ((single[a] / n_chunks) * (single[b] / n_chunks)))
        npmi = pmi / -math.log(p_ab) if p_ab < 1 else 1.0
        if npmi >= CO_MIN_NPMI:
            co[a].append((npmi, b))
            co[b].append((npmi, a))
    for a, lst in co.items():
        for npmi, b in sorted(lst, reverse=True)[:CO_MAX_PER_NODE]:
            s_, d_ = sorted((a, b))
            edge(s_, d_, "co_mentioned", weight=round(npmi, 3),
                 evidence={"support": pair[(s_, d_)]}, extractor="npmi")

    # --- write ------------------------------------------------------------------------
    await conn.execute(
        "DELETE FROM zara.entity WHERE NOT (id = ANY($1::bigint[]))", list(seen))
    await conn.execute("DELETE FROM zara.entity_alias")
    await conn.executemany(
        "INSERT INTO zara.entity_alias (alias, entity_id, strict) VALUES ($1,$2,$3)",
        [(a, eid, s) for (a, eid), s in aliases.items()])
    await conn.execute(
        """DELETE FROM zara.mention WHERE chunk_id IN (
             SELECT c.id FROM zara.chunk c JOIN zara.doc d ON d.id=c.doc_id WHERE d.source_id=$1)""",
        source_id)
    await conn.executemany(
        "INSERT INTO zara.mention (chunk_id, entity_id, count, extractor) VALUES ($1::uuid,$2,$3,$4)",
        [(cid, eid, n, how) for (cid, eid), (n, how) in mentions.items()])
    await conn.execute("DELETE FROM zara.edge")
    await conn.executemany(
        """INSERT INTO zara.edge (src, dst, rel, weight, evidence, extractor)
           VALUES ($1,$2,$3,$4,$5,$6)""",
        [(s_, d_, rel, m["weight"], m["evidence"], m["extractor"]) for (s_, d_, rel), m in edges.items()])

    # --- analysis: PageRank for crawl order and layout, mention counts ----------------
    await conn.execute(
        """UPDATE zara.entity e SET mention_docs = coalesce(sub.n, 0) FROM (
             SELECT e2.id, count(DISTINCT c.doc_id) AS n FROM zara.entity e2
             LEFT JOIN zara.mention m ON m.entity_id = e2.id
             LEFT JOIN zara.chunk c ON c.id = m.chunk_id GROUP BY e2.id) sub
           WHERE e.id = sub.id""")
    g = nx.DiGraph()
    for (s_, d_, rel), m in edges.items():
        w = 0.3 if rel == "co_mentioned" else 1.0
        g.add_edge(s_, d_, weight=w)
        if rel != "links_to":
            g.add_edge(d_, s_, weight=w)
    doc_of_chunk = {str(c["id"]): c["doc_id"] for c in chunks}
    doc_entity = {d["id"]: ids[("doc", d["path"])] for d in docs}
    agg: Counter[tuple[int, int]] = Counter()
    for (cid, eid), (n, _) in mentions.items():
        de = doc_entity.get(doc_of_chunk.get(cid))
        if de is not None and de != eid:
            agg[(de, eid)] += n
    for (de, eid), n in agg.items():
        g.add_edge(de, eid, weight=math.log1p(n))
        g.add_edge(eid, de, weight=0.5 * math.log1p(n))
    pr = pagerank(g) if g.number_of_nodes() else {}
    await conn.executemany("UPDATE zara.entity SET pagerank=$2 WHERE id=$1",
                           [(eid, float(v)) for eid, v in pr.items()])

    return {"entities": len(seen), "aliases": len(aliases), "mentions": len(mentions),
            "edges": len(edges), "services": sum(1 for s in specs if s.kind == "guest")}
