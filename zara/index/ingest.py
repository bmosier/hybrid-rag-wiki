"""Source → documents → chunks, one transaction per document.

The shape the Hatchet ``ingest`` workflow drives (zara/hatchet_app) and the
CLI drives without Hatchet (``zara ingest``) -- the same functions, so the
engine is never the only way to rebuild the index.

Idempotent by construction, because Hatchet retries and a retry must be a
no-op rather than a duplicate:

* chunk ids are derived (``uuid5(source ‖ path ‖ content_sha ‖ n)``), so the
  same file always produces the same rows;
* the chunk diff is DELETE-the-rest + INSERT … ON CONFLICT (id) DO UPDATE,
  touching only rows whose position or context actually moved;
* the watermark only moves forward, by compare-and-set, in `finalize`.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

import asyncpg

from zara import literals
from zara.corpus import lifecycle
from zara.corpus.catalogue import CatalogueEntry, parse_catalogue
from zara.corpus.chunker import chunk_doc
from zara.corpus.markdown import parse_markdown
from zara.corpus.model import ChunkDraft, ParsedDoc
from zara.corpus.source import GitSource, Matcher, SourceConfig
from zara.corpus.tsv import parse_tsv
from zara.index.staleness import resolve as resolve_doc_state
from zara.util import sha256

log = logging.getLogger("zara.ingest")

CHUNK_NS = uuid.UUID("5b8e0f5e-7a61-4c0e-9d3a-7a6172617468")  # "zarath"
TOMBSTONE_GUARD = 0.10


class TombstoneGuard(RuntimeError):
    """A run tried to tombstone more of the corpus than any real commit does."""


@dataclass
class Plan:
    source_id: str
    head: str
    from_sha: str | None
    full: bool
    index: list[str]
    tombstone: list[str]


@dataclass
class Stats:
    docs_indexed: int = 0
    docs_unchanged: int = 0
    docs_tombstoned: int = 0
    docs_failed: int = 0
    chunks_written: int = 0
    chunks_deleted: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, other: "Stats") -> None:
        for f in ("docs_indexed", "docs_unchanged", "docs_tombstoned", "docs_failed",
                  "chunks_written", "chunks_deleted"):
            setattr(self, f, getattr(self, f) + getattr(other, f))
        self.errors.extend(other.errors)

    def as_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "errors"}
        d["errors"] = self.errors[:20]
        return d


def chunk_ids(source_id: str, path: str, drafts: list[ChunkDraft]) -> list[uuid.UUID]:
    seen: Counter[str] = Counter()
    out = []
    for c in drafts:
        sha = c.content_sha
        out.append(uuid.uuid5(CHUNK_NS, f"{source_id}\x1f{path}\x1f{sha}\x1f{seen[sha]}"))
        seen[sha] += 1
    return out


def parse_file(path: str, text: str) -> ParsedDoc:
    return parse_tsv(path, text) if path.endswith(".tsv") else parse_markdown(path, text)


# --- planning ----------------------------------------------------------------------

async def ensure_source(conn: asyncpg.Connection, cfg: SourceConfig) -> None:
    await conn.execute(
        """INSERT INTO zara.source (id, uri, ref, web_url) VALUES ($1,$2,$3,$4)
           ON CONFLICT (id) DO UPDATE SET uri=EXCLUDED.uri, ref=EXCLUDED.ref,
             web_url=EXCLUDED.web_url, updated_at=now()""",
        cfg.id, cfg.uri, cfg.ref, cfg.web_url)


async def paths_for(conn: asyncpg.Connection, git: GitSource, head: str, from_sha: str | None,
                    full: bool) -> tuple[list[str], list[str]]:
    """The (index, tombstone) path lists for a planned run -- recomputable from
    the shas alone, so a Hatchet step never has to pass a file list around."""
    cfg = git.cfg
    files = [f.path for f in await asyncio.to_thread(git.files, head)]
    live = {r["path"] for r in await conn.fetch(
        "SELECT path FROM zara.doc WHERE source_id=$1 AND deleted_at IS NULL", cfg.id)}
    if full or not from_sha:
        return sorted(files), sorted(live - set(files))
    changes = await asyncio.to_thread(git.diff, from_sha, head)
    index = {c.path for c in changes if c.status != "D"} | (set(files) - live)
    tomb = {c.path for c in changes if c.status == "D"} & live
    if cfg.catalogue and cfg.catalogue in {c.path for c in changes}:
        index |= set(files)
    return sorted(index), sorted(tomb)


async def plan(conn: asyncpg.Connection, git: GitSource, force_full: bool = False) -> Plan:
    """Fetch, then decide what to index: the git diff since the watermark, or everything.

    Reads HEAD at snapshot time rather than trusting the sha in whatever event
    triggered the run -- a queued run that finds nothing new is a cheap no-op.
    """
    cfg = git.cfg
    await ensure_source(conn, cfg)
    head = await asyncio.to_thread(git.sync)
    watermark = await conn.fetchval("SELECT watermark_sha FROM zara.source WHERE id=$1", cfg.id)
    files = [f.path for f in await asyncio.to_thread(git.files, head)]
    live = {r["path"] for r in await conn.fetch(
        "SELECT path FROM zara.doc WHERE source_id=$1 AND deleted_at IS NULL", cfg.id)}

    full = force_full or not watermark or not await asyncio.to_thread(git.has_commit, watermark)
    if full:
        index = sorted(files)
        tomb = sorted(live - set(files))
    else:
        if watermark == head:
            return Plan(cfg.id, head, watermark, False, [], [])
        changes = await asyncio.to_thread(git.diff, watermark, head)
        index = sorted({c.path for c in changes if c.status != "D"} | (set(files) - live))
        tomb = sorted({c.path for c in changes if c.status == "D"} & live)
        # The catalogue describes other documents: when it changes, every
        # document it describes has a new card.
        if cfg.catalogue and cfg.catalogue in {c.path for c in changes}:
            index = sorted(set(index) | set(files))
    return Plan(cfg.id, head, watermark, full, index, tomb)


# --- indexing ------------------------------------------------------------------------

@dataclass
class _Context:
    cfg: SourceConfig
    sha: str
    catalogue: dict[str, CatalogueEntry]
    last_commits: dict[str, tuple[str, str]]
    registry_rows: dict[str, str]
    meta: Matcher


async def _context(conn: asyncpg.Connection, git: GitSource, sha: str, paths: list[str]) -> _Context:
    cfg = git.cfg
    all_files = {f.path for f in await asyncio.to_thread(git.files, sha)}
    catalogue: dict[str, CatalogueEntry] = {}
    if cfg.catalogue and cfg.catalogue in all_files:
        text = await asyncio.to_thread(git.read, sha, cfg.catalogue)
        catalogue = parse_catalogue(text, all_files)
    last = await asyncio.to_thread(git.last_commits, sha, sorted(all_files))
    rows = {r["row_key"]: str(r["asserted_at"]) for r in await conn.fetch(
        """SELECT c.row_key, c.asserted_at FROM zara.chunk c JOIN zara.doc d ON d.id=c.doc_id
           WHERE d.source_id=$1 AND d.path=$2 AND c.kind='row' AND c.asserted_at IS NOT NULL""",
        cfg.id, cfg.registry or "")}
    return _Context(cfg, sha, catalogue, last, rows, Matcher(cfg.meta or ["-"], []))


def _subject_state(doc: ParsedDoc, entry: CatalogueEntry | None) -> tuple[str, str]:
    """Front matter, then the catalogue, then the document's own head, then live. ADR 0001."""
    fm = doc.front_matter.get("subject_state")
    if fm in lifecycle.SUBJECT_STATES:
        return fm, "front-matter"
    if entry is not None:
        m = lifecycle.state_of(entry.description, lenient=True)
        if m:
            return m.state, f"catalogue:{m.text}"
    head_lines = doc.head.splitlines()
    m = lifecycle.head_state(doc.title, head_lines)
    if m:
        return m.state, f"head:{m.text}"
    return "live", "default"


