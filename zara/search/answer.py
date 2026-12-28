"""Grounded answers: context packing, the extractive floor, and the validator.

The model is at the edge, never in the middle: retrieval, ranking and the
extractive answer are deterministic and exist before any model is asked.
What a model writes is checked before it is stored, and a failed check is
SHOWN, not hidden -- the extractive answer sits beside it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from zara import literals
from zara.config import Profile
from zara.llm import prompts
from zara.util import estimate_tokens, truncate_tokens

NOT_IN_SOURCES = "NOT IN SOURCES"
_CITE = re.compile(r"\[S(\d{1,2})\]")
_WORD = re.compile(r"[a-z0-9][a-z0-9_.:/-]*[a-z0-9]|[a-z0-9]")
_STATE_CUE = re.compile(r"\b(retired|decommissioned|never built|resolved|superseded|no longer|"
                        r"was|were|used to|previously|formerly|orphaned|stopped|history)\b", re.I)
STOP = set("""a an the and or but if then else of to in on at by for from with without into onto
over under is are was were be been being do does did has have had it its this that these those
there here what which who whom whose when where why how can could should would may might will
shall not no yes as than so such via per each every any all some more most other only own same
very just also too up down out about after before again further once both few nor i you he she
they we me him her them us my your his their our lab""".split())

_STATUS = {
    "retired": "RETIRED — no longer runs",
    "never-built": "NEVER BUILT — designed, never provisioned",
    "resolved": "RESOLVED — history",
    "planned": "PLANNED — not built",
    "built-not-deployed": "BUILT, NOT DEPLOYED",
    "disarmed": "DISARMED — runs in plan mode",
    "stopped": "STOPPED — deliberately off",
}


@dataclass
class Source:
    n: int
    chunk_id: str
    path: str
    anchor: str
    title: str
    heading: str
    status: str
    date: str | None
    text: str
    content_sha: str
    tier: str


@dataclass
class Validation:
    status: str                      # grounded | partial | ungrounded | not-in-sources
    support_ratio: float
    unsupported: list[dict] = field(default_factory=list)
    cited: list[int] = field(default_factory=list)


def status_line(r) -> str:
    parts = []
    s = _STATUS.get(r.subject_state)
    if s:
        parts.append(s)
    if r.doc_state == "superseded":
        parts.append("SUPERSEDED document")
    elif r.doc_state == "stale":
        parts.append("STALE document")
    return "; ".join(parts) or "CURRENT"


def pack_sources(results: list, profile: Profile, history_ok: bool = False) -> list[Source]:
    """At most ``ctx_sources`` sources and ``ctx_tokens`` of text.

    On this CPU a 4B model prefills at 20-60 tokens/s, so every token of
    context is felt before the first word appears (ADR 0001). Meta documents
    -- the ones that quote wrong answers to warn about them -- never go in.
    History-tier sources go in only when the question is about history.
    """
    out: list[Source] = []
    budget = profile.ctx_tokens
    for r in results:
        if len(out) >= profile.ctx_sources or budget <= 0:
            break
        if r.meta or not r.passes_floor:
            continue
        if r.tier == "history" and not history_ok:
            continue
        text = truncate_tokens(r.content, min(budget, 450))
        budget -= estimate_tokens(text)
        out.append(Source(n=len(out) + 1, chunk_id=r.chunk_id, path=r.path, anchor=r.anchor,
                          title=r.title, heading=r.heading, status=status_line(r),
                          date=r.asserted_at, text=text, content_sha=r.content_sha, tier=r.tier))
    return out


def messages(question: str, sources: list[Source], max_lines: int = 8) -> tuple[list[dict], str]:
    system, template_sha = prompts.load("answer.v1")
    system = system.replace("{max_lines}", str(max_lines))
    blocks = []
    for s in sources:
        head = f"[S{s.n}] {s.title} — {s.heading or 'top'} ({s.path})"
        meta = f"STATUS: {s.status}" + (f" · written {s.date}" if s.date else "")
        blocks.append(f"{head}\n{meta}\n{s.text}")
    user = "SOURCES\n\n" + "\n\n---\n\n".join(blocks) + f"\n\nQUESTION: {question}"
    # The fixed system prompt first, so a server with prompt caching
    # (llama.cpp cache_prompt) reuses its prefill across questions.
    return [{"role": "system", "content": system}, {"role": "user", "content": user}], template_sha


def extractive(card, sources: list[Source], limit: int = 2) -> str:
    """The floor: the entity card and the top live passages, cited. Always available.

    Whole passages, not stitched sentences -- stitching mixes a retired claim
    and a live one into a sentence neither source made.
    """
    lines = []
    if card is not None:
        facts = ", ".join(f"{k} {v}" for k, v in (card.facts or {}).items())
        state = f" ({card.state})" if card.state and card.state != "live" else ""
        lines.append(f"**{card.name}**{state}" + (f" — {facts}" if facts else ""))
    for s in [s for s in sources if s.tier == "main"][:limit]:
        lines.append(f"{s.text.strip()} [S{s.n}]")
    return "\n\n".join(lines) if lines else NOT_IN_SOURCES


# Words that carry no evidence in this corpus even though they are not
# English stopwords: every other chunk says a thing "runs" on an "LXC".
DOMAIN_STOP = set("runs run running uses use using lives lxc vm ct guest host lab via".split())


def _stem(w: str) -> str:
    for suf in ("ing", "es", "ed", "s"):
        if len(w) > 4 + len(suf) - 1 and w.endswith(suf) and not w[-len(suf) - 1].isdigit():
            return w[: -len(suf)]
    return w


def _content_words(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall(text.lower())
            if w not in STOP and w not in DOMAIN_STOP and len(w) > 1]


def _supported(word: str, have: set[str]) -> bool:
    """Exact after stemming, or a shared prefix of five characters or more
    (postgres/postgresql, adminer/adminers) -- never for numbers or atoms."""
    if word in have:
        return True
    if len(word) >= 5 and not any(c.isdigit() for c in word):
        return any(h.startswith(word) or word.startswith(h) for h in have if len(h) >= 5)
    return False


_GUEST_ROW = re.compile(r"guests › (\d{3,4})")


def _implied_atoms(source) -> set[str]:
    """A registry guest row says ``id: 290``, never "CT 201" -- but it means it."""
    out = set()
    for m in _GUEST_ROW.finditer(source.heading):
        out.add(f"guest:{m.group(1)}")
    return out


def validate(answer: str, sources: list[Source], idf: dict[str, float] | None = None) -> Validation:
    """Deterministic checks, cheapest first (ADR 0001).

    1. every [Sn] refers to a source that was provided;
    2. every ATOM -- address, host, guest id, path, version, constant -- and
       every quantity must appear, normalised, in the sources the line cites
       (in any source, for a line that cites none);
    3. IDF-weighted content-word support per line ≥ 0.5;
    4. a line citing a history-tier source must carry a state cue ("retired",
       "was", "no longer"...), so a retired route is not stated as live.
    """
    text = answer.strip()
    if not text or text.upper().startswith(NOT_IN_SOURCES):
        return Validation("not-in-sources", 1.0)
    by_n = {s.n: s for s in sources}
    unsupported: list[dict] = []
    cited_all: set[int] = set()
    supported_lines = total_lines = 0
    idf = idf or {}

    for raw in [l for l in text.splitlines() if l.strip()]:
        line = raw.strip()
        cites = [int(n) for n in _CITE.findall(line)]
        bad = [n for n in cites if n not in by_n]
        for n in bad:
            unsupported.append({"line": line[:160], "problem": f"cites S{n}, which was not provided"})
        cites = [n for n in cites if n in by_n]
        cited_all.update(cites)
        claim = _CITE.sub("", line)
        if len(_content_words(claim)) < 2:
            continue
        total_lines += 1
        pool = [by_n[n] for n in cites] or sources
        corpus = "\n".join(s.text + "\n" + s.heading for s in pool)
        corpus_atoms = {l.norm for l in literals.extract(corpus)} | {l.norm.lower() for l in literals.extract(corpus)}
        for src in pool:
            corpus_atoms |= _implied_atoms(src)
        corpus_nums = literals.numbers(corpus)
        line_ok = True
        for lit in literals.extract(claim):
            if lit.kind not in literals.ATOM_KINDS:
                continue
            if lit.norm not in corpus_atoms and lit.norm.lower() not in corpus_atoms:
                unsupported.append({"line": line[:160], "atom": lit.text, "problem": "not in the cited sources"})
                line_ok = False
        for num in literals.numbers(claim) - corpus_nums:
            if re.fullmatch(r"20\d\d", num):
                continue
            unsupported.append({"line": line[:160], "atom": num, "problem": "number not in the cited sources"})
            line_ok = False
        words = set(_content_words(claim))
        have = set(_content_words(corpus))
        weight = lambda w: idf.get(w, 1.0 + math.log1p(len(w)))  # noqa: E731
        total = sum(weight(w) for w in words) or 1.0
        support = sum(weight(w) for w in words if _supported(w, have)) / total
        if support < 0.5:
            unsupported.append({"line": line[:160], "problem": f"weak support ({support:.2f})"})
            line_ok = False
        if not cites:
            unsupported.append({"line": line[:160], "problem": "no citation"})
            line_ok = False
        if any(by_n[n].tier == "history" for n in cites) and not _STATE_CUE.search(claim):
            unsupported.append({"line": line[:160], "problem": "cites a retired source without saying so"})
            line_ok = False
        if line_ok:
            supported_lines += 1

    ratio = supported_lines / total_lines if total_lines else 0.0
    if total_lines == 0:
        status = "ungrounded"
    elif ratio == 1.0:
        status = "grounded"
    elif ratio >= 0.5:
        status = "partial"
    else:
        status = "ungrounded"
    return Validation(status, round(ratio, 3), unsupported, sorted(cited_all))
