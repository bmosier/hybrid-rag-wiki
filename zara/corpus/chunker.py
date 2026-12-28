"""ParsedDoc → ChunkDraft list.

Rules, each learned from reading the corpus rather than from a RAG tutorial:

* **Sections are the unit.** A section under the target is one chunk; a longer
  one is packed paragraph-group by paragraph-group up to the target, never
  past the cap.
* **A fence is never split, and a table is split only into row groups that
  repeat its header.** Half a command is worse than none, and table rows
  without their header are a list of numbers.
* **A blockquote, or a paragraph that opens with ⚠️, travels with the block
  before it.** In this corpus both are traps qualifying the instruction above
  them; retrieved alone they are warnings about nothing.
* **A heading with no body of its own is not a chunk.**
* **Every chunk carries a context header** -- title, path, heading path -- and
  deliberately NO lifecycle state: state changes daily and belongs to ranking;
  putting it in the embedding input would re-embed a document every time a
  badge flipped.
* **A TSV row is one chunk**, whatever its length (the embedding input is
  truncated at the model; the stored row never is). A dated finding is one
  chunk -- or, when long, a run of chunks split at its own ALL-CAPS lead-ins
  (FOUND, ALSO, GRANTED…), each repeating the finding's first line.

Sizes are in estimated tokens (util.CHARS_PER_TOKEN): target 256, cap 480,
under bge-small's 512 with room for the header (ADR 0001).
"""

from __future__ import annotations

import re

from zara.corpus import lifecycle
from zara.corpus.model import Block, ChunkDraft, Note, ParsedDoc, Section
from zara.corpus.tsv import render_row
from zara.util import estimate_tokens

TARGET = 256
CAP = 480
MIN_TOKENS = 10

_CAPS_LEAD = re.compile(r"^\s*(?:[A-Z][A-Z0-9'-]{2,}[ :,.]){1,6}")
_WARN = re.compile(r"^\s*(?:\*\*)?⚠")


def context_header(doc: ParsedDoc, heading_path: list[str]) -> str:
    head = f"{doc.title} ({doc.path})"
    if heading_path:
        head += "\n› " + " › ".join(heading_path)
    return head


def chunk_doc(doc: ParsedDoc, card: str | None = None) -> list[ChunkDraft]:
    out: list[ChunkDraft] = []
    if card:
        out.append(_card(doc, card))
    for section in doc.sections:
        if section.kind == "tsv-notes":
            out.extend(_chunk_notes(doc, ["Notes"], section.anchor, section.notes, None))
        elif section.kind == "tsv-table":
            out.extend(_chunk_rows(doc, section))
            if section.notes:
                out.extend(_chunk_notes(doc, [section.title], section.anchor, section.notes,
                                        section.title))
        else:
            out.extend(_chunk_prose(doc, section))
    for n, c in enumerate(out):
        c.ordinal = n
    return out


# --- the card ------------------------------------------------------------------

def _card(doc: ParsedDoc, description: str) -> ChunkDraft:
    """What the catalogue says this document is, plus its outline.

    The answer to "which doc explains X" is usually in a curated one-line
    description, not in any single section of the doc.
    """
    outline = [s.title for s in doc.sections if s.level == 2][:25]
    content = description.strip()
    if outline:
        content += "\n\nSections: " + " · ".join(outline)
    return ChunkDraft(ordinal=0, kind="card", anchor="", heading_path=[],
                      content=content, context=context_header(doc, []),
                      markers=[m.text for m in lifecycle.find(description, lenient=True)])


# --- prose ---------------------------------------------------------------------

def _groups(blocks: list[Block]) -> list[list[Block]]:
    groups: list[list[Block]] = []
    for b in blocks:
        attach = b.kind == "blockquote" or (b.kind == "paragraph" and _WARN.match(b.text))
        if attach and groups:
            groups[-1].append(b)
        else:
            groups.append([b])
    return groups


def _split_table(block: Block, budget: int) -> list[Block]:
    """A table over budget → row groups, each repeating the header and separator."""
    lines = block.text.splitlines()
    if len(lines) < 3:
        return [block]
    head, rows = lines[:2], lines[2:]
    out, cur = [], []
    head_t = estimate_tokens("\n".join(head))
    cur_t = head_t
    start = block.start + 2
    for i, row in enumerate(rows):
        t = estimate_tokens(row)
        if cur and cur_t + t > budget:
            out.append(Block("table", "\n".join(head + cur), start, block.start + 2 + i))
            cur, cur_t, start = [], head_t, block.start + 2 + i
        cur.append(row)
        cur_t += t
    if cur:
        out.append(Block("table", "\n".join(head + cur), start, block.end))
    return out


_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s")


def _split_list(block: Block, budget: int) -> list[Block]:
    """A list over budget → groups of whole top-level items."""
    lines = block.text.splitlines()
    items: list[list[str]] = []
    for line in lines:
        if _ITEM.match(line) or not items:
            items.append([line])
        else:
            items[-1].append(line)
    out, cur, cur_t, start = [], [], 0, block.start
    offset = block.start
    for item in items:
        t = estimate_tokens("\n".join(item))
        if cur and cur_t + t > budget:
            out.append(Block("list", "\n".join(cur), start, offset))
            cur, cur_t, start = [], 0, offset
        cur.extend(item)
        cur_t += t
        offset += len(item)
    if cur:
        out.append(Block("list", "\n".join(cur), start, block.end))
    return out


