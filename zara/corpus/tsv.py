"""TSV policy files → ParsedDoc, row by row.

registry.tsv is two things in one file: a dated changelog in its ``#`` header
and a set of tables under ``## SECTION`` lines. Both are ingested, differently:

* the header becomes **notes** -- one per finding
  (``# (2026-09-15: CT 105 rasa BUILT …``) -- which chunk as changelog prose
  carrying their own dates;
* every row becomes its own **record**, because a row is a complete answer
  ("where is Postgres?") and a wall of tabs is noise to every neighbour
  (wiki-search-plan §1: "the single highest-value ingestion decision").

A TSV with no ``## SECTION`` lines is one table whose header is its first
non-comment line -- or, as in lab/dns-filter/adlists.tsv, its last comment line
when that line is tab-separated.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from zara.corpus.model import Note, ParsedDoc, Row, Section
from zara.util import SlugCounter, first_date

_SECTION = re.compile(r"^##\s*SECTION\s+(?P<name>[\w-]+)\s*(?:--\s*(?P<desc>.*))?$")


def _comment_text(line: str) -> str:
    return re.sub(r"^#\s?", "", line)


def _split_notes(lines: list[tuple[int, str]]) -> list[Note]:
    """Group comment lines into notes.

    A note is an UNINDENTED ``# `` line plus the indented ``#  `` lines that
    continue it; a bare ``#`` ends one. registry.tsv writes every finding that
    way. Files whose comments are flat paragraphs (expiries.tsv) come out as
    one note per line and are packed back together by the chunker.
    """
    notes: list[Note] = []
    cur: list[str] = []
    cur_start = last = 0

    def flush() -> None:
        nonlocal cur
        text = "\n".join(cur).strip()
        if text:
            notes.append(Note(text=text, date=first_date(cur[0]), start=cur_start, end=last + 1))
        cur = []

    for n, line in lines:
        if line.strip() == "#":
            flush()
            last = n
            continue
        continuation = line.startswith("#  ") or line.startswith("#\t")
        if cur and not continuation:
            flush()
        if not cur:
            cur_start = n
        cur.append(_comment_text(line))
        last = n
    flush()
    return notes


def parse_tsv(path: str, text: str) -> ParsedDoc:
    lines = text.splitlines()
    slug = SlugCounter()
    sections: list[Section] = []

    # --- the header: every comment line before the first table ---------------
    header_lines: list[tuple[int, str]] = []
    n = 0
    while n < len(lines):
        line = lines[n]
        if line.startswith("#") and not _SECTION.match(line):
            header_lines.append((n, line))
            n += 1
        elif not line.strip():
            n += 1
        else:
            break

    body = lines[n:]
    has_sections = any(_SECTION.match(l) for l in body)

    # adlists.tsv keeps its column header on the LAST comment line.
    comment_header: list[str] | None = None
    if not has_sections and header_lines and "\t" in header_lines[-1][1]:
        comment_header = [c.strip() for c in _comment_text(header_lines[-1][1]).split("\t")]
        header_lines = header_lines[:-1]

    title = _title(path, header_lines)
    notes = _split_notes(header_lines)
    if notes:
        sections.append(Section(level=2, title="Notes", anchor=slug("notes"),
                                heading_path=["Notes"], kind="tsv-notes", notes=notes))

    current: Section | None = None
    pending_comments: list[tuple[int, str]] = []

    def start_table(name: str, desc: str) -> Section:
        s = Section(level=2, title=name, anchor=slug(name), heading_path=[name],
                    kind="tsv-table", description=desc)
        sections.append(s)
        return s

    if not has_sections:
        current = start_table(PurePosixPath(path).stem, "")
        if comment_header:
            current.header = comment_header

    for k, line in enumerate(body, start=n):
        m = _SECTION.match(line)
        if m:
            if current is not None and pending_comments:
                current.notes.extend(_split_notes(pending_comments))
            pending_comments = []
            current = start_table(m.group("name"), (m.group("desc") or "").strip())
            continue
        if current is None:
            continue
        if line.startswith("#"):
            pending_comments.append((k, line))
            continue
        if not line.strip():
            continue
        cells = line.split("\t")
        if not current.header:
            current.header = [c.strip() for c in cells]
            continue
        width = len(current.header)
        if len(cells) > width:            # a stray tab inside the last column
            cells = cells[: width - 1] + ["\t".join(cells[width - 1:])]
        cells += ["-"] * (width - len(cells))
        fields = {h: c.strip() for h, c in zip(current.header, cells)}
        key = cells[0].strip()
        current.rows.append(Row(section=current.title, key=key,
                                anchor=slug(f"{current.title}-{key}"),
                                fields=fields, line=k))
    if current is not None and pending_comments:
        current.notes.extend(_split_notes(pending_comments))

    head = "\n".join(_comment_text(l) for _, l in header_lines[:12])
    return ParsedDoc(path=path, kind="tsv", title=title, front_matter={},
                     sections=sections, links=[], head=head, text=text)


def _title(path: str, header_lines: list[tuple[int, str]]) -> str:
    if header_lines:
        first = _comment_text(header_lines[0][1]).strip()
        name = first.split(" -- ")[0].strip()
        if 3 <= len(name) <= 80:
            return name
    return PurePosixPath(path).name


def render_row(fields: dict[str, str]) -> str:
    """A row as labelled fields -- readable by an embedding model and a small LLM.

    ``-`` cells are dropped: the file uses ``-`` for "not applicable", and
    "ports: -" is noise in an embedding.
    """
    return "\n".join(f"{k}: {v}" for k, v in fields.items() if v and v != "-")
