"""Numbered SQL migrations, ~60 lines instead of a framework (ADR 0001).

* ``ledger.schema_migrations`` records each file's sha256; a file that was
  edited after it ran is REFUSED, because the database would silently differ
  from what a fresh one built from the same repo would be.
* ``pg_advisory_lock`` so two processes starting together cannot both migrate.
* One transaction per file.
* Run as a deploy step (``zara db migrate``). Worker and API refuse to start
  while the schema is behind -- `check()`.
"""

from __future__ import annotations

import hashlib
from importlib import resources

import asyncpg

LOCK_KEY = 0x7A617261  # "zara"


def _files() -> list[tuple[int, str, str]]:
    out = []
    root = resources.files("zara.db") / "migrations"
    for entry in sorted(root.iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".sql"):
            version = int(entry.name.split("_", 1)[0])
            out.append((version, entry.name, entry.read_text()))
    return out


async def _applied(conn: asyncpg.Connection) -> dict[int, str]:
    # Only when missing. setup-db.sql creates the schemas as postgres and gives
    # the role no CREATE on the database, and Postgres checks that privilege
    # BEFORE it honours IF NOT EXISTS -- so the unguarded form failed the first
    # real deploy with "permission denied for database zara".
    if not await conn.fetchval("SELECT to_regnamespace('ledger') IS NOT NULL"):
        await conn.execute("CREATE SCHEMA ledger")
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS ledger.schema_migrations (
          version     int PRIMARY KEY,
          name        text NOT NULL,
          sha256      text NOT NULL,
          applied_at  timestamptz NOT NULL DEFAULT now())""")
    rows = await conn.fetch("SELECT version, sha256 FROM ledger.schema_migrations")
    return {r["version"]: r["sha256"] for r in rows}


async def migrate(conn: asyncpg.Connection) -> list[str]:
    ran: list[str] = []
    await conn.execute("SELECT pg_advisory_lock($1)", LOCK_KEY)
    try:
        applied = await _applied(conn)
        for version, name, sql in _files():
            digest = hashlib.sha256(sql.encode()).hexdigest()
            if version in applied:
                if applied[version] != digest:
                    raise RuntimeError(
                        f"migration {name} was edited after it was applied "
                        f"(recorded {applied[version][:12]}, file {digest[:12]}). "
                        f"Write a new migration instead.")
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute(
                    "INSERT INTO ledger.schema_migrations (version, name, sha256) VALUES ($1,$2,$3)",
                    version, name, digest)
            ran.append(name)
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)
    return ran


async def check(conn: asyncpg.Connection) -> None:
    """Raise unless every migration in this build has been applied."""
    have = await conn.fetchval("SELECT to_regclass('ledger.schema_migrations') IS NOT NULL")
    applied = set()
    if have:
        applied = {r["version"] for r in await conn.fetch("SELECT version FROM ledger.schema_migrations")}
    missing = [name for v, name, _ in _files() if v not in applied]
    if missing:
        raise RuntimeError(f"schema is behind this build: run `zara db migrate` ({', '.join(missing)})")
