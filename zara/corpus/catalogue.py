"""A catalogue file: a markdown table whose rows describe other documents.

infra-docs's CLAUDE.md carries one -- every prose doc with its purpose, its
reading cost, and its lifecycle in bold (``**RETIRED 2026-08-19**``). It is the
best-maintained metadata in that repo, so a source can name it and every row
whose first cell is a path becomes that document's description and a
lifecycle signal (docs/architecture.md §3.4, §4.1 rule 3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_ROW = re.compile(r"^\|(?P<cells>.+)\|\s*$")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


@dataclass
class CatalogueEntry:
    path: str
    description: str


def parse_catalogue(text: str, known_paths: set[str]) -> dict[str, CatalogueEntry]:
    out: dict[str, CatalogueEntry] = {}
    for line in text.splitlines():
        m = _ROW.match(line.strip())
        if not m:
            continue
        cells = [c.strip() for c in m.group("cells").split("|")]
        if len(cells) < 2 or set(cells[0]) <= set("-: "):
            continue
        first = cells[0]
        link = _LINK.search(first)
        path = (link.group(2) if link else first).strip("` ")
        path = path.split("#", 1)[0]
        if path not in known_paths:
            continue
        out[path] = CatalogueEntry(path=path, description=cells[-1])
    return out
