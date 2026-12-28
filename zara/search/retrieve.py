"""The four first-stage retrievers. Each returns [(chunk_id, score, detail)], best first."""

from __future__ import annotations

import re

import asyncpg

from zara.literals import Literal

# BM25 over the stored tsvector. IDF from zara.lexeme_df (refreshed from
# ts_stat after every ingest), k1 = 1.2, b = 0.75 for prose and 0.3 for
# registry rows (short, uniform records barely need length normalisation),
# and a heading term counts twice: tf adds the number of weight-A positions.
# The OR-of-lexemes query is built by Postgres itself from plainto_tsquery,
# so there is no re-stemming and no tsquery syntax to escape.
_BM25 = """
WITH q AS (
  SELECT replace(plainto_tsquery('english', $1)::text, ' & ', ' | ')::tsquery AS tq,
         ARRAY(SELECT DISTINCT lexeme FROM unnest(to_tsvector('english', $1))) AS lex
), stats AS (
  SELECT coalesce(max(value) FILTER (WHERE key = 'n_chunks'), 1)     AS n,
         coalesce(max(value) FILTER (WHERE key = 'avg_len_row'), 1)  AS avg_row,
         coalesce(max(value) FILTER (WHERE key = 'avg_len_text'), 1) AS avg_text
  FROM zara.corpus_stat
), cand AS (
  SELECT c.id, c.kind, greatest(c.lex_len, 1) AS len, c.tsv
  FROM zara.chunk c, q
  WHERE q.tq <> ''::tsquery AND c.tsv @@ q.tq
), tf AS (
  SELECT cand.id, cand.kind, cand.len, u.lexeme,
         coalesce(array_length(u.positions, 1), 1)
           + coalesce(array_length(array_positions(u.weights, 'A'), 1), 0) AS tf
  FROM cand, q, LATERAL unnest(cand.tsv) u
  WHERE u.lexeme = ANY (q.lex)
)
SELECT tf.id,
       sum( ln(1 + (s.n - coalesce(df.df, 0) + 0.5) / (coalesce(df.df, 0) + 0.5))
            * tf.tf * 2.2
            / (tf.tf + 1.2 * (1 - b.b + b.b * tf.len / b.avg)) ) AS score,
       array_agg(tf.lexeme ORDER BY tf.lexeme) AS matched
FROM tf
CROSS JOIN stats s
CROSS JOIN LATERAL (SELECT CASE WHEN tf.kind = 'row' THEN 0.3 ELSE 0.75 END AS b,
                           CASE WHEN tf.kind = 'row' THEN s.avg_row ELSE s.avg_text END AS avg) b
LEFT JOIN zara.lexeme_df df ON df.lexeme = tf.lexeme
GROUP BY tf.id
ORDER BY score DESC
LIMIT $2
"""


async def lexical(conn: asyncpg.Connection, text: str, limit: int = 50) -> list[tuple]:
    rows = await conn.fetch(_BM25, text, limit)
    return [(r["id"], float(r["score"]), {"matched": list(r["matched"])}) for r in rows]


# Weights by literal kind: an address or a guest id is a near-certain match;
# a backticked code span is a hint.
_KIND_WEIGHT = {"ip": 3.0, "host": 3.0, "guest": 3.0, "const": 2.5, "subject": 2.0, "fn": 2.5,
                "unit": 2.0, "issue": 2.5, "path": 2.0, "repo_path": 2.0, "version": 1.5, "code": 1.0}


