"""Typed literals: the identifiers this corpus is full of and stemming mangles.

One extractor, used in three places so they cannot disagree: at ingest (into
``chunk_literal``), at query time (exact match against it), and by the answer
validator (every address, port or version an answer states must appear in a
source it cites). ADR 0001.

Deliberately NOT "anything with a digit, dot or hyphen" -- that flags
``read-only``, ``end-to-end`` and ``2026``. Hyphenated words count only when
they are an entity alias (``archive-lv``), and that is the entity linker's
job, not this module's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IP = rf"{_OCTET}(?:\.{_OCTET}){{3}}"

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # 192.0.2.0/24, 192.0.2.10:7077, 192.0.2.20
    ("ip", re.compile(rf"(?<![\w.]){_IP}(?:/\d{{1,2}})?(?::\d{{2,5}})?(?![\w]|\.\d)")),
    ("host", re.compile(r"\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.(?:internal|local|arpa|lan)\b", re.I)),
    ("guest", re.compile(r"\b(?:LXC|VM|CT)\s?#?(\d{3,4})\b")),
    ("issue", re.compile(r"\bknown-issues(-resolved)?(?:\.md)?\s*#\s*(\d{1,3})\b")),
    ("subject", re.compile(r"(?<![\w$.])(?:lab|zara)(?:\.(?:[A-Za-z0-9_*>-]+|<[a-z|-]+>)){2,}")),
    ("const", re.compile(r"(?<![\w$])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?!\w)")),
    ("fn", re.compile(r"\b(?:fn|workflows)/[a-z][a-z0-9_]*\b")),
    ("unit", re.compile(r"\b[a-z][\w@-]*\.(?:service|timer|path|socket)\b")),
    ("path", re.compile(r"(?<![\w.~/])(?:~|/)(?:[\w.@+-]+/)*[\w.@+-]+/?")),
    ("repo_path", re.compile(r"\b(?:docs|lab|functions|services|infra|zara|deploy)/[\w./-]*[\w/]")),
    ("version", re.compile(r"(?<![\w.])v?\d+\.\d+(?:\.\d+){1,2}(?:-[\w.]+)?(?![\w]|\.\d)")),
    ("code", re.compile(r"`([^`\n]{2,60})`")),
]

_TRAILING = ".,;:)]}'\""


@dataclass(frozen=True)
class Literal:
    kind: str
    norm: str
    text: str


def _norm(kind: str, m: re.Match[str]) -> str | None:
    text = m.group(0)
    if kind == "guest":
        return f"guest:{m.group(1)}"
    if kind == "issue":
        return f"known-issues{m.group(1) or ''}#{m.group(2)}"
    if kind == "code":
        inner = m.group(1).strip()
        # A code span that is prose ("see the README") is not an identifier.
        if len(inner.split()) > 4 or not re.search(r"\w", inner):
            return None
        return inner.lower()
    text = text.rstrip(_TRAILING)
    if kind == "path":
        if text.count("/") < 2 and not text.startswith("~/"):
            return None            # "/api", "/" -- too short to be a real path
        if re.fullmatch(r"[/\d]+", text):
            return None            # "/24" in a CIDR, "1/2"
    if kind == "version" and re.fullmatch(_IP, text.lstrip("v")):
        return None
    if kind in ("host", "subject", "fn", "unit"):
        return text.lower()
    return text


def extract(text: str) -> list[Literal]:
    """Every typed literal in ``text``, de-duplicated, in order of discovery."""
    seen: set[tuple[str, str]] = set()
    out: list[Literal] = []
    for kind, rx in PATTERNS:
        for m in rx.finditer(text):
            norm = _norm(kind, m)
            if not norm:
                continue
            key = (kind, norm)
            if key in seen:
                continue
            seen.add(key)
            out.append(Literal(kind, norm, m.group(0)))
            if kind == "ip" and ("/" in norm or ":" in norm):
                base = re.split(r"[/:]", norm)[0]
                if ("ip", base) not in seen:
                    seen.add(("ip", base))
                    out.append(Literal("ip", base, base))
    return out


# Kinds that make a query a *lookup* -- the questions a registry row answers
# outright ("what is at 192.0.2.30", "which guest runs workflows.example.internal").
LOOKUP_KINDS = {"ip", "host", "guest", "const", "subject", "fn", "unit", "path", "repo_path"}

# Kinds whose values an answer must not invent: each that appears in an
# answer must appear, normalised, in a source it cites.
ATOM_KINDS = {"ip", "host", "guest", "const", "subject", "fn", "unit", "path", "repo_path", "version"}

_NUMBER = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s?(?:%|GiB|GB|G|MiB|MB|M|TiB|TB|T|ms|s|h|d)?(?![\w]|\.\d)")


def numbers(text: str) -> set[str]:
    """Quantities -- "7.34%", "4G", "720h" -- normalised for the validator.

    Bare small integers (list numbering, "phase 2") are dropped: they are the
    main source of false alarms and almost never the load-bearing claim.
    """
    out = set()
    for m in _NUMBER.finditer(text):
        tok = re.sub(r"\s+", "", m.group(0)).lower()
        if tok.isdigit() and int(tok) < 32:
            continue
        out.add(tok)
    return out