def _asserted(drafts: list[ChunkDraft], blame: list[str]) -> None:
    for c in drafts:
        if c.asserted_at or not c.lines or not blame:
            continue
        dates = [blame[i] for (a, b) in c.lines for i in range(a, min(b, len(blame))) if blame[i]]
        c.asserted_at = max(dates) if dates else None


async def index_paths(pool: asyncpg.Pool, git: GitSource, sha: str, paths: list[str]) -> Stats:
    stats = Stats()
    if not paths:
        return stats
    async with pool.acquire() as conn:
        ctx = await _context(conn, git, sha, paths)
    texts = await asyncio.to_thread(git.read_many, sha, paths)
    blobs = {f.path: f.blob for f in await asyncio.to_thread(git.files, sha)}
    for path in paths:
        if path not in texts:
            continue
        try:
            blame = await asyncio.to_thread(git.blame_dates, sha, path)
            s = await _index_one(pool, ctx, path, texts[path], blobs.get(path, ""), blame)
            stats.merge(s)
        except Exception as exc:  # noqa: BLE001 -- one bad file must not fail the run
            log.exception("indexing %s failed", path)
            stats.docs_failed += 1
            stats.errors.append(f"{path}: {exc!r}"[:300])
    return stats


async def _index_one(pool: asyncpg.Pool, ctx: _Context, path: str, text: str, blob: str,
                     blame: list[str]) -> Stats:
    stats = Stats()
    doc = parse_file(path, text)
    entry = ctx.catalogue.get(path)
    subject, basis = _subject_state(doc, entry)
    drafts = chunk_doc(doc, card=entry.description if entry else None)
    _asserted(drafts, blame)
    ids = chunk_ids(ctx.cfg.id, path, drafts)

    commit_sha, commit_at = ctx.last_commits.get(path, (None, None))
    path_changed = {p: d for p, (_, d) in ctx.last_commits.items()}
    superseded_text = bool(entry and lifecycle.mentions_superseded(entry.description))
    ds = resolve_doc_state(doc.front_matter, path_changed_at=path_changed,
                           registry_row_changed_at=ctx.registry_rows,
                           superseded_by_text=superseded_text)

    async with pool.acquire() as conn, conn.transaction():
        prev = await conn.fetchrow(
            "SELECT id, blob_sha, deleted_at FROM zara.doc WHERE source_id=$1 AND path=$2",
            ctx.cfg.id, path)
        doc_id = await conn.fetchval(
            """INSERT INTO zara.doc (source_id, path, kind, title, description, front_matter,
                 subject_state, subject_basis, freshness, verified, max_age_days,
                 doc_state, state_why, state_at, superseded_by, meta, blob_sha,
                 last_commit_sha, last_commit_at, indexed_sha, indexed_at, deleted_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,now(),$14,$15,$16,$17,$18,$19,now(),NULL)
               ON CONFLICT (source_id, path) DO UPDATE SET
                 kind=EXCLUDED.kind, title=EXCLUDED.title, description=EXCLUDED.description,
                 front_matter=EXCLUDED.front_matter, subject_state=EXCLUDED.subject_state,
                 subject_basis=EXCLUDED.subject_basis, freshness=EXCLUDED.freshness,
                 verified=EXCLUDED.verified, max_age_days=EXCLUDED.max_age_days,
                 doc_state=EXCLUDED.doc_state, state_why=EXCLUDED.state_why,
                 state_at=CASE WHEN zara.doc.doc_state IS DISTINCT FROM EXCLUDED.doc_state
                               THEN now() ELSE zara.doc.state_at END,
                 superseded_by=EXCLUDED.superseded_by, meta=EXCLUDED.meta,
                 blob_sha=EXCLUDED.blob_sha, last_commit_sha=EXCLUDED.last_commit_sha,
                 last_commit_at=EXCLUDED.last_commit_at, indexed_sha=EXCLUDED.indexed_sha,
                 indexed_at=now(), deleted_at=NULL
               RETURNING id""",
            ctx.cfg.id, path, doc.kind, doc.title, entry.description if entry else None,
            doc.front_matter, subject, basis, str(doc.front_matter.get("freshness") or "never"),
            _date(doc.front_matter.get("verified")), _int(doc.front_matter.get("max_age_days")),
            ds.state, ds.why, ds.superseded_by, ctx.meta(path), blob or sha256(text),
            commit_sha, _ts(commit_at), ctx.sha)

        deleted = await conn.execute(
            "DELETE FROM zara.chunk WHERE doc_id=$1 AND NOT (id = ANY($2::uuid[]))", doc_id, ids)
        stats.chunks_deleted += int(deleted.split()[-1])

        rows = [(cid, doc_id, c.ordinal, c.kind, c.anchor, c.heading, c.section, c.row_key,
                 c.fields, c.content, c.context, c.content_sha, sha256(c.embed_text), c.tokens,
                 c.subject_state, _date(c.asserted_at), c.markers)
                for cid, c in zip(ids, drafts)]
        await conn.executemany(
            """INSERT INTO zara.chunk (id, doc_id, ordinal, kind, anchor, heading, section, row_key,
                 fields, content, context, content_sha, embed_input_sha, tokens, subject_state,
                 asserted_at, markers)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
               ON CONFLICT (id) DO UPDATE SET
                 ordinal=EXCLUDED.ordinal, anchor=EXCLUDED.anchor, heading=EXCLUDED.heading,
                 section=EXCLUDED.section, row_key=EXCLUDED.row_key, fields=EXCLUDED.fields,
                 context=EXCLUDED.context, embed_input_sha=EXCLUDED.embed_input_sha,
                 subject_state=EXCLUDED.subject_state, asserted_at=EXCLUDED.asserted_at,
                 markers=EXCLUDED.markers, updated_at=now()
               WHERE (zara.chunk.ordinal, zara.chunk.anchor, zara.chunk.heading,
                      zara.chunk.embed_input_sha, zara.chunk.subject_state, zara.chunk.asserted_at)
                 IS DISTINCT FROM
                     (EXCLUDED.ordinal, EXCLUDED.anchor, EXCLUDED.heading,
                      EXCLUDED.embed_input_sha, EXCLUDED.subject_state, EXCLUDED.asserted_at)""",
            rows)
        stats.chunks_written += len(rows)

        await conn.execute(
            """UPDATE zara.chunk c SET lex_len = sub.n FROM (
                 SELECT c2.id, coalesce(sum(coalesce(array_length(u.positions, 1), 1)), 0)::int AS n
                 FROM zara.chunk c2, LATERAL unnest(c2.tsv) u WHERE c2.doc_id=$1 GROUP BY c2.id) sub
               WHERE c.id = sub.id AND c.lex_len IS DISTINCT FROM sub.n""", doc_id)

        await conn.execute(
            "DELETE FROM zara.chunk_literal WHERE chunk_id = ANY($1::uuid[])", ids)
        lit_rows = [(cid, lit.kind, lit.norm)
                    for cid, c in zip(ids, drafts)
                    for lit in literals.extract(c.content + "\n" + c.heading)]
        if lit_rows:
            await conn.executemany(
                """INSERT INTO zara.chunk_literal (chunk_id, kind, norm) VALUES ($1,$2,$3)
                   ON CONFLICT DO NOTHING""", lit_rows)

    if prev is not None and prev["blob_sha"] == blob and prev["deleted_at"] is None:
        stats.docs_unchanged += 1
    else:
        stats.docs_indexed += 1
    return stats


