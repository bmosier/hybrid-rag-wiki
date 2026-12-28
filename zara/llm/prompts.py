"""Versioned prompt templates. Every model call records its template's hash,
so "the answers got worse on Tuesday" can be traced to a template change or a
model change rather than argued about (docs/architecture.md §2.3)."""

from __future__ import annotations

from importlib import resources

from zara.util import short_sha


def load(name: str) -> tuple[str, str]:
    text = (resources.files("zara.llm") / "prompts" / f"{name}.txt").read_text()
    return text, f"{name}:{short_sha(text, n=12)}"
