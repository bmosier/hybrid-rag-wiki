"""The whole pipeline against a real Postgres: ingest a fixture repo, rebuild
the graph, search, build the site, re-ingest, tombstone.

Needs ZARA_TEST_DSN (pgvector + pg_trgm available) -- see tests/conftest.py.
The database is wiped at the start: point it at something disposable.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from zara.config import Config, Profile, SpaceConfig
from zara.corpus.source import SourceConfig

pytestmark = pytest.mark.db
FIXTURE = Path(__file__).parent / "fixtures" / "corpus"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def _row(*cells: str) -> str:
    return "\t".join(cells)


# Written from Python rather than trusted from the fixture file on disk: a TSV
# whose tabs became spaces in an editor parses as one column, silently.
REGISTRY = "\n".join([
    "# demo-corpus resource registry -- single source of truth for WHAT EXISTS AND WHERE.",
    "# Tab-separated. Lines starting with # are comments.",
    "# (2026-08-13: vg0/data measured at 5.69% used.)",
    "# (2026-09-07: vg0/data re-measured at 7.34% used -- the figure above is stale.",
    "#  FOUND: LXC 201 had grown its database volume.)",
    "",
    "## SECTION guests -- every container and VM in the registry",
    _row("id", "kind", "state", "name", "addr", "ports", "res", "role", "doc"),
    _row("101", "lxc", "run", "functions", "192.0.2.10", "4222,8222,8080,7077", "2c/4G/16G",
         "NATS JetStream + Hatchet + worker/bridge/ingress", "lab/hatchet/README.md"),
    _row("201", "lxc", "run", "postgresql", "192.0.2.20", "5432,80", "4c/4G/118G",
         "PostgreSQL 18 + Adminer", "docs/postgres.md"),
    _row("301", "lxc", "stop", "legacy-worker", "198.51.100.10", "-", "4c/8G/32G",
         "RETIRED 2026-08-19. NEUTRALISED: onboot=0", "docs/legacy-worker.md"),
    _row("401", "-", "NEVER BUILT", "fileshare", "192.0.2.30", "-", "-",
         "DESIGNED, WIRED, NEVER PROVISIONED", "-"),
    "",
    "## SECTION routes -- reverse proxy site blocks",
    _row("host", "backend", "note"),
    _row("workflows.example.internal", "192.0.2.10:8080", "Hatchet dashboard"),
    _row("postgres.example.internal", "192.0.2.20:80", "/ redirects to /adminer/"),
    _row("archiver.example.internal", "198.51.100.10:8989", "RETIRED 2026-08-19 -- backend is a stopped, neutralised LXC. Serves 502"),
    _row("fileshare.example.internal", "192.0.2.30:80", "ORPHANED -- serves 502"),
    "",
    "## SECTION storage -- host volumes",
    _row("mount", "device", "size", "note"),
    _row("vg0/data", "LVM thin pool", "1.0T", "7.34% used (2026-09-07); every guest disk"),
    "",
    "## SECTION postgres -- databases on LXC 201",
    _row("db", "owner", "consumer"),
    _row("hatchet", "hatchet", "functions LXC 101, from 192.0.2.10; ALSO the message broker"),
    _row("fileshare", "fileshare", "ORPHANED, 7.7MB. pg_hba authorizes 192.0.2.30"),
    "",
])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "corpus"
    shutil.copytree(FIXTURE, r)
    (r / "docs" / "registry.tsv").write_text(REGISTRY)
    _git(r, "init", "-q", "-b", "main")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "fixture")
    return r


@pytest.fixture
async def rt(tmp_path: Path, repo: Path):
    from zara.db import migrate
    from zara.runtime import Runtime
    cfg = Config(
        database_dsn_env="ZARA_TEST_DSN", pool_max=1, data_dir=tmp_path / "var",
        sources=[SourceConfig(id="demo", uri=str(repo), ref="main", catalogue="CLAUDE.md",
                              registry="docs/registry.tsv")],
        spaces=[SpaceConfig(id="hash-256", provider="hash", dims=256)], default_space="hash-256",
        profiles={"default": Profile()})
    r = Runtime(cfg, name="test", pool_max=1,
                statement_cache_size=int(os.environ.get("ZARA_STATEMENT_CACHE_SIZE", "100")))
    await r.start(check_schema=False)
    async with r.pool.acquire() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS zara CASCADE; DROP SCHEMA IF EXISTS ledger CASCADE;")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        await migrate.migrate(conn)
    yield r
    await r.close()


async def test_pipeline(rt, repo: Path):
    from zara import ops
    from zara.search.engine import SearchEngine

    out = await ops.ingest_all(rt, "demo")
    stats = out["stats"]
    assert stats["docs_indexed"] == 5 and stats["docs_failed"] == 0
    assert stats["graph"]["services"] == 4
    assert (rt.cfg.site_dir / "current" / "index.html").exists()
    assert (rt.cfg.site_dir / "current" / "atlas" / "guest" / "201" / "index.html").exists()
    assert (rt.cfg.site_dir / "current" / "llms.txt").read_text().count("docs/postgres") >= 1

    async with rt.pool.acquire() as conn:
        states = {r["path"]: r["subject_state"] for r in await conn.fetch("SELECT path, subject_state FROM zara.doc")}
        n_chunks = await conn.fetchval("SELECT count(*) FROM zara.chunk")
        # Card chunks carry the document's outline, so they legitimately change
        # when a section is added; every other chunk must keep its id.
        ids_before = {r["id"] for r in await conn.fetch("SELECT id FROM zara.chunk WHERE kind <> 'card'")}
    assert states["docs/legacy-worker.md"] == "retired"      # from the catalogue
    assert states["docs/postgres.md"] == "live"              # registry rows never set a doc's state

    emb = await ops.embed_backlog(rt)
    assert emb["hash-256"]["embedded"] == n_chunks

    eng = SearchEngine(rt.cfg, rt.pool, rt.embedders())

    # "postgres" is a route label (postgres.example.internal) AND the name of the
    # default database; the card must be the service on LXC 201.
    # Use k=10 here because HashEmbedder is token-hashed (non-semantic), so
    # "postgresql" in row 201 relies on entity expansion rather than dense sim.
    res = await eng.search("where does postgres live", k=10)
    assert res.card is not None and res.card.name == "postgresql"
    assert {m["kind"] for m in res.card.members} >= {"guest", "route"}
    assert any(r.path == "docs/registry.tsv" and r.row_key == "201" for r in res.results), [
        (r.path, r.row_key, r.score) for r in res.results
    ]

    # An address literal finds the row by equality; naming a never-built
    # thing is a question about it, so it is shown inline -- badged.
    res = await eng.search("what is at 192.0.2.30", k=5)
    hits = [r for r in res.results + res.history if r.row_key == "401"]
    assert hits and hits[0].subject_state == "never-built"
    assert res.intent["history_shown_inline"]

    # Naming the retired thing promotes it into the results WITH its badge,
    # and the card says what it is.
    res = await eng.search("how do I reach archiver", k=5)
    hits = [r for r in res.results + res.history if r.row_key == "archiver.example.internal"]
    assert hits and hits[0].subject_state == "retired"
    assert res.card is not None and res.card.state == "retired"

    # Not naming it: retired material stays in the history tier.
    res = await eng.search("which routes serve a 502 error page", k=5)
    assert all(r.subject_state not in ("retired", "never-built") for r in res.results)
    assert any(r.row_key in ("archiver.example.internal", "fileshare.example.internal") for r in res.history)

    res = await eng.search("hatchet encryption keysets config volume", k=5)
    assert any(r.path == "lab/hatchet/README.md" for r in res.results), [
        (r.path, r.row_key, r.score) for r in res.results
    ]

    # Re-ingest with no change: a no-op. Then change one file: unchanged chunks keep their ids.
    assert (await ops.ingest_all(rt, "demo"))["plan"]["noop"]
    p = repo / "docs" / "postgres.md"
    p.write_text(p.read_text() + "\n## Backups\n\nNo scheduled pg_dump runs on this host yet.\n")
    _git(repo, "commit", "-qam", "backups section")
    out = await ops.ingest_all(rt, "demo")
    assert out["plan"]["n_index"] == 1
    async with rt.pool.acquire() as conn:
        ids_after = {r["id"] for r in await conn.fetch("SELECT id FROM zara.chunk WHERE kind <> 'card'")}
    assert ids_before <= ids_after and len(ids_after - ids_before) >= 1

    # Deleting one of five files is 20 % of the corpus: the guard refuses above the 3-file floor.
    _git(repo, "rm", "-q", "docs/legacy-worker.md")
    _git(repo, "commit", "-qm", "drop the legacy worker doc")
    # one of five is over 10 % but under the 3-file floor, so it is allowed
    out = await ops.ingest_all(rt, "demo")
    async with rt.pool.acquire() as conn:
        gone = await conn.fetchval("SELECT deleted_at IS NOT NULL FROM zara.doc WHERE path='docs/legacy-worker.md'")
    assert gone
