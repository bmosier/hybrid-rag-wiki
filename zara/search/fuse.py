"""Fusion: weighted reciprocal rank with rank offsets, then tiers, then diversity.

    score(c) = Σ_r  w_r / (k + rank_r(c) + δ(c))

δ is where soft lifecycle signals live -- a stale document, a planned subject,
an older changelog note contradicted by a newer one. Hard states are not
scores at all but TIERS: a superseded document is excluded, a retired subject
goes to the history group under the live results. ADR 0001 has the arithmetic
that ruled out multiplying fused scores.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from zara.config import Profile
from zara.corpus import lifecycle


@dataclass
class Candidate:
    chunk_id: object
    ranks: dict[str, int] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    details: dict[str, dict] = field(default_factory=dict)
    fused: float = 0.0
    delta: int = 0
    tier: str = "main"
    passes_floor: bool = False
    info: dict = field(default_factory=dict)      # hydrated chunk + doc fields


def collect(lists: dict[str, list[tuple]]) -> dict[object, Candidate]:
    cands: dict[object, Candidate] = {}
    for name, items in lists.items():
        for rank, (cid, score, detail) in enumerate(items, start=1):
            c = cands.setdefault(cid, Candidate(cid))
            c.ranks[name] = rank
            c.scores[name] = score
            c.details[name] = detail
    return cands


def fuse(cands: dict[object, Candidate], weights: dict[str, float], k: int) -> list[Candidate]:
    for c in cands.values():
        c.fused = sum(weights.get(name, 0.0) / (k + rank + c.delta) for name, rank in c.ranks.items())
    return sorted(cands.values(), key=lambda c: c.fused, reverse=True)


def diversify(ranked: list[Candidate], cap: int, window: int = 10) -> list[Candidate]:
    """At most ``cap`` results per (document, TSV section) inside the first ``window``.

    Per document for prose, so one long plan cannot fill the page; per
    section for registry rows, because "what runs on CT 101" genuinely needs
    several rows of the same file (ADR 0001).
    """
    out, overflow, count = [], [], {}
    for c in ranked:
        key = (c.info.get("path"), c.info.get("section") if c.info.get("kind") == "row" else None)
        if len(out) < window and count.get(key, 0) >= cap:
            overflow.append(c)
            continue
        count[key] = count.get(key, 0) + 1
        out.append(c)
    return out + overflow


def sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def apply_rerank(ranked: list[Candidate], rerank_scores: list[float], k: int) -> list[Candidate]:
    """Fuse the reranker's order (w=2) with the first-stage order (w=1).

    The reranker's raw output is a logit, turned into a probability first; its
    ORDER is what is fused, so a cross-encoder that is confidently wrong about
    one chunk moves it, rather than replacing everything the first stage knew.
    """
    probs = [sigmoid(s) for s in rerank_scores]
    order = sorted(range(len(ranked)), key=lambda i: probs[i], reverse=True)
    rr_rank = {ranked[i].chunk_id: r for r, i in enumerate(order, start=1)}
    for first_rank, c in enumerate(ranked, start=1):
        c.scores["rerank"] = probs[ranked.index(c)]
        c.ranks["rerank"] = rr_rank[c.chunk_id]
        c.fused = 1.0 / (k + first_rank) + 2.0 / (k + rr_rank[c.chunk_id])
    return sorted(ranked, key=lambda c: c.fused, reverse=True)


def assign_tiers(cands: list[Candidate], *, history_ok: bool, include_superseded: bool) -> None:
    for c in cands:
        subj = c.info.get("chunk_state") or c.info.get("doc_subject_state")
        t = lifecycle.tier(subj, c.info.get("doc_state"))
        if t == "excluded" and include_superseded:
            t = "history"
        if t == "history" and history_ok:
            t = "main"
        c.tier = t


def offsets(cands: dict[object, Candidate], newer_by_entity: dict[int, str]) -> None:
    """δ per candidate: subject and doc state, plus an older changelog note.

    A dated note is contradicted-by-default when a newer note or a registry row
    in the same candidate set names the same entity: vg0/data at 5.69 % in an
    old note and 7.34 % in a newer one should not rank alike.
    """
    for c in cands.values():
        subj = c.info.get("chunk_state") or c.info.get("doc_subject_state")
        c.delta = lifecycle.delta(subj, c.info.get("doc_state"))
        if c.info.get("kind") == "note" and c.info.get("asserted_at"):
            mine = str(c.info["asserted_at"])
            for eid in c.info.get("entities", []):
                newest = newer_by_entity.get(eid)
                if newest and newest > mine:
                    c.delta += lifecycle.OLDER_CHANGELOG_DELTA
                    break


def floor(c: Candidate, profile: Profile, top_lexical: float) -> bool:
    """Does this candidate carry real evidence, or only rank?

    RRF has no absolute scale, so "relevant enough to show a model" needs its
    own test: a literal or entity hit, a lexical score within reach of the
    best one, or a dense similarity over the profile's floor.
    """
    if "literal" in c.ranks or ("entities" in c.ranks and c.scores.get("entities", 0) >= 1.0):
        return True
    if top_lexical and c.scores.get("lexical", 0.0) >= 0.35 * top_lexical:
        return True
    return c.scores.get("dense", 0.0) >= profile.dense_floor
