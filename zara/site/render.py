"""Render the static wiki.

Static on purpose: the wiki must still read when Postgres is down, because
Postgres being down is exactly when you need the page about Postgres. Only
search and ask go dark in an outage; every page stays up.

Rendered from the SAME parse the index used (zara.corpus.markdown), so heading
ids are the chunk anchors a search result links to, the lifecycle badge on a
page is the value the ranker used, and a generated Atlas page is a first-class
page rather than markdown dropped into someone else's build.

The build is written to a fresh directory and swapped in by renaming a
symlink -- atomic, so a reader never sees half a site.
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
from collections import defaultdict
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path, PurePosixPath

import asyncpg
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown_it.renderer import RendererHTML
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import TextLexer, get_lexer_by_name

from zara.config import Config
from zara.corpus.markdown import md_parser, parse_markdown, resolve_link
from zara.corpus.source import GitSource
from zara.corpus.tsv import parse_tsv
from zara.site.paths import atlas_url, chunk_url, doc_url, entity_slug
from zara.util import iso, slugify

KEEP_BUILDS = 3
_COMMENT = re.compile(r"<!--.*?-->", re.S)
STATE_LABEL = {
    "retired": "retired", "never-built": "never built", "resolved": "resolved",
    "planned": "planned", "built-not-deployed": "built, not deployed",
    "disarmed": "disarmed", "stopped": "stopped",
}


def _env() -> Environment:
    root = resources.files("zara.site") / "templates"
    env = Environment(loader=FileSystemLoader(str(root)), autoescape=select_autoescape(["html"]),
                      trim_blocks=True, lstrip_blocks=True)
    env.globals["state_label"] = STATE_LABEL
    env.globals["doc_url"] = doc_url
    env.filters["atlas"] = lambda e: atlas_url(e["kind"], e["key"])
    return env


class _Links:
    """Rewrite a document's links: other documents → their wiki page; other repo
    files → Gitea at the indexed commit; anchors kept."""

    def __init__(self, source_id: str, path: str, known: set[str], web_url: str | None, sha: str):
        self.source_id, self.path, self.known, self.web, self.sha = source_id, path, known, web_url, sha

    def __call__(self, href: str) -> str:
        target, anchor = resolve_link(self.path, href)
        if target is None:
            return href
        suffix = f"#{anchor}" if anchor else ""
        if target in self.known:
            return doc_url(self.source_id, target) + suffix
        if self.web:
            return f"{self.web}/src/commit/{self.sha}/{target}{suffix}"
        return href


def render_markdown(text: str, anchors: list[str], links: _Links) -> str:
    """Markdown → HTML with the parser's own heading ids, rewritten links,
    highlighted code, and raw HTML escaped (comments dropped)."""
    md = md_parser()
    md.options["html"] = False
    tokens = md.parse(_COMMENT.sub("", text))
    ids = iter(anchors)
    formatter = HtmlFormatter(nowrap=True)
    for i, t in enumerate(tokens):
        if t.type == "heading_open":
            anchor = next(ids, None)
            if anchor:
                t.attrSet("id", anchor)
        elif t.type == "inline" and t.children:
            for c in t.children:
                if c.type == "link_open":
                    c.attrSet("href", links(str(c.attrs.get("href", ""))))

    class R(RendererHTML):
        def fence(self, tokens, idx, options, env):
            tok = tokens[idx]
            lang = (tok.info or "").strip().split()[0] if tok.info else ""
            try:
                lexer = get_lexer_by_name(lang) if lang else TextLexer()
            except Exception:  # noqa: BLE001
                lexer = TextLexer()
            body = highlight(tok.content, lexer, formatter)
            return f'<pre class="code"><code class="hl">{body}</code></pre>\n'

        def table_open(self, tokens, idx, options, env):
            return '<div class="table-wrap"><table>\n'

        def table_close(self, tokens, idx, options, env):
            return "</table></div>\n"

        def heading_open(self, tokens, idx, options, env):
            tok = tokens[idx]
            anchor = tok.attrGet("id")
            link = f'<a class="anchor" href="#{anchor}" aria-label="link to this section">#</a>' if anchor else ""
            return f"<{tok.tag}{self.renderAttrs(tok)}>{link}"

    return R().render(tokens, md.options, {})


class SiteBuilder:
    def __init__(self, cfg: Config, pool: asyncpg.Pool, gits: dict[str, GitSource]) -> None:
        self.cfg, self.pool, self.gits = cfg, pool, gits
        self.env = _env()

    async def build(self, root: Path | None = None) -> dict:
        root = root or self.cfg.site_dir
        builds = root / "builds"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = builds / stamp
        out.mkdir(parents=True, exist_ok=True)
        try:
            stats = await self._build(out)
        except Exception:
            shutil.rmtree(out, ignore_errors=True)
            raise
        _swap(root, out)
        _prune(builds, KEEP_BUILDS)
        stats["build"] = stamp
        return stats

    # --- data --------------------------------------------------------------------

    async def _load(self) -> dict:
        async with self.pool.acquire() as c:
            docs = [dict(r) for r in await c.fetch(
                """SELECT d.*, s.web_url, s.watermark_sha
                   FROM zara.doc d JOIN zara.source s ON s.id = d.source_id
                   WHERE d.deleted_at IS NULL ORDER BY d.path""")]
            entities = [dict(r) for r in await c.fetch(
                "SELECT * FROM zara.entity ORDER BY kind, key")]
            edges = [dict(r) for r in await c.fetch(
                """SELECT e.src, e.dst, e.rel, e.weight FROM zara.edge e""")]
            mentions = [dict(r) for r in await c.fetch(
                """SELECT m.entity_id, m.count, m.extractor, c.id AS chunk_id, c.anchor, c.heading,
                          c.kind, c.asserted_at, left(c.content, 400) AS excerpt,
                          d.path, d.title, d.source_id, d.id AS doc_id
                   FROM zara.mention m JOIN zara.chunk c ON c.id = m.chunk_id
                   JOIN zara.doc d ON d.id = c.doc_id WHERE d.deleted_at IS NULL""")]
            rows = [dict(r) for r in await c.fetch(
                """SELECT c.id, c.doc_id, c.section, c.row_key, c.anchor, c.subject_state, c.asserted_at
                   FROM zara.chunk c WHERE c.kind = 'row'""")]
            stats = {r["key"]: r["value"] for r in await c.fetch("SELECT key, value FROM zara.corpus_stat")}
            space = await c.fetchval("SELECT key FROM ledger.embed_space WHERE state='active'")
            sources = [dict(r) for r in await c.fetch("SELECT * FROM zara.source ORDER BY id")]
        return {"docs": docs, "entities": entities, "edges": edges, "mentions": mentions,
                "rows": rows, "stats": stats, "space": space, "sources": sources}

    async def _build(self, out: Path) -> dict:
        data = await self._load()
        docs, entities = data["docs"], data["entities"]
        by_id = {e["id"]: e for e in entities}
        doc_entity = {e["key"]: e for e in entities if e["kind"] == "doc"}
        known = defaultdict(set)
        for d in docs:
            known[d["source_id"]].add(d["path"])

        # Which entities earn an Atlas page: registry entities, and anything
        # else named in at least three documents (ADR 0001) -- more pages than
        # that would out-number the sources.
        registry_kinds = {"guest", "route", "tool", "mount", "iface", "config", "database",
                          "reserved", "access", "service"}
        atlas = [e for e in entities if e["kind"] != "doc" and (
            e["kind"] in registry_kinds or e["mention_docs"] >= 3)]
        atlas_ids = {e["id"] for e in atlas}

        mentions_by_entity = defaultdict(list)
        entities_by_doc = defaultdict(lambda: defaultdict(int))
        for m in data["mentions"]:
            mentions_by_entity[m["entity_id"]].append(m)
            entities_by_doc[m["doc_id"]][m["entity_id"]] += m["count"]
        edges_by = defaultdict(list)
        for e in data["edges"]:
            edges_by[e["src"]].append(("out", e))
            edges_by[e["dst"]].append(("in", e))
        referenced_by = defaultdict(list)
        links_out = defaultdict(list)
        for e in data["edges"]:
            if e["rel"] == "links_to":
                s, d = by_id.get(e["src"]), by_id.get(e["dst"])
                if s and d:
                    referenced_by[d["key"]].append(s)
                    links_out[s["key"]].append(d)

        nav = _nav(docs)
        common = {"site_title": self.cfg.site_title, "nav": nav, "built_at": iso(),
                  "sources": data["sources"]}

        # --- document pages --------------------------------------------------------
        texts: dict[tuple[str, str], str] = {}
        for sid, git in self.gits.items():
            sdocs = [d for d in docs if d["source_id"] == sid]
            sha = next((d["indexed_sha"] for d in sdocs if d["indexed_sha"]), None)
            if not sha:
                continue
            by_sha = defaultdict(list)
            for d in sdocs:
                by_sha[d["indexed_sha"]].append(d["path"])
            for s, paths in by_sha.items():
                got = await asyncio.to_thread(git.read_many, s, paths)
                for p, t in got.items():
                    texts[(sid, p)] = t

        rows_by_doc = defaultdict(dict)
        for r in data["rows"]:
            rows_by_doc[r["doc_id"]][r["anchor"]] = r
        entity_by_row = {}
        for e in entities:
            if e["chunk_id"]:
                entity_by_row[str(e["chunk_id"])] = e

        n_pages = 0
        for d in docs:
            text = texts.get((d["source_id"], d["path"]))
            if text is None:
                continue
            links = _Links(d["source_id"], d["path"], known[d["source_id"]], d["web_url"], d["indexed_sha"])
            mentioned = sorted(
                ((by_id[eid], n) for eid, n in entities_by_doc[d["id"]].items()
                 if eid in by_id and eid in atlas_ids),
                key=lambda en: (-(en[0]["pagerank"] or 0), en[0]["key"]))[:24]
            ctx = dict(common, doc=d, url=doc_url(d["source_id"], d["path"]),
                       mentioned=mentioned, referenced_by=referenced_by.get(d["path"], []),
                       links_out=links_out.get(d["path"], []),
                       gitea=f"{d['web_url']}/src/commit/{d['indexed_sha']}/{d['path']}" if d["web_url"] else None)
            if d["kind"] == "markdown":
                parsed = parse_markdown(d["path"], text)
                body = render_markdown(text, parsed.anchors, links)
                toc = [(s.level, s.title, s.anchor) for s in parsed.sections if s.level in (2, 3)]
                page = self.env.get_template("doc.html").render(ctx, body=body, toc=toc)
            else:
                parsed = parse_tsv(d["path"], text)
                tables = []
                for sec in parsed.sections:
                    if sec.kind != "tsv-table":
                        continue
                    trs = []
                    for row in sec.rows:
                        meta = rows_by_doc[d["id"]].get(row.anchor, {})
                        ent = entity_by_row.get(str(meta.get("id"))) if meta else None
                        trs.append({"anchor": row.anchor, "fields": row.fields,
                                    "state": meta.get("subject_state"),
                                    "atlas": atlas_url(ent["kind"], ent["key"]) if ent and ent["id"] in atlas_ids else None})
                    tables.append({"title": sec.title, "anchor": sec.anchor, "description": sec.description,
                                   "header": sec.header, "rows": trs,
                                   "notes": [n.text for n in sec.notes]})
                notes = next((s.notes for s in parsed.sections if s.kind == "tsv-notes"), [])
                toc = [(2, t["title"], t["anchor"]) for t in tables]
                page = self.env.get_template("tsv.html").render(ctx, tables=tables, notes=notes, toc=toc)
            _write(out, doc_url(d["source_id"], d["path"]), page)
            n_pages += 1

        # --- Atlas --------------------------------------------------------------------
        kinds = defaultdict(list)
        for e in atlas:
            kinds[e["kind"]].append(e)
        for kind, ents in kinds.items():
            ents.sort(key=lambda e: e["key"])
            _write(out, f"/atlas/{kind}/", self.env.get_template("atlas_kind.html").render(
                common, kind=kind, entities=ents, atlas_ids=atlas_ids))
        _write(out, "/atlas/", self.env.get_template("atlas_index.html").render(
            common, kinds=sorted(kinds.items(), key=lambda kv: kv[0]),
            top=sorted(atlas, key=lambda e: -(e["pagerank"] or 0))[:30]))

        docs_by_id = {d["id"]: d for d in docs}
        for e in atlas:
            ms = mentions_by_entity.get(e["id"], [])
            by_doc = defaultdict(list)
            for m in ms:
                by_doc[(m["source_id"], m["path"], m["title"])].append(m)
            mentioned_in = sorted(
                ({"url": doc_url(sid, p), "title": t, "path": p,
                  "sections": [{"url": chunk_url(sid, p, m["anchor"]), "heading": m["heading"] or t,
                                "excerpt": m["excerpt"]} for m in sorted(v, key=lambda m: -m["count"])[:4]]}
                 for (sid, p, t), v in by_doc.items()),
                key=lambda x: -len(x["sections"]))
            related = []
            for direction, ed in edges_by.get(e["id"], []):
                other = by_id.get(ed["dst"] if direction == "out" else ed["src"])
                if other is None or other["id"] == e["id"]:
                    continue
                related.append({"rel": ed["rel"], "direction": direction, "entity": other,
                                "url": (doc_url(docs_by_id[other["doc_id"]]["source_id"], other["key"])
                                        if other["kind"] == "doc" and other["doc_id"] in docs_by_id
                                        else atlas_url(other["kind"], other["key"]) if other["id"] in atlas_ids else None)})
            related.sort(key=lambda r: (r["rel"] == "co_mentioned", r["rel"], r["entity"]["key"]))
            timeline = sorted(
                ({"date": str(m["asserted_at"]), "url": chunk_url(m["source_id"], m["path"], m["anchor"]),
                  "text": _first_sentence(m["excerpt"]), "where": m["title"]}
                 for m in ms if m["asserted_at"] and m["kind"] in ("note", "row")),
                key=lambda t: t["date"], reverse=True)[:25]
            members = [x for x in entities if x["service_id"] == e["id"]] if e["kind"] == "service" else []
            defining = None
            if e["chunk_id"] and e["doc_id"] in docs_by_id:
                dd = docs_by_id[e["doc_id"]]
                anchor = next((r["anchor"] for r in data["rows"] if str(r["id"]) == str(e["chunk_id"])), None)
                defining = {"url": chunk_url(dd["source_id"], dd["path"], anchor), "path": dd["path"]}
            _write(out, atlas_url(e["kind"], e["key"]), self.env.get_template("entity.html").render(
                common, e=e, facts={k: v for k, v in (e["attrs"] or {}).items() if v and v != "-"},
                mentioned_in=mentioned_in, related=related[:60], timeline=timeline,
                members=members, defining=defining, atlas_ids=atlas_ids,
                service=by_id.get(e["service_id"]) if e["service_id"] else None))

        # --- the graph, the crawl surfaces, search and ask ------------------------------
        graph = _graph_json(entities, data["edges"], atlas_ids, docs_by_id)
        (out / "graph.json").write_text(json.dumps(graph))
        (out / "search-index.json").write_text(json.dumps(
            [{"t": d["title"], "p": d["path"], "u": doc_url(d["source_id"], d["path"]),
              "s": d["subject_state"], "d": (d["description"] or "")[:200]} for d in docs]
            + [{"t": e["name"], "p": f"{e['kind']}:{e['key']}", "u": atlas_url(e["kind"], e["key"]),
                "s": e["state"] or "live", "d": ""} for e in atlas]))
        _write(out, "/graph/", self.env.get_template("graph.html").render(common))
        _write(out, "/search/", self.env.get_template("search.html").render(common))
        _write(out, "/ask/", self.env.get_template("ask.html").render(common))
        home_docs = sorted(docs, key=lambda d: d["last_commit_at"] or datetime.min.replace(tzinfo=timezone.utc),
                           reverse=True)
        _write(out, "/", self.env.get_template("home.html").render(
            common, recent=home_docs[:12], catalogue=[d for d in docs if d["description"]],
            stats=data["stats"], space=data["space"], n_docs=len(docs), n_atlas=len(atlas),
            kinds=sorted(((k, len(v)) for k, v in kinds.items()), key=lambda kv: -kv[1])))
        (out / "llms.txt").write_text(_llms_txt(self.cfg, docs, kinds))
        (out / "sitemap.xml").write_text(_sitemap(self.cfg, docs, atlas))
        (out / "healthz").mkdir(exist_ok=True)
        (out / "healthz" / "build.json").write_text(json.dumps({
            "built_at": iso(), "docs": len(docs), "atlas": len(atlas),
            "sources": [{"id": s["id"], "watermark": s["watermark_sha"]} for s in data["sources"]]}))
        static = resources.files("zara.site") / "static"
        shutil.copytree(str(static), out / "_static", dirs_exist_ok=True)
        return {"doc_pages": n_pages, "atlas_pages": len(atlas), "graph_nodes": len(graph["nodes"])}


# --- helpers ---------------------------------------------------------------------------

def _write(out: Path, url: str, page: str) -> None:
    rel = url.strip("/")
    target = out / rel / "index.html" if rel else out / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(page)


def _swap(root: Path, build: Path) -> None:
    """Atomically point ``current`` at the new build: a symlink renamed over the old one."""
    tmp = root / ".current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    os.symlink(os.path.relpath(build, root), tmp)
    os.replace(tmp, root / "current")


def _prune(builds: Path, keep: int) -> None:
    olds = sorted([p for p in builds.iterdir() if p.is_dir()], key=lambda p: p.name)
    for p in olds[:-keep]:
        shutil.rmtree(p, ignore_errors=True)


def _nav(docs: list[dict]) -> list[dict]:
    """The sidebar: documents grouped by directory, the doc title as the label."""
    groups: dict[str, list] = defaultdict(list)
    for d in docs:
        parent = str(PurePosixPath(d["path"]).parent)
        top = "/" if parent == "." else parent.split("/")[0] + ("/" + parent.split("/")[1]
                                                                   if parent.startswith("lab/host") and len(parent.split("/")) > 2 else "")
        groups[top].append({"title": d["title"], "url": doc_url(d["source_id"], d["path"]),
                            "state": d["subject_state"], "path": d["path"]})
    order = sorted(groups.items(), key=lambda kv: (kv[0] != "/", kv[0] != "docs", kv[0]))
    return [{"group": g if g != "/" else "top level", "items": sorted(v, key=lambda i: i["title"].lower())}
            for g, v in order]


def _first_sentence(text: str) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    m = re.match(r"(.{20,220}?[.!?])(\s|$)", t)
    return m.group(1) if m else t[:220]


def _graph_json(entities, edges, atlas_ids, docs_by_id) -> dict:
    keep = {e["id"] for e in entities if e["id"] in atlas_ids or e["kind"] == "doc"}
    nodes = []
    for e in entities:
        if e["id"] not in keep:
            continue
        url = (doc_url(docs_by_id[e["doc_id"]]["source_id"], e["key"])
               if e["kind"] == "doc" and e["doc_id"] in docs_by_id else atlas_url(e["kind"], e["key"]))
        nodes.append({"data": {"id": str(e["id"]), "label": e["name"] if e["kind"] != "doc" else e["name"][:40],
                               "kind": e["kind"], "state": e["state"] or "live", "url": url,
                               "pr": round(float(e["pagerank"] or 0), 6)}})
    links = [{"data": {"id": f"{e['src']}-{e['dst']}-{e['rel']}", "source": str(e["src"]),
                       "target": str(e["dst"]), "rel": e["rel"], "w": e["weight"]}}
             for e in edges if e["src"] in keep and e["dst"] in keep]
    return {"nodes": nodes, "edges": links}


def _llms_txt(cfg: Config, docs: list[dict], kinds: dict) -> str:
    base = cfg.site_base_url.rstrip("/")
    lines = [f"# {cfg.site_title}", "",
             "> A home lab's documentation, indexed. Every page is static; /api/search and "
             "/api/crawl serve machines. Retired and superseded material is kept on purpose "
             "and labelled -- check a page's status badge before acting on it.", "",
             "## Documents", ""]
    for d in docs:
        desc = (d["description"] or "").replace("\n", " ")
        state = f" [{d['subject_state']}]" if d["subject_state"] != "live" else ""
        lines.append(f"- [{d['title']}]({base}{doc_url(d['source_id'], d['path'])}){state}"
                     + (f": {desc[:240]}" if desc else ""))
    lines += ["", "## Atlas", ""]
    for kind in sorted(kinds):
        lines.append(f"- [{kind}]({base}/atlas/{kind}/): {len(kinds[kind])} entities")
    lines += ["", "## Machine surfaces", "",
              f"- [graph.json]({base}/graph.json): typed entity graph",
              f"- [/api/crawl]({base}/api/crawl): documents in PageRank order with content hashes",
              f"- [/api/search?q=]({base}/api/search?q=postgres): hybrid search with per-result reasons"]
    return "\n".join(lines) + "\n"


def _sitemap(cfg: Config, docs: list[dict], atlas: list[dict]) -> str:
    base = cfg.site_base_url.rstrip("/")
    urls = [f"{base}/"] + [f"{base}{doc_url(d['source_id'], d['path'])}" for d in docs] + \
           [f"{base}{atlas_url(e['kind'], e['key'])}" for e in atlas]
    body = "\n".join(f"  <url><loc>{html.escape(u)}</loc></url>" for u in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + body + "\n</urlset>\n")
