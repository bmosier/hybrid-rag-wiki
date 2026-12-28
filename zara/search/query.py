"""Query understanding: literals, intent cues, entity links. Deterministic.

No HyDE, no multi-query rewriting at query time: on this CPU they cost 5-20 s,
and a small model invents addresses that then steer retrieval (ADR 0001).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import asyncpg

from zara import literals

_HISTORY = re.compile(
    r"\b(?:was|were|used to|previous(?:ly)?|old|older|former(?:ly)?|history|historical|"
    r"retired|decommissioned|why did|originally|before|back when|reversal|revert)\b", re.I)
_LOOKUP = re.compile(r"\b(?:where|which|what(?:'s| is)? (?:the )?(?:ip|address|port|path|host)|"
                     r"address|port|ip)\b", re.I)


@dataclass
class EntityLink:
    entity_id: int
    alias: str
    kind: str
    key: str
    name: str
    state: str | None
    service_id: int | None


@dataclass
class Query:
    text: str
    literals: list[literals.Literal] = field(default_factory=list)
    history: bool = False
    lookup: bool = False
    links: list[EntityLink] = field(default_factory=list)

    @property
    def typed_literals(self) -> list[literals.Literal]:
        return [l for l in self.literals if l.kind in literals.LOOKUP_KINDS or l.kind == "version"]


class AliasIndex:
    """All entity aliases, in memory. A few hundred rows; reloaded after each ingest."""

    def __init__(self, rows: list[asyncpg.Record]) -> None:
        self.loose: dict[str, list[int]] = {}
        self.strict: dict[str, list[int]] = {}
        self.meta: dict[int, asyncpg.Record] = {}
        for r in rows:
            target = self.strict if r["strict"] else self.loose
            target.setdefault(r["alias"], []).append(r["entity_id"])
            self.meta[r["entity_id"]] = r
        words = sorted(self.loose, key=len, reverse=True)
        self._rx = re.compile(
            r"(?<![\w./-])(?:" + "|".join(re.escape(w) for w in words) + r")(?![\w/-]|\.\w)", re.I
        ) if words else None

    @classmethod
    async def load(cls, conn: asyncpg.Connection) -> "AliasIndex":
        rows = await conn.fetch(
            """SELECT a.alias, a.entity_id, a.strict, e.kind, e.key, e.name, e.state, e.service_id
               FROM zara.entity_alias a JOIN zara.entity e ON e.id = a.entity_id""")
        return cls(rows)

    def link(self, text: str) -> list[EntityLink]:
        """Longest-match, non-overlapping. Strict aliases need backticks or exact case."""
        found: list[tuple[int, int, str, list[int]]] = []
        if self._rx is not None:
            for m in self._rx.finditer(text):
                found.append((m.start(), m.end(), m.group(0).lower(), self.loose[m.group(0).lower()]))
        for m in re.finditer(r"`([^`]{1,60})`", text):
            inner = m.group(1).strip().lower()
            if inner in self.strict:
                found.append((m.start(), m.end(), inner, self.strict[inner]))
        # Strict aliases written exactly as the registry spells them, as a
        # whole word ("rasa", "gitea") -- lowercase tokens only, and only for
        # names at least four letters long.
        for tok in re.finditer(r"\b[a-z][a-z0-9-]{3,}\b", text):
            w = tok.group(0)
            if w in self.strict and not any(s <= tok.start() < e for s, e, _, _ in found):
                found.append((tok.start(), tok.end(), w, self.strict[w]))
        found.sort(key=lambda f: (f[0], -(f[1] - f[0])))
        out: list[EntityLink] = []
        end = -1
        for s, e, alias, eids in found:
            if s < end:
                continue
            end = e
            for eid in eids:
                r = self.meta[eid]
                out.append(EntityLink(eid, alias, r["kind"], r["key"], r["name"], r["state"],
                                      r["service_id"]))
        return out


def analyze(text: str, aliases: AliasIndex | None) -> Query:
    q = Query(text=text.strip())
    q.literals = literals.extract(q.text)
    q.history = bool(_HISTORY.search(q.text))
    q.lookup = bool(_LOOKUP.search(q.text)) or any(l.kind in literals.LOOKUP_KINDS for l in q.literals)
    if aliases is not None:
        links = aliases.link(q.text)
        # A guest id or address in the query is a link too, via the literal.
        known = {l.entity_id for l in links}
        for lit in q.literals:
            for eid in [e for a in _literal_aliases(lit) for e in aliases.loose.get(a, [])]:
                if eid not in known:
                    r = aliases.meta[eid]
                    links.append(EntityLink(eid, lit.norm, r["kind"], r["key"], r["name"],
                                            r["state"], r["service_id"]))
                    known.add(eid)
        q.links = links
    return q


def _literal_aliases(lit: literals.Literal) -> list[str]:
    if lit.kind == "guest":
        n = lit.norm.split(":", 1)[1]
        return [f"lxc {n}", f"vm {n}", f"ct {n}"]
    return [lit.norm.lower()]
