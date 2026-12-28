"""Small shared helpers: hashing, slugs, token estimates, time."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone


def sha256(*parts: str | bytes) -> str:
    """Hex sha256 over the parts, separated so ("ab","c") != ("a","bc")."""
    h = hashlib.sha256()
    for i, p in enumerate(parts):
        if i:
            h.update(b"\x1f")
        h.update(p.encode("utf-8") if isinstance(p, str) else p)
    return h.hexdigest()


def short_sha(*parts: str | bytes, n: int = 16) -> str:
    return sha256(*parts)[:n]


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime | None = None) -> str:
    return (ts or now()).astimezone(timezone.utc).isoformat(timespec="seconds")


# --- slugs -----------------------------------------------------------------
#
# GitHub's algorithm, deliberately, because the corpus already links to
# anchors by it (`dashboard-plan.md#8-the-wiki`) and Gitea renders the same
# way. Lowercase, drop everything that is not a word character, a space or a
# hyphen, then turn each space into a hyphen WITHOUT collapsing runs -- an em
# dash between two spaces becomes "--", which looks like a bug and is what
# GitHub actually produces. The chunker and the renderer both call this one
# function; two slug implementations would disagree about exactly the headings
# people link to.

_SLUG_DROP = re.compile(r"[^\w\- ]", re.UNICODE)


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).strip().lower()
    # Inline markdown that survives into heading text.
    text = re.sub(r"[`*]", "", text)
    text = _SLUG_DROP.sub("", text)
    return text.replace(" ", "-")


class SlugCounter:
    """GitHub-style de-duplication: foo, foo-1, foo-2."""

    def __init__(self) -> None:
        self._seen: dict[str, int] = {}

    def __call__(self, text: str) -> str:
        base = slugify(text) or "section"
        n = self._seen.get(base)
        if n is None:
            self._seen[base] = 0
            return base
        n += 1
        self._seen[base] = n
        return f"{base}-{n}"


# --- tokens ----------------------------------------------------------------
#
# A tokenizer-free estimate. Chunk sizing only needs to be conservative, not
# exact, and carrying a tokenizer per model to size chunks would couple
# chunking to the model -- the one thing the embedding-space design exists to
# avoid. 3.5 characters per token, not the folklore 4: measured against
# bge-small's WordPiece on this corpus, identifiers and addresses tokenize
# densely, and at 4 a "400-token" chunk was silently truncated at the model's
# 512 (ADR 0001).

CHARS_PER_TOKEN = 3.5

def estimate_tokens(text: str) -> int:
    return max(1, int(len(text) / CHARS_PER_TOKEN + 0.999))


def truncate_tokens(text: str, max_tokens: int) -> str:
    limit = int(max_tokens * CHARS_PER_TOKEN)
    return text if len(text) <= limit else text[:limit]


# --- identifiers -----------------------------------------------------------

ISO_DATE = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
IPV4 = re.compile(
    r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\d.])"
)


def first_date(text: str) -> str | None:
    m = ISO_DATE.search(text)
    return m.group(0) if m else None
