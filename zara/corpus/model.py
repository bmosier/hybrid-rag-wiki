"""Plain data shapes shared by the parsers, the chunker and the renderer."""

from __future__ import annotations

from dataclasses import dataclass, field

from zara.util import estimate_tokens, sha256


@dataclass
class Link:
    href: str
    text: str
    anchor: str  # the section it appears in


@dataclass
class Block:
    kind: str   # paragraph | code | table | blockquote | list | html | hr | note
    text: str   # the source markdown, verbatim
    start: int  # first line, 0-based
    end: int    # one past the last line


@dataclass
class Row:
    """One TSV record. ``fields`` keeps the header order."""

    section: str
    key: str
    anchor: str
    fields: dict[str, str]
    line: int


@dataclass
class Note:
    """A comment block from a TSV header -- in registry.tsv, a dated finding."""

    text: str
    date: str | None
    start: int
    end: int


@dataclass
class Section:
    level: int                # 0 preamble, 1-6 heading level
    title: str
    anchor: str
    heading_path: list[str]   # outermost first, the doc title excluded
    blocks: list[Block] = field(default_factory=list)
    kind: str = "prose"       # prose | tsv-notes | tsv-table
    description: str = ""     # TSV `## SECTION name -- description`
    header: list[str] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)


@dataclass
class ParsedDoc:
    path: str
    kind: str                 # markdown | tsv
    title: str
    front_matter: dict
    sections: list[Section]
    links: list[Link]
    head: str                 # the first lines, for lifecycle inference
    text: str                 # the whole file, for rendering

    @property
    def anchors(self) -> list[str]:
        return [s.anchor for s in self.sections if s.level > 0]


@dataclass
class ChunkDraft:
    """A chunk before it has a database id."""

    ordinal: int
    kind: str                 # prose | tsv-row | tsv-note
    anchor: str
    heading_path: list[str]
    content: str
    context: str
    markers: list[str] = field(default_factory=list)
    subject_state: str | None = None   # a chunk-level override, else the doc's
    row_key: str | None = None
    section: str | None = None
    fields: dict[str, str] | None = None
    date: str | None = None            # a dated note's own date
    lines: list[tuple[int, int]] = field(default_factory=list)  # source line ranges, for git blame
    asserted_at: str | None = None     # when the statement was made (ADR 0001)

    @property
    def content_sha(self) -> str:
        return sha256(self.kind, self.content)

    @property
    def heading(self) -> str:
        """The heading path as one string -- what the tsvector weights as A."""
        return " › ".join(self.heading_path)

    @property
    def embed_text(self) -> str:
        return f"{self.context}\n\n{self.content}"

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.embed_text)
