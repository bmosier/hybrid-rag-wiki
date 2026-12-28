from types import SimpleNamespace

from zara.config import Profile
from zara.evals import aggregate, score_question
from zara.search import fuse as F
from zara.search.answer import NOT_IN_SOURCES, Source, extractive, pack_sources, validate


def cand(cid, ranks, **info):
    c = F.Candidate(cid)
    c.ranks = dict(ranks)
    c.scores = {k: 1.0 for k in ranks}
    c.info = {"path": f"{cid}.md", "kind": "prose", **info}
    return c


def test_rank_offsets_move_ranks_not_scores():
    a = cand("a", {"lexical": 1})
    b = cand("b", {"lexical": 2})
    a.delta = 15                             # a stale #1
    ranked = F.fuse({"a": a, "b": b}, {"lexical": 1.0}, k=60)
    assert [c.chunk_id for c in ranked] == ["b", "a"]


def test_retired_goes_to_history_not_down_the_list():
    live = cand("live", {"lexical": 3})
    old = cand("old", {"lexical": 1, "dense": 1, "literal": 1}, chunk_state="retired")
    ranked = F.fuse({"live": live, "old": old}, {"lexical": 1, "dense": 1, "literal": 1.5}, 60)
    F.assign_tiers(ranked, history_ok=False, include_superseded=False)
    assert {c.chunk_id: c.tier for c in ranked} == {"live": "main", "old": "history"}
    F.assign_tiers(ranked, history_ok=True, include_superseded=False)
    assert all(c.tier == "main" for c in ranked)


def test_superseded_is_excluded_unless_asked():
    s = cand("s", {"lexical": 1}, doc_state="superseded")
    F.assign_tiers([s], history_ok=True, include_superseded=False)
    assert s.tier == "excluded"


def test_diversity_caps_a_document_but_not_a_registry_section():
    many = [cand(f"p{i}", {"lexical": i}) for i in range(1, 6)]
    for c in many:
        c.info["path"] = "long-plan.md"
    other = cand("x", {"lexical": 9})
    out = F.diversify(many + [other], cap=3)
    assert [c.chunk_id for c in out[:4]] == ["p1", "p2", "p3", "x"]


def test_rerank_is_fused_not_substituted():
    a, b, c = cand("a", {"lexical": 1}), cand("b", {"lexical": 2}), cand("c", {"lexical": 3})
    out = F.apply_rerank([a, b, c], [-3.0, 4.0, 0.0], k=60)      # raw logits, including a negative one
    assert out[0].chunk_id == "b"
    assert 0.0 < out[0].scores["rerank"] < 1.0                   # probabilities, not logits


def src(n, text, heading="guests › 201", tier="main"):
    return Source(n, f"c{n}", "docs/registry.tsv", "a", "registry", heading, "CURRENT", None, text, "x", tier)


def test_validator_catches_wrong_atoms_and_state_flips():
    s2 = src(2, "id: 201\nname: postgresql\naddr: 192.0.2.20\nports: 5432,80\nrole: PostgreSQL 18 + Adminer")
    s1 = src(1, "host: archiver.example.internal\nbackend: 198.51.100.10:8989\nnote: RETIRED 2026-08-19", "routes › archiver", "history")
    assert validate("Postgres runs on LXC 201 at 192.0.2.20, port 5432. [S2]", [s1, s2]).status == "grounded"
    bad = validate("Postgres runs on LXC 201 at 192.0.2.21, port 5433. [S2]", [s1, s2])
    assert bad.status == "ungrounded" and {u.get("atom") for u in bad.unsupported} >= {"192.0.2.21", "5433"}
    assert validate("archiver.example.internal proxies to 198.51.100.10:8989. [S1]", [s1, s2]).status == "ungrounded"
    assert validate("archiver.example.internal was retired; it proxied to 198.51.100.10:8989. [S1]", [s1, s2]).status == "grounded"
    assert validate("Postgres is on 192.0.2.20. [S7]", [s1, s2]).status == "ungrounded"
    assert validate(NOT_IN_SOURCES, [s1, s2]).status == "not-in-sources"


def result(**kw):
    base = dict(meta=False, passes_floor=True, tier="main", content="text", chunk_id="c", path="p.md",
                anchor="a", title="T", heading="H", subject_state="live", doc_state="current",
                asserted_at=None, content_sha="s")
    base.update(kw)
    return SimpleNamespace(**base)


def test_pack_sources_keeps_meta_and_history_out():
    rs = [result(meta=True), result(tier="history"), result(passes_floor=False), result(chunk_id="ok")]
    packed = pack_sources(rs, Profile())
    assert [s.chunk_id for s in packed] == ["ok"]
    assert len(pack_sources(rs, Profile(), history_ok=True)) == 2


def test_extractive_floor_is_never_empty_when_there_are_sources():
    s = src(1, "Postgres lives on LXC 201.")
    assert "[S1]" in extractive(None, [s])
    assert extractive(None, []) == NOT_IN_SOURCES


def test_eval_scoring():
    rs = [SimpleNamespace(path="docs/registry.tsv", anchor="guests-201", section="guests", row_key="201"),
          SimpleNamespace(path="docs/postgres.md", anchor="network-access", section=None, row_key=None)]
    q = {"id": "q1", "intent": "lookup",
         "relevant": [{"path": "docs/registry.tsv", "section": "guests", "row": "201", "grade": 2},
                      {"path": "docs/postgres.md", "anchor": "network-access", "grade": 1}],
         "must_not_top": [{"path": "docs/registry.tsv", "section": "routes", "row": "archiver.example.internal"}]}
    s = score_question(rs, q)
    assert s["hit1"] == 1.0 and s["mrr"] == 1.0 and s["recall5"] == 1.0 and s["violation3"] == 0.0
    assert abs(s["ndcg10"] - 1.0) < 1e-9
    assert aggregate([s])["n"] == 1
