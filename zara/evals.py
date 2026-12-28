"""Retrieval evaluation: the only honest way to say a model, a weight or a
reranker helped (docs/architecture.md §5.7, ADR 0001).

Golden questions live in evals/golden.yaml:

    - id: q001
      q: Where does Postgres live?
      intent: lookup            # lookup | howto | why | lifecycle | temporal | multihop | unanswerable
      split: dev                # dev | holdout -- holdout runs only when activating a change
      relevant:                 # graded 2 (answers it) / 1 (helps)
        - {path: docs/registry.tsv, section: guests, row: "290", grade: 2}
        - {path: docs/postgres.md, grade: 1}
      must_not_top:             # must not appear in the top 3 (retired/obsolete traps)
        - {path: docs/registry.tsv, section: routes, row: sync-worker.example.internal}
      answer_atoms: [192.0.2.20]

Labels are (path, anchor) or (path, section, row) -- never chunk ids, which a
rebuild is allowed to change. Metrics: hit@1, recall@5, recall@10, MRR,
nDCG@10 (graded), violation@3, and for history-intent questions recall@5 so
over-suppression of history shows up too.
"""

from __future__ import annotations

import asyncio
import math
import sys
from pathlib import Path

import yaml

DEFAULT_GOLDEN = Path(__file__).resolve().parent.parent / "evals" / "golden.yaml"


def load(path: Path | str = DEFAULT_GOLDEN) -> list[dict]:
    data = yaml.safe_load(Path(path).read_text()) or []
    return data if isinstance(data, list) else data.get("questions", [])


def _matches(result, label: dict) -> bool:
    if result.path != label.get("path"):
        return False
    if label.get("anchor") is not None and result.anchor != label["anchor"]:
        return False
    if label.get("row") is not None:
        if str(result.row_key) != str(label["row"]):
            return False
        if label.get("section") and result.section != label["section"]:
            return False
    elif label.get("section") and (result.section or "") != label["section"]:
        return False
    return True


def score_question(results: list, q: dict) -> dict:
    rel = q.get("relevant") or []
    must_not = q.get("must_not_top") or []
    ranks = []
    gains = []
    for i, r in enumerate(results[:10], start=1):
        g = max((lab.get("grade", 1) for lab in rel if _matches(r, lab)), default=0)
        gains.append(g)
        if g:
            ranks.append(i)
    found5 = sum(1 for lab in rel if any(_matches(r, lab) for r in results[:5]))
    found10 = sum(1 for lab in rel if any(_matches(r, lab) for r in results[:10]))
    ideal = sorted((lab.get("grade", 1) for lab in rel), reverse=True)[:10]
    dcg = sum((2 ** g - 1) / math.log2(i + 1) for i, g in enumerate(gains, start=1))
    idcg = sum((2 ** g - 1) / math.log2(i + 1) for i, g in enumerate(ideal, start=1)) or 1.0
    violation = any(_matches(r, lab) for r in results[:3] for lab in must_not)
    return {
        "id": q["id"], "intent": q.get("intent"),
        "hit1": 1.0 if ranks and ranks[0] == 1 else 0.0,
        "recall5": found5 / len(rel) if rel else None,
        "recall10": found10 / len(rel) if rel else None,
        "mrr": 1.0 / ranks[0] if ranks else 0.0,
        "ndcg10": dcg / idcg if rel else None,
        "violation3": 1.0 if violation else 0.0,
        "top": [f"{r.path}#{r.anchor}" for r in results[:5]],
    }


def aggregate(rows: list[dict]) -> dict:
    def mean(key, pred=lambda r: True):
        vals = [r[key] for r in rows if pred(r) and r.get(key) is not None]
        return round(sum(vals) / len(vals), 4) if vals else None
    answerable = lambda r: r.get("intent") != "unanswerable"  # noqa: E731
    return {
        "n": len(rows),
        "hit1": mean("hit1", answerable), "recall5": mean("recall5"), "recall10": mean("recall10"),
        "mrr": mean("mrr", answerable), "ndcg10": mean("ndcg10"), "violation3": mean("violation3"),
        "history_recall5": mean("recall5", lambda r: r.get("intent") in ("lifecycle", "temporal")),
    }


