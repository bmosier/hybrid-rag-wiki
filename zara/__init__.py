"""Hybrid RAG Wiki: a self-hosted knowledge platform.

The package is layered so the engine can be swapped: nothing outside
``zara.hatchet_app`` imports the Hatchet SDK, and nothing outside
``zara.events`` and ``zara.bridge`` imports NATS. The core (corpus, index,
graph, search, pages, site) is plain Python over Postgres and can be driven
from the CLI with neither running -- which is also how the tests drive it.
"""

__version__ = "0.1.0"