def _like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def literal(conn: asyncpg.Connection, lits: list[Literal], limit: int = 20) -> list[tuple]:
    """Typed literals matched by EQUALITY against chunk_literal (prefix for paths).

    Equality, not substring: 192.0.2.1 is a substring of every .1xx guest.
    A literal that was never seen at ingest falls back to a trigram-backed
    substring match re-checked with a boundary regex -- case-sensitive for
    ALL-CAPS tokens, because the english config stems NATS to "nat".
    """
    if not lits:
        return []
    exact = [l.norm for l in lits if l.kind not in ("path", "repo_path")]
    prefix = [_like_escape(l.norm) + "%" for l in lits if l.kind in ("path", "repo_path")]
    weights = {l.norm: _KIND_WEIGHT.get(l.kind, 1.0) for l in lits}
    rows = await conn.fetch(
        """SELECT chunk_id, array_agg(DISTINCT norm) AS matched
           FROM zara.chunk_literal
           WHERE norm = ANY($1::text[]) OR norm LIKE ANY($2::text[])
           GROUP BY chunk_id""", exact, prefix)
    scored: dict = {}
    seen_norms: set[str] = set()
    for r in rows:
        matched = list(r["matched"])
        s = 0.0
        for m in matched:
            w = weights.get(m)
            if w is None:   # a prefix match on a path
                w = next((weights[l.norm] for l in lits if m.startswith(l.norm)), 1.0)
                seen_norms.update(l.norm for l in lits if m.startswith(l.norm))
            else:
                seen_norms.add(m)
            s += w
        scored[r["chunk_id"]] = (s, {"matched": matched})

    for l in lits:
        if l.norm in seen_norms or l.kind in ("code",) or len(l.norm) < 3:
            continue
        caps = l.norm.isupper()
        pattern = (r"\m" if l.norm[0].isalnum() else "") + re.escape(l.norm) + (
            r"\M" if l.norm[-1].isalnum() else "")
        op = "~" if caps else "~*"
        fb = await conn.fetch(
            f"""SELECT id FROM zara.chunk
                WHERE content ILIKE '%' || $1 || '%' AND content {op} $2 LIMIT $3""",
            _like_escape(l.norm), pattern, limit)
        for r in fb:
            s, d = scored.get(r["id"], (0.0, {"matched": []}))
            d["matched"] = sorted(set(d["matched"]) | {l.norm})
            scored[r["id"]] = (s + 0.8 * weights.get(l.norm, 1.0), d)
    ranked = sorted(scored.items(), key=lambda kv: kv[1][0], reverse=True)[:limit]
    return [(cid, s, d) for cid, (s, d) in ranked]


async def dense(conn: asyncpg.Connection, space: str, vector, limit: int = 50) -> list[tuple]:
    """Exact cosine scan of one space. Milliseconds at this size; 100 % recall (ADR 0001)."""
    rows = await conn.fetch(
        """SELECT chunk_id, 1 - (embedding <=> $2::vector) AS sim
           FROM zara.chunk_embedding WHERE space = $1
           ORDER BY embedding <=> $2::vector LIMIT $3""", space, vector, limit)
    return [(r["chunk_id"], float(r["sim"]), {"sim": round(float(r["sim"]), 4)}) for r in rows]


async def entities(conn: asyncpg.Connection, entity_ids: list[int], limit: int = 20) -> list[tuple]:
    """Chunks about the linked entities: their defining rows first, then mentions,
    then one hop along TYPED edges at half weight. Never along co-mention edges,
    which are statistics, not facts (ADR 0001)."""
    if not entity_ids:
        return []
    rows = await conn.fetch(
        """WITH linked AS (
             SELECT unnest($1::bigint[]) AS id, 1.0::float8 AS w
           ), members AS (
             SELECT e.id, 0.9::float8 AS w FROM zara.entity e
             JOIN linked l ON e.service_id = (SELECT service_id FROM zara.entity WHERE id = l.id)
             WHERE e.service_id IS NOT NULL
           ), hop AS (
             SELECT CASE WHEN ed.src = l.id THEN ed.dst ELSE ed.src END AS id, 0.5::float8 AS w
             FROM zara.edge ed JOIN linked l ON l.id IN (ed.src, ed.dst)
             WHERE ed.rel <> 'co_mentioned'
           ), weighted AS (
             SELECT id, max(w) AS w FROM (
               SELECT * FROM linked UNION ALL SELECT * FROM members UNION ALL SELECT * FROM hop) x
             GROUP BY id
           )
           SELECT m.chunk_id,
                  sum(w.w * (CASE WHEN m.extractor = 'defines' THEN 4 ELSE 1 END)
                      * ln(1 + m.count)) AS score,
                  array_agg(DISTINCT e.kind || ':' || e.key) AS via
           FROM zara.mention m
           JOIN weighted w ON w.id = m.entity_id
           JOIN zara.entity e ON e.id = m.entity_id
           WHERE e.kind <> 'doc'
           GROUP BY m.chunk_id
           ORDER BY score DESC
           LIMIT $2""", entity_ids, limit)
    return [(r["chunk_id"], float(r["score"]), {"via": list(r["via"])}) for r in rows]