async def run_eval(rt, split: str = "dev", space: str | None = None, profile: str = "default",
                   retrievers: set[str] | None = None, golden: Path | str = DEFAULT_GOLDEN,
                   use_rerank: bool = True, record: bool = True) -> dict:
    from zara.search.engine import SearchEngine
    questions = [q for q in load(golden) if split in ("all", q.get("split", "dev"))]
    engine = SearchEngine(rt.cfg, rt.pool, rt.embedders(), rt.reranker if use_rerank else None)
    rows = []
    for q in questions:
        res = await engine.search(q["q"], k=10, profile=profile, space=space, retrievers=retrievers,
                                  use_rerank=use_rerank)
        rows.append(score_question(res.results, q))
    metrics = aggregate(rows)
    space = space or await engine.active_space()
    if record and rt.pool is not None:
        async with rt.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO ledger.eval_run (space, profile, split, config, metrics, per_question)
                   VALUES ($1,$2,$3,$4,$5,$6)""",
                space, profile, split, {"retrievers": sorted(retrievers or []), "rerank": use_rerank,
                                        "golden": str(golden)}, metrics, rows)
        await rt.events.publish("eval.run.finished", {"space": space, "profile": profile, "split": split,
                                                      "retrievers": sorted(retrievers or []), **metrics})
    return {"metrics": metrics, "worst": sorted(rows, key=lambda r: r["mrr"])[:10]}


# --- label checking: every label must point at something that exists ------------------------

def check_labels(golden: Path | str, repo: Path | str) -> list[str]:
    """Parse the corpus exactly as the indexer does and verify every label.

    Returns a list of problems. Used by CI and by whoever writes questions:
    a label pointing at a renamed heading silently scores zero forever.
    """
    from zara.corpus.markdown import parse_markdown
    from zara.corpus.tsv import parse_tsv
    repo = Path(repo)
    problems = []
    cache: dict[str, object] = {}

    def doc(path: str):
        if path not in cache:
            f = repo / path
            if not f.exists():
                cache[path] = None
            else:
                text = f.read_text(encoding="utf-8")
                cache[path] = parse_tsv(path, text) if path.endswith(".tsv") else parse_markdown(path, text)
        return cache[path]

    seen_ids = set()
    for q in load(golden):
        qid = q.get("id", "?")
        if qid in seen_ids:
            problems.append(f"{qid}: duplicate id")
        seen_ids.add(qid)
        if not q.get("q"):
            problems.append(f"{qid}: no question text")
        if q.get("intent") != "unanswerable" and not q.get("relevant"):
            problems.append(f"{qid}: answerable question with no relevant labels")
        for key in ("relevant", "must_not_top"):
            for lab in q.get(key) or []:
                d = doc(lab.get("path", ""))
                if d is None:
                    problems.append(f"{qid}: {key} path {lab.get('path')!r} does not exist")
                    continue
                if lab.get("anchor") is not None:
                    anchors = {s.anchor for s in d.sections} | {r.anchor for s in d.sections for r in s.rows}
                    if lab["anchor"] not in anchors:
                        problems.append(f"{qid}: anchor {lab['anchor']!r} not in {lab['path']}")
                if lab.get("row") is not None:
                    rows = {(s.title, r.key) for s in d.sections for r in s.rows}
                    if lab.get("section"):
                        if (lab["section"], str(lab["row"])) not in rows:
                            problems.append(f"{qid}: row {lab['section']}/{lab['row']} not in {lab['path']}")
                    elif not any(k == str(lab["row"]) for _, k in rows):
                        problems.append(f"{qid}: row {lab['row']!r} not in {lab['path']}")
    return problems


def anchors_main(argv: list[str]) -> int:
    """`python -m zara.evals anchors <repo> <path>` -- list a document's anchors and rows."""
    from zara.corpus.markdown import parse_markdown
    from zara.corpus.tsv import parse_tsv
    repo, path = Path(argv[0]), argv[1]
    text = (repo / path).read_text(encoding="utf-8")
    d = parse_tsv(path, text) if path.endswith(".tsv") else parse_markdown(path, text)
    for s in d.sections:
        if s.level:
            print(f"{'  ' * (max(s.level, 2) - 2)}#{s.anchor}   {s.title}")
        for r in s.rows:
            print(f"    row section={s.title} row={r.key!r} anchor={r.anchor}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "check":
        probs = check_labels(sys.argv[2], sys.argv[3])
        print("\n".join(probs) if probs else f"ok: {len(load(sys.argv[2]))} questions, every label resolves")
        sys.exit(1 if probs else 0)
    if len(sys.argv) >= 2 and sys.argv[1] == "anchors":
        sys.exit(anchors_main(sys.argv[2:]))
    print("usage: python -m zara.evals check <golden.yaml> <repo> | anchors <repo> <path>")
    sys.exit(2)
