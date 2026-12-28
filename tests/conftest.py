"""Test fixtures.

Two kinds of test:

* pure ones (parsers, chunker, lifecycle, literals, fusion, validator) need
  nothing and always run;
* ``@pytest.mark.db`` ones need a Postgres with pgvector and pg_trgm, named by
  ``ZARA_TEST_DSN``. CI points it at a disposable database; on a box with no
  Postgres, ``tools/pglite`` serves PostgreSQL 18 compiled to WebAssembly on
  127.0.0.1 -- see tools/pglite/README.md. PGlite is a single backend shared by
  every connection, so the pool is size 1 and the statement cache is off.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"


def pytest_collection_modifyitems(config, items):
    if os.environ.get("ZARA_TEST_DSN"):
        return
    skip = pytest.mark.skip(reason="ZARA_TEST_DSN not set")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES
