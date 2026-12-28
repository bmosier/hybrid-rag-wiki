"""URLs for documents and Atlas pages -- one function each, used by the
renderer, the search API and llms.txt, so a search hit and the page it links
to cannot disagree."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from zara.util import slugify


def doc_url(source_id: str, path: str) -> str:
    p = PurePosixPath(path)
    if p.suffix == ".md":
        if p.stem.lower() == "readme":
            parent = str(p.parent)
            return f"/{source_id}/" + ("" if parent == "." else parent + "/")
        return f"/{source_id}/{p.with_suffix('')}/"
    return f"/{source_id}/{path}/"


def chunk_url(source_id: str, path: str, anchor: str | None) -> str:
    return doc_url(source_id, path) + (f"#{anchor}" if anchor else "")


def entity_slug(key: str) -> str:
    s = slugify(key.replace("/", "-").replace(".", "-").replace(":", "-").replace("@", "-at-"))
    return re.sub(r"-{2,}", "-", s).strip("-") or "x"


def atlas_url(kind: str, key: str) -> str:
    return f"/atlas/{kind}/{entity_slug(key)}/"
