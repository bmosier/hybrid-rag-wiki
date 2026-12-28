# Hybrid RAG Wiki

[![CI](https://github.com/bmosier/hybrid-rag-wiki/actions/workflows/ci.yml/badge.svg)](https://github.com/bmosier/hybrid-rag-wiki/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL + pgvector](https://img.shields.io/badge/PostgreSQL-18%20%2B%20pgvector-336791?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A self-hosted **Hybrid AI Search, Knowledge Graph, and Wiki Platform** over git-hosted technical documentation: **static wiki**, **4-way hybrid retrieval**, **typed entity knowledge graph**, **generated atlas pages**, and a **pluggable local/OpenAI-compatible model layer**. Durable ingestion and evaluation run on **Hatchet** and publish events to **NATS**.

Built entirely from permissive open-source components (MIT, Apache-2.0, BSD, PostgreSQL) — zero cloud lock-in, zero telemetry, zero proprietary license keys.

---

## Architecture & 4-Way Hybrid Retrieval Pipeline

```mermaid
flowchart TB
    subgraph Ingestion["1. Corpus Ingestion & Durable Orchestration"]
        direction LR
        Git["Git Docs & Registry TSV"]
        Watch["zara watch (NATS + Git Poll)"]
        Hatchet["Hatchet Durable Workers (zara-main / zara-cpu)"]
        Git --> Watch --> Hatchet
    end

    subgraph Storage["2. Unified PostgreSQL 18 + pgvector Store"]
        direction LR
        FTS["BM25 Full-Text Index"]
        Lit["Typed Literal Index (IPs, Ports, Hostnames, IDs)"]
        Vec["pgvector Embedding Spaces (ONNX fastembed / OpenAI API)"]
        KG["Typed Knowledge Graph (NetworkX PageRank + Communities)"]
    end

    subgraph Query["3. Query Understanding, Fusion & Verification"]
        direction LR
        Parse["Query Parser (Literals, History Cues, Aliases)"]
        RRF["Weighted RRF + Lifecycle Tiers (Live vs History vs Superseded)"]
        Verify["Citation Verifier (Checks IPs, Ports, Paths, Numbers)"]
        Parse --> RRF --> Verify
    end

    subgraph Surface["4. Serving Layer (FastAPI + Static Wiki)"]
        direction LR
        Wiki["/ Static Wiki (survives DB outage)"]
        Search["/search & /ask (Extractive + Grounded SSE LLM)"]
        GraphUI["/atlas & /graph (Cytoscape Interactive Explorer)"]
    end

    Hatchet --> FTS
    Hatchet --> Lit
    Hatchet --> Vec
    Hatchet --> KG

    FTS --> Parse
    Lit --> Parse
    Vec --> Parse
    KG --> Parse

    Verify --> Search
    Hatchet --> Wiki
    KG --> GraphUI
```

---

## How a Question Is Answered

1. **Query understanding** — Extracts typed literals (IPs, ports, environment keys, hostnames, container IDs), history cues, and entity links via registry aliases.
2. **Four retrievers** — BM25 over Postgres full-text (corpus IDF), exact literal equality against every indexed identifier, dense cosine similarity in the active `pgvector` embedding space, and 1-hop typed knowledge-graph traversal.
3. **Lifecycle-aware fusion** — Weighted Reciprocal Rank Fusion (RRF) with *rank offsets* for soft signals (stale, planned, superseded notes) and *hard tiers* separating live infrastructure from retired/historical docs.
4. **Pinned entity card** — Surfaces the structured CMDB card (host, routes, databases, docs) directly above ranked search results.
5. **Citation-verified answers** — Caps context at 6 sources (~1,500 tokens), each labeled with lifecycle state and date. Every IP, port, path, version, and number emitted by a generative model is verified against cited sources or flagged as unsupported; extractive answers always render first.

---

## Documentation

| Document | Purpose |
| :--- | :--- |
| [docs/architecture.md](docs/architecture.md) | System boundaries, retrieval design, and deliberate non-goals |
| [docs/decisions/0001-architecture-review.md](docs/decisions/0001-architecture-review.md) | Design changes from three architecture reviews before implementation |
| [docs/models.md](docs/models.md) | Plugging in ONNX `fastembed`, `llama.cpp`, Ollama, vLLM, or rerankers |
| [docs/workflows.md](docs/workflows.md) | Hatchet durable workflows (triggers, concurrency, timeouts) |
| [docs/events.md](docs/events.md) | NATS JetStream event contracts |
| [docs/operations.md](docs/operations.md) | Deployment, credentials, degradation modes, and backups |
| [evals/golden.yaml](evals/golden.yaml) | Golden retrieval evaluation dataset |

---

## Quickstart

```bash
git clone https://github.com/bmosier/hybrid-rag-wiki.git
cd hybrid-rag-wiki

python3 -m venv .venv && .venv/bin/pip install -e '.[local,dev]'
export ZARA_CONFIG=deploy/zara.example.yaml
export ZARA_DATABASE_URL=postgresql://postgres:zara-test-only@127.0.0.1:55432/zara_test

# Start disposable Postgres 18 + pgvector for local testing
docker compose -f deploy/docker-compose.yml --profile test up -d pg-test

zara db migrate
zara ingest --embed            # parse, chunk, graph, site, embeddings (no Hatchet required)
zara search "where does postgres live"
ZARA_ALLOW_DIRECT=1 zara serve # http://127.0.0.1:8080
```

### Running the Test Suite

```bash
ZARA_TEST_DSN=postgresql://postgres:zara-test-only@127.0.0.1:55432/zara_test pytest -v
```

---

## License

MIT — see [LICENSE](LICENSE). Vendored frontend assets are credited in [`zara/site/static/vendor/README.md`](zara/site/static/vendor/README.md).
