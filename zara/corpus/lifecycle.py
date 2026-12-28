"""Lifecycle markers: what a document or a row says about the state of its subject.

infra-docs keeps retired designs on purpose -- for their reversal paths and
their reasoning -- and marks them in about ten spellings. This module turns
those spellings into one vocabulary so the ranker can put a *retired subject*
in the history tier without demoting the *current document* that describes it.

Subject state is inferred here, with its basis recorded. Doc state (is the
document still true?) is a different axis, derived by the staleness pass from
a freshness source -- never from these markers.

Hard states become TIERS, soft ones become RANK OFFSETS inside RRF. Not
multipliers: on a fused score a multiplier is a rank shift whose size depends
on how many lists a chunk appeared in, and on a cross-encoder logit it can
push a retired chunk *up* (ADR 0001).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SUBJECT_STATES = (
    "live",
    "planned",
    "built-not-deployed",
    "disarmed",
    "stopped",
    "retired",
    "never-built",
    "resolved",
)

# History-tier states: shown below live results, kept out of answer context
# unless the question asks about history or names the retired thing.
HISTORY = {"retired", "never-built", "resolved"}

# Rank offset δ added inside RRF -- Σ wᵢ/(k + rᵢ + δ). Planned things are
# real designs of things that do not exist; the others are live and only
# badged.
SUBJECT_DELTA = {
    "live": 0,
    "disarmed": 0,
    "stopped": 0,
    "built-not-deployed": 3,
    "planned": 8,
}
DOC_DELTA = {"current": 0, "notice": 5, "stale": 15, "unknown": 5}
OLDER_CHANGELOG_DELTA = 20


def tier(subject_state: str | None, doc_state: str | None) -> str:
    if doc_state == "superseded":
        return "excluded"
    if subject_state in HISTORY:
        return "history"
    return "main"


def delta(subject_state: str | None, doc_state: str | None) -> int:
    return SUBJECT_DELTA.get(subject_state or "live", 0) + DOC_DELTA.get(doc_state or "current", 0)


# Longest alternatives first, so "NEVER BUILT" is consumed before "BUILT" can
# match inside it. Case-sensitive on purpose: the corpus writes its markers in
# capitals, and lowercase "retired" in running prose ("the retired *arr
# stack") is a mention, not a declaration. The lowercase forms that ARE
# declarations only count in curated text -- a catalogue description or a
# bold span (`lenient=True`).
_STRICT = [
    (r"BUILT,? NOT DEPLOYED", "built-not-deployed"),
    (r"NEVER BUILT", "never-built"),
    (r"NOTHING BUILT", "planned"),
    (r"NOT BUILT", "planned"),
    (r"NOT DEPLOYED", "built-not-deployed"),
    (r"NOT ARMED", "disarmed"),
    (r"DISARMED", "disarmed"),
    (r"DECOMMISSIONED", "retired"),
    (r"RETIRED", "retired"),
    (r"ORPHANED", "retired"),
    (r"RESOLVED", "resolved"),
    (r"STASHED", "stopped"),
    (r"COMMENTED OUT", "planned"),
    (r"SUPERSEDED", "superseded"),
    (r"SUPERSEDES", "supersedes"),
    (r"PLANNED", "planned"),
    (r"DEMO BUILT", "live"),
    (r"BUILT", "live"),
]
_LENIENT = [
    (r"never built", "never-built"),
    (r"shelved", "never-built"),
    (r"decommissioned", "retired"),
    (r"retired", "retired"),
    (r"stashed", "stopped"),
    (r"superseded", "superseded"),
    (r"MODE=plan", "disarmed"),
]

_STRICT_RE = re.compile("|".join(f"(?P<s{i}>\\b{p}\\b)" for i, (p, _) in enumerate(_STRICT)))
_LENIENT_RE = re.compile(
    "|".join(f"(?P<s{i}>\\b{p}\\b)" for i, (p, _) in enumerate(_STRICT))
    + "|"
    + "|".join(f"(?P<l{i}>(?<![\\w=]){p}\\b)" for i, (p, _) in enumerate(_LENIENT))
)
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_STATUS_LINE = re.compile(r"^\s*(?:\*\*)?status:?(?:\*\*)?:?\s*(.+)$", re.I | re.M)


@dataclass(frozen=True)
class Marker:
    text: str
    state: str   # a SUBJECT_STATES value, or "superseded" / "supersedes"
    pos: int


def find(text: str, lenient: bool = False) -> list[Marker]:
    rx = _LENIENT_RE if lenient else _STRICT_RE
    out: list[Marker] = []
    for m in rx.finditer(text):
        name = m.lastgroup or ""
        table = _STRICT if name.startswith("s") else _LENIENT
        out.append(Marker(m.group(0), table[int(name[1:])][1], m.start()))
    return out


def subject_markers(markers: list[Marker]) -> list[Marker]:
    return [m for m in markers if m.state in SUBJECT_STATES]


def state_of(text: str, lenient: bool = False, bold_first: bool = True) -> Marker | None:
    """The first subject-state marker, preferring bold spans.

    Bold first because the corpus declares state in bold at the top of a
    description (``**RETIRED 2026-08-19** — the *arr stack's design``) and
    then goes on to mention other states in passing.
    """
    if bold_first:
        for b in _BOLD.finditer(text):
            found = subject_markers(find(b.group(1), lenient=True))
            if found:
                return found[0]
    found = subject_markers(find(text, lenient=lenient))
    return found[0] if found else None


def mentions_superseded(text: str) -> bool:
    return any(m.state == "superseded" for m in find(text, lenient=True))


def head_state(title: str, head_lines: list[str]) -> Marker | None:
    """Doc-level state from the places a document DECLARES its own state.

    The H1, a leading blockquote, a ``Status:`` line, and bold spans in the
    first three lines after the H1 -- and nowhere else. lab/samba/README.md
    says "before it was decommissioned" on line five about something else
    entirely; reading the whole head would mark a running service retired.
    """
    m = state_of(title, bold_first=False)
    if m:
        return m
    body = [l for l in head_lines if l.strip() and not l.lstrip().startswith("# ")][:3]
    for line in body:
        if line.lstrip().startswith(">"):
            m = state_of(line.lstrip("> "), lenient=True)
            if m:
                return m
        st = _STATUS_LINE.match(line)
        if st:
            m = state_of(st.group(1), lenient=True)
            if m:
                return m
        for b in _BOLD.finditer(line):
            found = subject_markers(find(b.group(1), lenient=True))
            if found:
                return found[0]
    return None


# --- TSV rows -----------------------------------------------------------------

_STATE_COLUMN = {
    "run": "live",
    "running": "live",
    "stop": "stopped",
    "stopped": "stopped",
    "tmpl": "live",
    "never built": "never-built",
    "retired": "retired",
}


def row_state(fields: dict[str, str], key: str) -> Marker | None:
    """State of a registry-style row: its `state` column, else a leading marker.

    Only the first 80 characters of each text column count: a row declares its
    own state up front (``RETIRED 2026-08-19 -- backend is a stopped...``) and
    then explains, and the explanation mentions other things' states freely.
    A row's state belongs to the row and its entity -- never to the document
    its `doc` column names (ADR 0001).
    """
    st = (fields.get("state") or "").strip()
    if st and st != "-":
        mapped = _STATE_COLUMN.get(st.lower())
        if mapped is None:
            m = state_of(st)
            mapped = m.state if m else None
        if mapped is not None:
            lead = _leading_marker(fields, key)
            # A `stop` row whose note says RETIRED is retired, not stopped.
            if lead is not None and mapped in ("stopped", "live") and lead.state in (
                    "retired", "never-built", "planned", "resolved"):
                return lead
            return Marker(st, mapped, 0)
    return _leading_marker(fields, key)


def _leading_marker(fields: dict[str, str], key: str) -> Marker | None:
    km = subject_markers(find(key))
    if km:
        return km[0]
    for col, val in fields.items():
        if col == "state" or not val or val == key:
            continue
        found = subject_markers(find(val[:80]))
        if found:
            return found[0]
    return None
