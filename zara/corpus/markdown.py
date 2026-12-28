"""Markdown → ParsedDoc: front matter, a section tree, blocks, links.

Blocks are kept as the *source text* of each top-level markdown-it token
group, sliced by line range. That keeps chunk content exactly as written --
fenced commands still copy-paste, tables still read as tables -- and lets the
renderer re-parse the same bytes it was indexed from.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

import yaml
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.front_matter import front_matter_plugin

from zara.corpus.model import Block, Link, ParsedDoc, Section
from zara.util import SlugCounter

HEAD_LINES = 12


def md_parser() -> MarkdownIt:
    """The one markdown configuration: CommonMark + GFM tables + strikethrough.

    ``html`` stays on because the corpus uses a few inline tags and comments
    (``<!-- ci: re-trigger -->``); the renderer escapes nothing it did not
    have to, and the site is served from our own origin with a CSP.
    """
    md = MarkdownIt("commonmark", {"html": True, "linkify": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.use(front_matter_plugin)
    return md


_KIND = {
    "paragraph_open": "paragraph",
    "fence": "code",
    "code_block": "code",
    "table_open": "table",
    "blockquote_open": "blockquote",
    "bullet_list_open": "list",
    "ordered_list_open": "list",
    "html_block": "html",
    "hr": "hr",
}


def inline_text(tok: Token | None) -> str:
    """Heading text as a reader sees it: code spans, emphasis and links reduced to their text."""
    if tok is None or not tok.children:
        return (tok.content if tok else "").strip()
    out: list[str] = []
    for c in tok.children:
        if c.type in ("text", "code_inline", "html_inline"):
            out.append(c.content)
        elif c.type in ("softbreak", "hardbreak"):
            out.append(" ")
    return "".join(out).strip()


def parse_markdown(path: str, text: str) -> ParsedDoc:
    md = md_parser()
    tokens = md.parse(text)
    lines = text.splitlines()

    front: dict = {}
    for t in tokens:
        if t.type == "front_matter":
            try:
                loaded = yaml.safe_load(t.content) or {}
                front = loaded if isinstance(loaded, dict) else {}
            except yaml.YAMLError:
                front = {}
            break

    slug = SlugCounter()
    sections: list[Section] = [Section(level=0, title="", anchor="", heading_path=[])]
    stack: list[tuple[int, str]] = []   # (level, title) for the heading path
    links: list[Link] = []
    title: str | None = str(front["title"]) if front.get("title") else None

    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.type == "heading_open":
            level = int(t.tag[1])
            inline = tokens[i + 1] if i + 1 < len(tokens) else None
            htext = inline_text(inline)
            if level == 1 and title is None:
                title = htext
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, htext))
            # The doc title (the first H1) is the document, not a path step.
            path_titles = [s for (lv, s) in stack if not (lv == 1 and s == title)]
            sections.append(Section(level=level, title=htext, anchor=slug(htext),
                                    heading_path=path_titles))
            _collect_links(inline, sections[-1].anchor, links)
            i += 3  # heading_open, inline, heading_close
            continue

        kind = _KIND.get(t.type)
        if kind is not None and t.level == 0 and t.map:
            start, end = t.map
            j = _close_index(tokens, i)
            for k in range(i, j + 1):
                if tokens[k].type == "inline":
                    _collect_links(tokens[k], sections[-1].anchor, links)
            block_text = "\n".join(lines[start:end]).rstrip()
            if block_text.strip():
                sections[-1].blocks.append(Block(kind, block_text, start, end))
            i = j + 1
            continue
        i += 1

    if title is None:
        title = _title_from_path(path)
    head = "\n".join(_body_lines(lines)[:HEAD_LINES])
    return ParsedDoc(path=path, kind="markdown", title=title, front_matter=front,
                     sections=sections, links=links, head=head, text=text)


def _close_index(tokens: list[Token], i: int) -> int:
    t = tokens[i]
    if t.nesting != 1:
        return i
    depth = 0
    for k in range(i, len(tokens)):
        depth += tokens[k].nesting
        if depth == 0:
            return k
    return len(tokens) - 1


def _collect_links(tok: Token | None, anchor: str, out: list[Link]) -> None:
    if tok is None or not tok.children:
        return
    kids = tok.children
    for n, c in enumerate(kids):
        if c.type == "link_open":
            href = str(c.attrs.get("href", ""))
            text_parts = []
            for d in kids[n + 1:]:
                if d.type == "link_close":
                    break
                if d.type in ("text", "code_inline"):
                    text_parts.append(d.content)
            out.append(Link(href=href, text="".join(text_parts).strip(), anchor=anchor))


def _body_lines(lines: list[str]) -> list[str]:
    """Lines after front matter, blank lines dropped."""
    out, in_front = [], False
    for n, line in enumerate(lines):
        if n == 0 and line.strip() == "---":
            in_front = True
            continue
        if in_front:
            if line.strip() == "---":
                in_front = False
            continue
        if line.strip():
            out.append(line)
    return out


def _title_from_path(path: str) -> str:
    p = PurePosixPath(path)
    stem = p.parent.name if p.stem.lower() == "readme" and p.parent.name else p.stem
    return re.sub(r"[-_]+", " ", stem).strip() or path


def resolve_link(from_path: str, href: str) -> tuple[str | None, str | None]:
    """A relative link → (repo path, anchor). External links → (None, None).

    ``docs/wiki-search-plan.md`` linking ``dashboard-plan.md#8-the-wiki``
    resolves to (``docs/dashboard-plan.md``, ``8-the-wiki``); ``#8-the-wiki``
    alone is the same file.
    """
    if not href or re.match(r"^[a-z][a-z0-9+.-]*:", href, re.I) or href.startswith("//"):
        return None, None
    target, _, anchor = href.partition("#")
    if not target:
        return from_path, anchor or None
    base = PurePosixPath(from_path).parent
    parts: list[str] = []
    for part in (base / target).parts:
        if part == "..":
            if parts:
                parts.pop()
        elif part not in (".", ""):
            parts.append(part)
    return "/".join(parts), anchor or None