async def tombstone(pool: asyncpg.Pool, source_id: str, paths: list[str], force: bool = False) -> Stats:
    """Mark documents gone. Refuses to take more than 10 % of the corpus in one run.

    A path that left the tree is a tombstone -- the row stays as proof it
    existed, its chunks go so it stops being found. A fetch that came back
    empty or truncated would otherwise empty the wiki in one step; no real
    commit to this corpus deletes a tenth of it.
    """
    stats = Stats()
    if not paths:
        return stats
    async with pool.acquire() as conn:
        live = await conn.fetchval(
            "SELECT count(*) FROM zara.doc WHERE source_id=$1 AND deleted_at IS NULL", source_id)
        if not force and live and len(paths) > 3 and len(paths) > TOMBSTONE_GUARD * live:
            raise TombstoneGuard(
                f"refusing to tombstone {len(paths)} of {live} documents in one run "
                f"(guard {TOMBSTONE_GUARD:.0%}); if this is real, run `zara ingest --force-tombstones`")
        async with conn.transaction():
            await conn.execute(
                """DELETE FROM zara.chunk WHERE doc_id IN (
                     SELECT id FROM zara.doc WHERE source_id=$1 AND path = ANY($2::text[]))""",
                source_id, paths)
            n = await conn.execute(
                """UPDATE zara.doc SET deleted_at=now() WHERE source_id=$1
                   AND path = ANY($2::text[]) AND deleted_at IS NULL""", source_id, paths)
            stats.docs_tombstoned = int(n.split()[-1])
    return stats


