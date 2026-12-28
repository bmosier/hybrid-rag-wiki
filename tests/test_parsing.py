from zara.corpus.chunker import CAP, chunk_doc
from zara.corpus.catalogue import parse_catalogue
from zara.corpus.markdown import parse_markdown, resolve_link
from zara.corpus.tsv import parse_tsv
from zara.util import estimate_tokens, slugify


def test_github_slugs():
    assert slugify("8. The wiki") == "8-the-wiki"
    assert slugify("Tripwire 1 — write load on the shared Postgres") == "tripwire-1--write-load-on-the-shared-postgres"
    assert slugify("`KV_APP_STATE` and friends") == "kv_app_state-and-friends"


def test_markdown_sections_links_front_matter():
    text = """---
title: PostgreSQL
freshness: registry:201
verified: 2026-08-13
---

# Postgres notes

Intro paragraph linking [the dashboard](dashboard-plan.md#8-the-wiki).

## Network access

Clients connect straight to the container.

> **⚠️ The catch-all admits any role.** Add a reject line.

## Network access

Same title twice gets a -1 suffix.
"""
    d = parse_markdown("docs/postgres.md", text)
    assert d.title == "PostgreSQL"                                  # front matter wins over the H1
    assert d.front_matter["freshness"] == "registry:201"
    assert [s.anchor for s in d.sections if s.level] == ["postgres-notes", "network-access", "network-access-1"]
    assert resolve_link("docs/postgres.md", d.links[0].href) == ("docs/dashboard-plan.md", "8-the-wiki")
    assert resolve_link("lab/hatchet/README.md", "../../docs/functions-plan.md") == ("docs/functions-plan.md", None)
    assert resolve_link("x.md", "https://example.org/a") == (None, None)


def test_blockquote_travels_with_its_instruction():
    text = "# T\n\n## Section\n\nDo the thing.\n\n> ⚠️ Unless the other thing.\n"
    chunks = chunk_doc(parse_markdown("t.md", text))
    assert len(chunks) == 1 and "Do the thing" in chunks[0].content and "Unless" in chunks[0].content
    assert chunks[0].context.startswith("T (t.md)")
    assert "live" not in chunks[0].context and "retired" not in chunks[0].context  # no volatile state in the embedding input


def test_big_table_splits_into_row_groups_repeating_the_header():
    rows = "\n".join(f"| row {i} | {'value ' * 12} |" for i in range(120))
    text = f"# T\n\n## Big\n\n| a | b |\n|---|---|\n{rows}\n"
    chunks = chunk_doc(parse_markdown("t.md", text))
    assert len(chunks) > 1
    for c in chunks:
        assert c.content.startswith("| a | b |\n|---|---|")
        assert estimate_tokens(c.embed_text) <= CAP + 40


REGISTRY = """# demo registry -- single source of truth
# Tab-separated.
# (2026-09-15: CT 105 assistant BUILT AND VERIFIED LIVE -- the Virtual Agent.
#  FOUND DURING VERIFICATION: the row for 108 is wrong.)
# Live-host verification: 2026-09-20 (CT 109 end to end)

## SECTION guests -- every guest
id\tkind\tstate\tname\taddr\trole\tdoc
101\tlxc\trun\tfunctions\t192.0.2.10\tNATS + Hatchet\tdocs/functions-plan.md
301\tlxc\tstop\tlegacy-worker\t198.51.100.10\tRETIRED 2026-08-19. NEUTRALISED\tdocs/legacy-worker.md

## SECTION routes -- reverse proxy site blocks
host\tbackend\tnote
workflows.example.internal\t192.0.2.10:8080\tHatchet dashboard
archiver.example.internal\t198.51.100.10:8989\tRETIRED 2026-08-19 -- serves 502
# 192.0.2.99 left this list 2026-09-03.
"""


def test_registry_rows_and_dated_notes():
    d = parse_tsv("docs/registry.tsv", REGISTRY)
    assert d.title == "demo registry"
    notes = next(s for s in d.sections if s.kind == "tsv-notes").notes
    dated = [n for n in notes if n.date]
    assert [n.date for n in dated] == ["2026-09-15", "2026-09-20"]
    assert "FOUND DURING VERIFICATION" in dated[0].text                  # indented continuation stays with its note
    guests = next(s for s in d.sections if s.title == "guests")
    assert [r.key for r in guests.rows] == ["101", "301"] and guests.rows[0].anchor == "guests-101"
    routes = next(s for s in d.sections if s.title == "routes")
    assert routes.notes and "left this list" in routes.notes[0].text

    chunks = chunk_doc(d)
    rows = {c.row_key: c for c in chunks if c.kind == "row"}
    assert rows["301"].subject_state == "retired" and rows["101"].subject_state == "live"
    assert rows["archiver.example.internal"].subject_state == "retired"
    assert "addr: 192.0.2.10" in rows["101"].content                  # labelled fields, not tabs
    note_chunks = [c for c in chunks if c.kind == "note" and c.date]
    # the header's two findings, and the dated note under the routes table
    assert {c.asserted_at for c in note_chunks} == {"2026-09-03", "2026-09-15", "2026-09-20"}


def test_header_on_the_last_comment_line():
    text = "# blocklists -- the lists\n#\n# tier\tdomains\turl\nslow\t268k\thttps://lists.example.org/blocklist.txt\n"
    d = parse_tsv("services/dns/blocklists.tsv", text)
    table = d.sections[-1]
    assert table.header == ["tier", "domains", "url"] and table.rows[0].fields["url"] == "https://lists.example.org/blocklist.txt"


def test_catalogue_and_card():
    cat = parse_catalogue(
        "| doc | tok | when |\n|---|---|---|\n| docs/legacy-worker.md | 6.9k | **RETIRED 2026-08-19** — the design |\n",
        {"docs/legacy-worker.md"})
    assert cat["docs/legacy-worker.md"].description.startswith("**RETIRED")
    d = parse_markdown("docs/legacy-worker.md", "# Legacy Worker\n\n## Routing\n\nVia the VPN.\n")
    chunks = chunk_doc(d, card=cat["docs/legacy-worker.md"].description)
    assert chunks[0].kind == "card" and "Sections: Routing" in chunks[0].content