def _chunk_prose(doc: ParsedDoc, section: Section) -> list[ChunkDraft]:
    if not section.blocks:
        return []
    heading_markers = lifecycle.subject_markers(lifecycle.find(section.title))
    override = heading_markers[0].state if heading_markers else None
    header = context_header(doc, section.heading_path)
    target = max(64, TARGET - estimate_tokens(header))
    cap = max(96, CAP - estimate_tokens(header))

    chunks: list[ChunkDraft] = []
    buf: list[Block] = []
    buf_t = 0

    def emit() -> None:
        nonlocal buf, buf_t
        text = "\n\n".join(b.text for b in buf).strip()
        if text and estimate_tokens(text) >= MIN_TOKENS:
            chunks.append(ChunkDraft(
                ordinal=0, kind="prose", anchor=section.anchor,
                heading_path=list(section.heading_path), content=text, context=header,
                markers=[m.text for m in lifecycle.find(text)], subject_state=override,
                lines=[(b.start, b.end) for b in buf]))
        buf, buf_t = [], 0

    for group in _groups(section.blocks):
        expanded: list[Block] = []
        for b in group:
            if b.kind == "table" and estimate_tokens(b.text) > cap:
                expanded.extend(_split_table(b, cap))
            elif b.kind == "list" and estimate_tokens(b.text) > cap:
                expanded.extend(_split_list(b, target))
            else:
                expanded.append(b)
        # A split table's row groups each stand alone; everything else in a
        # group stays together.
        units = [[b] for b in expanded] if len(expanded) > len(group) else [expanded]
        for unit in units:
            t = sum(estimate_tokens(b.text) for b in unit)
            if buf and buf_t + t > target:
                emit()
            buf.extend(unit)
            buf_t += t
            if buf_t > cap:
                emit()
    emit()
    return chunks


# --- TSV -------------------------------------------------------------------------

def _chunk_rows(doc: ParsedDoc, section: Section) -> list[ChunkDraft]:
    chunks = []
    for row in section.rows:
        state = lifecycle.row_state(row.fields, row.key)
        path = [section.title, row.key]
        header = context_header(doc, path)
        if section.description:
            header += f"\n({section.description})"
        content = render_row(row.fields)
        chunks.append(ChunkDraft(
            ordinal=0, kind="row", anchor=row.anchor, heading_path=path,
            content=content, context=header,
            markers=[m.text for m in lifecycle.find(content)],
            subject_state=state.state if state and state.state in lifecycle.SUBJECT_STATES else None,
            row_key=row.key, section=section.title, fields=dict(row.fields),
            lines=[(row.line, row.line + 1)]))
    return chunks


def _chunk_notes(doc: ParsedDoc, path: list[str], anchor: str, notes: list[Note],
                 section: str | None) -> list[ChunkDraft]:
    header = context_header(doc, path)
    target = max(64, TARGET - estimate_tokens(header))
    chunks: list[ChunkDraft] = []
    buf: list[Note] = []
    buf_t = 0

    def emit_text(text: str, lines: list[tuple[int, int]], date: str | None) -> None:
        if text.strip():
            chunks.append(ChunkDraft(
                ordinal=0, kind="note", anchor=anchor, heading_path=list(path),
                content=text.strip(), context=header,
                markers=[m.text for m in lifecycle.find(text)],
                section=section, date=date, lines=lines, asserted_at=date))

    def flush() -> None:
        nonlocal buf, buf_t
        if buf:
            emit_text("\n\n".join(n.text for n in buf), [(n.start, n.end) for n in buf],
                      max((n.date for n in buf if n.date), default=None))
        buf, buf_t = [], 0

    for note in notes:
        t = estimate_tokens(note.text)
        if note.date:
            flush()
            for piece in _split_note(note.text, target):
                emit_text(piece, [(note.start, note.end)], note.date)
            continue
        if buf and buf_t + t > target:
            flush()
        if t > target:
            for piece in _split_note(note.text, target):
                emit_text(piece, [(note.start, note.end)], None)
            continue
        buf.append(note)
        buf_t += t
    flush()
    return chunks


def _split_note(text: str, budget: int) -> list[str]:
    """Split a long finding at its own ALL-CAPS lead-ins, else on lines.

    Every piece after the first repeats the finding's first line, so a piece
    retrieved alone still says which dated finding it belongs to.
    """
    if estimate_tokens(text) <= budget:
        return [text]
    lines = text.splitlines()
    title = lines[0][:140]
    title_t = estimate_tokens(title)
    pieces: list[list[str]] = [[]]
    cur_t = 0
    for i, line in enumerate(lines):
        t = estimate_tokens(line)
        lead = i > 0 and _CAPS_LEAD.match(line) and cur_t > budget // 3
        if pieces[-1] and (cur_t + t > budget or lead):
            pieces.append([title + " …"])
            cur_t = title_t
        pieces[-1].append(line)
        cur_t += t
    return ["\n".join(p) for p in pieces if p]