async def refresh_stats(conn: asyncpg.Connection) -> None:
    """BM25's corpus statistics: document frequency per lexeme and mean lengths."""
    async with conn.transaction():
        await conn.execute("TRUNCATE zara.lexeme_df")
        await conn.execute(
            """INSERT INTO zara.lexeme_df (lexeme, df)
               SELECT word, ndoc FROM ts_stat(
                 'SELECT c.tsv FROM zara.chunk c JOIN zara.doc d ON d.id = c.doc_id
                  WHERE d.deleted_at IS NULL')""")
        await conn.execute(
            """INSERT INTO zara.corpus_stat (key, value, at)
               SELECT k, v, now() FROM (
                 SELECT 'n_chunks' AS k, count(*)::float8 AS v FROM zara.chunk
                 UNION ALL SELECT 'avg_len_row', coalesce(avg(lex_len), 1) FROM zara.chunk WHERE kind = 'row'
                 UNION ALL SELECT 'avg_len_text', coalesce(avg(lex_len), 1) FROM zara.chunk WHERE kind <> 'row'
               ) s
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, at = now()""")


async def finalize(conn: asyncpg.Connection, source_id: str, from_sha: str | None, to_sha: str) -> bool:
    """Advance the watermark by compare-and-set; refresh BM25 stats; ANALYZE.

    CAS, so two runs racing cannot move it backwards: the update applies only
    if the watermark is still what this run started from.
    """
    moved = await conn.fetchval(
        """UPDATE zara.source SET watermark_sha=$3, watermark_at=now(), updated_at=now()
           WHERE id=$1 AND watermark_sha IS NOT DISTINCT FROM $2 RETURNING true""",
        source_id, from_sha, to_sha)
    await refresh_stats(conn)
    await conn.execute("ANALYZE zara.chunk")
    await conn.execute("ANALYZE zara.chunk_literal")
    return bool(moved)


def _date(v):
    from datetime import date
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _int(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _ts(v):
    if not v:
        return None
    return datetime.fromisoformat(v)
