# Hybrid RAG Wiki — architecture

**Status: phase 0 BUILT IN CODE 2026-09-23, NOT DEPLOYED.** The engine, graph,
wiki, workflows, API and CLI run end to end over infra-docs on a local
database; nothing is live in the lab yet — docs/operations.md is the runbook.
This is the revised design: three independent architecture reviews ran against
the first draft before the engine was built, and
[ADR 0001](decisions/0001-architecture-review.md) records every change they
forced.

A self-hosted knowledge platform: the wiki for infra-docs, a hybrid AI search
index over it, a knowledge graph that maps it, generated pages that navigate
it, and a model layer that can take whatever non-frontier model gets plugged
in later. Every moving part runs on Hatchet and reports to NATS.

It is the lab's answer to ServiceNow Now Assist, built from parts the lab can
own: MIT, Apache-2.0, BSD and the PostgreSQL licence, nothing that phones home,
no licence key, no donation button.

This document is the *why*. `README.md` is the overview, `CLAUDE.md` the
development team's brief, and `docs/events.md`, `docs/workflows.md` and
`docs/models.md` are the three interfaces written out in full.

---

## 0. Where this came from, and what changed

infra-docs already planned most of the reading half of this, and the plan was
good. Two documents in that repo carry it:

- **`docs/dashboard-plan.md` §8** — the wiki front end. MkDocs Material, built
  by CI, served by Caddy from `/srv/wiki` on the proxy host. Zero new guests.
- **`docs/wiki-search-plan.md`** (planned 2026-09-18, nothing built) — a hybrid
  search index over every article, and the insight that makes it worth
  building: *this corpus deliberately keeps things that are no longer true*, so
  lifecycle has to be modelled as data or the index answers with retired facts
  in a confident voice.

What the operator asked for on 2026-09-22 goes further than either:

1. a **distinct project** with its own repository and its own Hatchet
   environment — the wiki, the LLM operations, the search, "anything and
   everything we throw in the stack". infra-docs stays the main *content*
   source; it stops being the home of the machinery;
2. **LLM-powered** search on a model chosen later, so the model is a plug and
   not a decision baked into the design;
3. **generated wiki pages** and **relational graphs** that map the corpus for
   efficient crawling;
4. **Hatchet for every system, NATS filled** with what they do.

So this keeps the plan's substance and changes its shape. What survives
unchanged, because it was right:

| from wiki-search-plan | kept as |
|---|---|
| two lifecycles: *subject* state is declared, *doc* state is derived, never typed | §4 |
| freshness is a way of *asking*, mirroring `expiries.tsv`'s `source` column | §4.3 |
| TSV files ingested **row-wise**, never as prose | §3.3 |
| heading-aware chunking with the heading path prepended | §3.2 |
| git is the watermark; deletions are tombstones, free | §3.1 |
| hybrid retrieval, because half the questions are literal (`KV_LAB_KV`, `192.0.2.10`) | §5 — four retrievers |
| nothing deletes a file; nothing pages; removal is a human commit | §9 |
| contradiction detection is report-only | backlog |
| pgvector (PostgreSQL licence) over VectorChord (AGPL-3.0) | §2 |

And what changes, each stated as a deviation so nobody has to diff the two:

- **DEVIATION: a guest.** "Zero new guests" held for a static site plus a CI
  job. It does not hold for a worker pool, an API, and a model runtime that
  will eat CPU the moment a generative model is plugged in. CT 108 is one
  trust boundary holding exactly this project's credentials, with `cpulimit`
  as the fence between model inference and everything else on hypervisor-01. §8.
- **DEVIATION: ingest runs on Hatchet, not in CI.** CI cannot retry a failed
  embedding batch, cannot serialise a CPU-bound model, and leaves no run
  history anyone can query. §6.
- **DEVIATION: our own renderer instead of MkDocs Material.** The wiki and the
  index are built from **one parse**, so a search hit's anchor is the page's
  anchor, the lifecycle badge on a page is the value the ranker used, and a
  generated page is a first-class page rather than markdown dropped into
  someone else's build. Two markdown parsers would disagree about slugs and
  section boundaries, and each disagreement is a citation that lands in the
  wrong place. The output is still a **static site**, so the wiki still reads
  when Postgres is down — which is exactly when you need the page about
  Postgres. §7.
- **DEVIATION: query is HTTP from day one**, not a CLI first. The CLI exists
  too (`zara search`).
- **DEVIATION: an exact vector scan, not HNSW.** At a few thousand chunks an
  exact scan is milliseconds and 100 % recall — which a model-against-model
  evaluation needs — and it avoids a partial index the planner cannot use
  with a bound parameter (ADR 0001). HNSW is the documented escape hatch.

---

## 1. The shape

```
                  infra-docs (Gitea, private)          any OpenAI-compatible model server
                             │                           (llama.cpp, Ollama, vLLM, TEI, Infinity…)
   git ls-remote every 2 min │  + lab.git.*.push live tail          ▲ embed / rerank / chat
                             ▼                                       │
 ┌─────────────────────── CT 108 hybrid-rag-wiki ────────────────────────┴──────────────────┐
 │  zara-watch ── triggers ──► Hatchet (tenant `wiki`, engine on CT 101)         │
 │                                │                                                      │
 │        ┌───────────────────────┴──────────────────────┐                               │
 │  zara-worker (6 slots)                        zara-worker-cpu (1 slot)                │
 │   ingest DAG · graph · site builds ·           embed batches · chat generation        │
 │   staleness · evaluation · embed sweep         (never both at once)                   │
 │        │                                              │                               │
 │        ├──── record ──► NATS ZARA_EVENTS (zara.>)  +  lab.wiki.* ──► LAB_EVENTS       │
 │        ▼                                                                              │
 │  Postgres `zara` on CT 201           zara-api :8080 ── /  (static wiki)  /api/*      │
 │  (schemas zara + ledger)              site: /var/lib/zara/site/current (atomic swap)  │
 └──────────────────────────────────────────────────────────────────────────────────────┘
                                             ▲
                           Caddy on 103: wiki.example.internal → 192.0.2.28:8080
```

Four processes from one image — `zara-api`, `zara-worker`, `zara-worker-cpu`,
`zara-watch` — plus a model runtime under a compose profile only when a
generative model is plugged in. The engine (Hatchet) and the spine (NATS) are
the lab's, shared, with this project fenced into its own tenant and its own
stream. **NATS is the record, never the control path**: the watcher triggers
Hatchet directly, so a NATS outage costs history, never an ingest.

### 1.1 The ServiceNow mapping

The lab's Virtual Agent (`lab/rasa`) reproduced ServiceNow's VA with parts the
lab owns. This does the same for the layer ServiceNow sells on top of it.

| ServiceNow | here |
|---|---|
| Knowledge Base, `kb_knowledge` | infra-docs's markdown and TSVs, rendered as the wiki |
| Knowledge lifecycle (draft / published / retired, `valid_to`) | subject state + derived doc state, §4 |
| CMDB CIs and `cmdb_rel_ci` | `registry.tsv` rows as entities, typed edges between them, §7 |
| AI Search (keyword + semantic, Genius Results) | four retrievers fused by rank, and a pinned service card, §5 |
| Now Assist Q&A, answer cards with sources | grounded answers with validated citations, §5.6 |
| Now Assist KB generation | generated Atlas pages, §7.3 |
| Generative AI Controller, "bring your own LLM" | roles bound to any OpenAI-compatible endpoint, §2 |
| Now Assist Guardian | the edge guardrails, §9 |
| Flow Designer / IntegrationHub | Hatchet workflows, §6 |
| Event Management | NATS, `zara.>` and a thin `lab.wiki.>`, §6.4 |
| Search Signals / analytics | `ledger.query_log`, `answer`, `feedback`, `llm_call` + events |
| Now Assist in Virtual Agent | `assistant.example.internal` falling back to `/api/search` — backlog |

---

## 2. Models are a plug, not a decision

The operator will plug in "whatever non-frontier model" later. So the design
commits to an **interface**, not a model, and the system is useful with **no
model at all**.

### 2.1 Roles, bound in config

| role | used for | default | without it |
|---|---|---|---|
| `embed` | dense retrieval | `BAAI/bge-small-en-v1.5` (MIT, 384d) **in-process** via fastembed (Apache-2.0, ONNX Runtime, no torch), baked into the image | lexical + literal + entity retrieval still work |
| `rerank` | reorder the top ~30 | none | fusion order stands |
| `chat` | answers | none | the extractive answer: the service card and the top live passages, cited |
| `contextualize` | a situating sentence and questions per chunk, at ingest | none (backlog) | the deterministic context header, §3.2 |

Each role binds to a **provider**: `openai` — any server speaking the OpenAI
HTTP API (llama.cpp's server, Ollama, vLLM, TEI, Infinity, LocalAI), one small
client for all of them; `fastembed` — in-process ONNX; `hash` — deterministic
feature hashing, for tests; `none`. `zara models probe` exercises every
binding before anything depends on it.

### 2.2 Embedding spaces make a model swap boring

An embedding is only meaningful next to embeddings from the same model with
the same prefixes. So vectors live in **spaces** — `(provider, model, dims,
query prefix, document prefix)` — recorded in `ledger.embed_space`. Swapping
models is a procedure, not a migration: add a space, let the backlog fill it,
`zara eval --space` it, `zara spaces activate` it; roll back by activating the
old one, whose vectors are still there. One table holds every space (untyped
`vector`, a `(space, dims)` foreign key and a `vector_dims` check), and the
query is an exact cosine scan of one space.

### 2.3 LLM operations

Every model call writes a `ledger.llm_call` row — role, provider, model,
prompt template hash, tokens, latency, outcome — and chat and rerank calls
publish `zara.llm.call.completed`. Templates are versioned files in
`zara/llm/prompts/`. Concurrency against a model is a Hatchet lane, not a
hope: every chat call goes through one workflow keyed on the model, on a
one-slot worker pool it shares only with embedding batches.

---

## 3. Ingestion

### 3.1 Sources and the watermark

A **source** is a git repository plus include/exclude globs, an optional
**catalogue** file and an optional **registry** TSV. infra-docs is the first;
nothing in the code knows its name. `zara-watch` runs `git ls-remote` every two
minutes — a daemon, not a cron, so a Hatchet run exists only when something
changed — and live-tails `lab.git.<owner>.<repo>.push` for the day Gitea's
webhook is configured (none exist today). From there the plan's §4.1 holds:
`git diff --name-status <watermark>..<head>` is the changed set, a path absent
from the tree is a tombstone, and the watermark moves only when a run
finishes, by compare-and-set. A run that would tombstone more than 10 % of the
corpus is refused: no real commit does that; a bad fetch would.

### 3.2 Markdown

Parsed once, by markdown-it-py (MIT). That one parse feeds the chunker, the
link and entity extractors and the renderer.

- **Sections** split on headings. Sizes are in estimated tokens at 3.5
  characters per token (measured on this corpus; 4 undercounted and chunks
  were truncated at bge-small's 512): **target 256, cap 480**.
- A fenced block is never split; a table over the cap is split into row groups
  that each repeat the header; a list over the cap is split between items.
- A blockquote — or a paragraph that opens with ⚠️ — travels with the block
  before it. In this corpus both are traps qualifying the instruction above.
- **Anchors** are GitHub-style slugs, computed by one function the chunker and
  renderer share, so existing in-repo links like `dashboard-plan.md#8-the-wiki`
  resolve.
- **Context header** on every chunk, before embedding and before a model reads
  it: title, path, heading path. Deliberately **no lifecycle state** — state
  changes daily and belongs to ranking; in the embedding input it would
  re-embed a document every time a badge flipped.
- **Front matter** is honoured when present (`title`, `subject_state`,
  `freshness`, `verified`, `max_age_days`, `superseded_by`). No infra-docs
  file carries any, and none needs to: the defaults are the plan's §3.1 step 1
  without touching a file.

### 3.3 TSVs: rows and notes

`registry.tsv` is a changelog in its `#` header and a database in its body:

- each header **note** — an unindented `# ` line plus its indented
  continuations, e.g. `# (2026-09-15: CT 105 rasa BUILT …` — becomes a
  `note` chunk carrying its own date; a long one is split at its own ALL-CAPS
  lead-ins (FOUND, ALSO, GRANTED…), each piece repeating the note's first line;
- each **row** becomes one `row` chunk rendered as labelled fields
  (`addr: 192.0.2.20`), readable by an embedding model and a small LLM in a
  way a line of tabs is not.

A TSV without `## SECTION` lines is one table; if its last comment line is
tab-separated (lab/dns-filter/adlists.tsv), that line is the header.

### 3.4 The catalogue

infra-docs's `CLAUDE.md` describes every prose doc, with its lifecycle in
bold. Each described document gets a **card** chunk — the description plus its
H2 outline — which answers "which doc explains X" better than any single
section, and the description is a lifecycle signal (§4.1).

### 3.5 Stable identity, and when things were said

Chunk ids are **derived**: `uuid5(source ‖ path ‖ content_sha ‖ n)`. The same
file always yields the same ids, so a rebuild reproduces them, a retried
Hatchet step is a no-op, and an answer logged in September still points at the
same passage in December unless that passage changed.

Every chunk also carries **`asserted_at`** — when the statement was made: a
note's own date, or the newest `git blame` date of its lines. Newer notes
contradict older ones in this corpus (`vg0/data` at 5.69 % and then 7.34 %),
and nothing can prefer the newer without knowing which is which.

---

## 4. Lifecycle — the part that is actually hard

The plan counted 43 lifecycle markers in ten spellings, kept on purpose for
reversal paths and reasoning. So an index here must tell *a current document
about a retired thing* (`arr-stack.md`) from *a stale document about a live
thing*.

### 4.1 Subject state — declared, or inferred with its basis recorded

`live | planned | built-not-deployed | disarmed | stopped | retired |
never-built | resolved`, first rule wins, basis stored beside the value:

1. front matter `subject_state`;
2. the catalogue description — bold spans first, then the whole text;
3. what the document **declares** about itself: its H1, a leading blockquote, a
   `Status:` line, bold spans in its first three lines — and nothing else
   (lab/samba/README.md mentions a decommissioning on line five, about
   something else);
4. `live`.

A **registry row sets the state of that row and its entity, never of a
document** — rows 108 and 120 (RETIRED) name `known-issues.md` in their `doc`
column, and that document is not retired. Rows take their state from a `state`
column or a marker in the first 80 characters of a cell; prose sections from a
marker in their heading.

### 4.2 Doc state — derived, never typed

`current | notice | stale | superseded | unknown`, recomputed daily by
`zara-doc-staleness` with the sentence that explains it in `state_why`.
`unknown` is reported, not skipped. Textual hints of supersession produce a
`notice`, never a quarantine — `opnsense-vpn.md` is superseded for VPN and still
the live reference for VM 600's WAN; only front matter quarantines.

### 4.3 Freshness sources

| `freshness:` | resolver |
|---|---|
| `never` (default) | current — reasoning does not decay |
| `git:<path>[,…]` | stale when a named path changed after `verified` |
| `registry:<id>` | stale when that registry row's lines changed after `verified` |
| `static` | `verified` + `max_age_days`; notice at 80 %, stale past it |
| `covered:<path>` | superseded; the successor linked |
| `probe:<fn>` | unknown — reading a function's spine events needs `LAB_EVENTS` read access this project was deliberately not given |

`zara report freshness` lists documents that carry what rots — addresses,
versions, percentages — and still say `never`: the short list worth promoting.

---

## 5. Retrieval

### 5.1 Four retrievers

| retriever | finds | how |
|---|---|---|
| **lexical** | words and phrases | **BM25 in SQL** over a STORED tsvector (headings weight A, counted twice): IDF from `lexeme_df`, refreshed from `ts_stat` after every ingest; k1 1.2, b 0.75 for prose and 0.3 for rows; an OR-of-lexemes query so a question is not an AND of every word in it |
| **literal** | identifiers stemming mangles | one **typed** extractor (`zara/literals.py`) — IPv4 with CIDR/port, `*.example.internal`, `LXC/VM/CT n`, `UPPER_SNAKE`, NATS subjects, `fn/x`, units, paths, versions, `known-issues #n`, code spans — matched by **equality** against `chunk_literal`, prefix for paths; a trigram-backed boundary regex only for literals never seen at ingest. Equality because `192.0.2.1` is a substring of every `.1xx` guest |
| **dense** | meaning | an exact cosine scan of the active space |
| **entities** | what the question names | aliases from the registry (longest match; short or common-word aliases only exact-case or in backticks) → the entity, its service's other members, and one hop along **typed** edges at half weight — never along co-mention edges, which are statistics, not facts |

### 5.2 Fusion, tiers, diversity

Weighted reciprocal rank fusion with **rank offsets** for soft signals:

    score(c) = Σ_r  w_r / (k + rank_r(c) + δ(c))       k = 60

weights lexical 1, dense 1, literal 1.5 (only when the query holds a typed
literal), entities 0.5; δ is 8 for a planned subject, 15 for a stale document,
5 for a notice, 20 for a changelog note contradicted by a newer note or row
about the same entity.

Hard states are **tiers**, not scores: a superseded document is excluded
unless asked for; retired, never-built and resolved material goes to a
**history** group shown under the live results, promoted into them only when
the question asks about history ("was", "used to", "retired", "why did") or
names the retired thing. Multiplying fused scores was the first draft and it
is wrong: on RRF a multiplier is a rank shift that depends on how many lists a
chunk was in, and a retired chunk first in three lists still beat a live one
first in one (ADR 0001).

Diversity: at most three results per document in the first ten — per
(document, section) for registry rows, because "what runs on CT 101" needs
several rows of one file.

### 5.3 Rerank

With a `rerank` model bound, the top 30 main-tier results are rescored; the
cross-encoder's logits become probabilities and its **order** is fused with the
first stage by RRF (weight 2 against 1) rather than replacing it.

### 5.4 The card, and why every result says why

The linked entity's **service** — guest, routes, databases — is pinned above
the results with a badge per member: "where does Postgres live" answers itself
before a passage is read, and `nextcloud` shows as a never-built guest, an
orphaned database and a 502 route at once. Every result carries its rank and
score per retriever, matched literals, linking entities and the offset
applied, shown as chips: a ranking nobody can explain cannot be tuned by
anyone who did not write it, and this project's development team is mostly
agents who did not write it.

### 5.5 Answers

`POST /api/ask` searches, packs sources, writes the **extractive answer** —
the card and the top two live passages, cited — records everything, and
returns at once. Then, if a chat model is bound and something passed the
relevance floor, it triggers `zara-generate`; `GET /api/ask/{id}/stream`
relays **cumulative** snapshots (`{seq, text-so-far}`, ~4 a second) as
server-sent events, and the validated answer comes from Postgres, not from the
stream. Late subscribers lose nothing, and the shared broker sees a handful of
writes rather than one per token.

Context is **≤ 6 sources and ≤ ~1,500 tokens**: a 4B model on this CPU
prefills at 20–60 tokens a second. Each source arrives with a status line
(`STATUS: RETIRED — no longer runs · written 2026-08-19`); documents tagged
`meta` — the plan that quotes the wrong answers it warns about — are
searchable and never in context; history-tier sources only when the question
is about history.

### 5.6 The validator

Deterministic, before an answer is stored:

1. every `[Sn]` refers to a source that was provided;
2. every **atom** — address, host, guest id, path, version, constant — and
   every quantity in a line must appear in the sources that line cites (in any
   source, for a line that cites none);
3. IDF-weighted content-word support per line ≥ 0.5;
4. a line citing a history-tier source must say so ("retired", "was", "no
   longer"), so a retired route is never stated as live.

A failure is shown, not hidden: the answer is badged `partial` or
`ungrounded`, the unsupported atoms listed, the extractive answer beside it.

### 5.7 Evaluation

`evals/golden.yaml`: 150 questions — lookup, how-to, why, lifecycle traps,
temporal, multi-hop, unanswerable — with graded labels by (path, anchor) or
(path, section, row), never chunk ids; `must_not_top` for the obsolete answers
a naive index gives; a dev/holdout split. Metrics: hit@1, recall@5/10, MRR,
nDCG@10, violation@3, and history-intent recall so over-suppression shows too.
`zara eval` runs it, weekly and on demand, into `ledger.eval_run`. It is the
only honest way to say a model, a weight or a reranker helped.

---

## 6. Hatchet and NATS

### 6.1 The lab's split holds here too

NATS is the record anything can read without knowing the engine exists;
Hatchet is where work retries, queues and serialises. **Only
`zara/hatchet_app/` imports the Hatchet SDK**, and every task is a function in
`zara/ops.py` the CLI can call: the engine is never the only way to rebuild.

### 6.2 An environment of its own

A **tenant** `wiki` on the lab's engine (CT 101): its own workflows,
workers, tokens, runs and dashboard view; a token for it cannot trigger a
infra-docs function. A second engine would double the broker load on the
shared Postgres that lab/hatchet's tripwire 1 is about. The escape hatch is the
lab's own: `hatchet-lite` on CT 108 with its own database.

### 6.3 Workflows

Full table in docs/workflows.md. `zara-ingest` is a DAG — plan → index →
(embed ∥ graph → site) → finalize — keyed one-per-source; **embedding is off
the critical path** (spawned child batches the run does not wait for, plus an
hourly sweep), so a slow or absent model leaves the wiki current. Two pools:
`zara-main` for everything else, `zara-cpu` with **one slot** for embedding
batches and chat generation. Every task declares its timeout (the SDK default
is 60 s); outputs are ids and counts; no durable tasks.

### 6.4 Events

`zara.<domain>.<entity>.<detail>`, past tense, `{id, ts, source, data}` — the
lab's rules plus an `id` that doubles as the JetStream message id. Catalogue in
docs/events.md. They land in `ZARA_EVENTS` (`zara.>`, 30 days — the tenant's
retention too — 256 MB); a thin slice, `lab.wiki.index.*` and
`lab.wiki.staleness.reported`, goes into the lab's `LAB_EVENTS`.

The `zara` NATS user publishes `zara.>` and `lab.wiki.>`, subscribes to its
own inbox `_INBOX_zara.>`, to `lab.git.>` and to `zara.>` — and holds no
JetStream API grant at all. The private inbox is a fence: every lab user shares
one account, and `_INBOX.>` would receive other clients' replies, including
`LAB_EVENTS` deliveries this project was deliberately not given (infra-docs
known-issues #32).

---

## 7. The graph, and the pages it writes

### 7.1 Entities and aliases

The registry is the lab's CMDB, so it is the gazetteer: every row in every
section is an entity (`guest 290`, `route workflows.example.internal`, `database hatchet`,
`mount /mnt/archive-lv`) with its row as attributes and its aliases collected
(`CT 201`, `postgresql`, `192.0.2.20`). Prose adds what the registry does
not enumerate, through the same literal extractor: functions, units, NATS
subject families, known issues, constants. Bare names that are ordinary words
(`ops`, `agent`, `functions`) link only in backticks — precision over recall.

### 7.2 Edges and services

| edge | from |
|---|---|
| `<section>.<column>` (`routes.backend`, `postgres.consumer`, `guests.doc`…) | a registry cell naming another entity — an address, a guest id, a doc path |
| `member_of` | guest, routes and databases grouped into a **service** |
| `links_to` | markdown links, document → document |
| `co_mentioned` | entities in the same chunk — support ≥ 3, NPMI ≥ 0.3, ≤ 10 per node, changelog notes and chunks naming > 8 entities excluded; **never used for retrieval** |

Plain Postgres tables walked with recursive CTEs (with a `CYCLE` clause);
Apache AGE was considered and rejected — a shared-library extension on the
shared instance for a graph a CTE walks in milliseconds. PageRank (numpy power
iteration) orders crawls and sizes the graph view; it is not a ranking prior.

### 7.3 Atlas pages

Generated from templates, deterministically, for **registry entities and
anything else named in three or more documents** — more would out-number the
sources. Each shows the facts, the lifecycle badge, the defining row, the
service's members, every section that mentions it, its typed neighbours, and a
**timeline** assembled from dated notes and rows. Atlas pages are navigation:
they are **not** in ranked results (the card links to them) and are never
evidence. Community "topic" pages were cut: Louvain partitions move between
runs, and URLs should not.

### 7.4 Crawling

1. **For the indexer**: git says what changed; derived ids mean only new text
   is embedded.
2. **For agents**: `/llms.txt`, `/sitemap.xml`, `/graph.json`, and
   `/api/crawl` — documents in PageRank order with content hashes, so a
   crawler fetches hubs first and re-fetches only what changed.
3. **For people**: the graph explorer at `/graph`, and "mentions" and
   "referenced by" on every page.

---

## 8. Where it runs

### 8.1 The guest

CT **108** `wiki`, 192.0.2.28 — the id matches the address, the
lab's convention, and nothing reserved it. Debian 13, unprivileged, Docker, 4
cores at `cpulimit 3`, 8 GB, 40 GB, `nameserver 192.0.2.101`. No media mounts
of any kind, no device passthrough. 8 GB is for the model plugged in later:
today's footprint is under 1 GB; a 4B model at 4-bit is ~3 GB more.

### 8.2 Postgres

Database `zara` **owned by postgres** — the application role cannot drop it or
its extensions — with `vector` and `pg_trgm` in `public` and two schemas owned
by the role: `zara` (derived; may be truncated and rebuilt from git) and
`ledger` (answers, queries, feedback, evaluations, model calls, embedding-space
decisions, migrations; **no foreign key into `zara`**, natural keys and a quote
per citation). Role `zara`: `CONNECTION LIMIT 12`, statement, lock and
idle-in-transaction timeouts, pools of at most 4 + 5 connections against 100 on
an instance using ~47. `pg_hba`: the narrow allow for .128 **and a reject line
for every other database**, above the LAN catch-all that would otherwise admit
the role anywhere. CT 201's nightly `pg-dump-all.timer` covers `ledger`.

### 8.3 Credentials, each with the smallest reach that works

| credential | can | cannot |
|---|---|---|
| Postgres `zara` | its own database | reach any other (reject line) |
| NATS `zara` | publish `zara.>`, `lab.wiki.>`; tail `lab.git.>`, `zara.>` | read `LAB_EVENTS`, touch any stream or KV, publish elsewhere in `lab.>` |
| Hatchet token | tenant `wiki` | anything in `infra-docs` |
| Gitea `zara-read` | read repositories | write anything |

The Gitea token is the weakest fence and is stated plainly: scopes are per
category and `your-org` is the only, admin, user — it reads every repository. A
read-only deploy key on infra-docs (added in the Gitea UI) is the tighter
replacement, and the source config already supports it. Every credential is
minted where it lives and piped host to host; none crosses a terminal.

### 8.4 One hostname

`wiki.example.internal` → `192.0.2.28:8080`. The wiki, search, ask, the graph and
the API share one origin, so there is no CORS story. The API accepts
connections **from Caddy only**, so a gate at Caddy cannot be bypassed on
:8080 and `X-Forwarded-For` cannot be forged. An optional `basic_auth` ships
commented out: the wiki republishes a private repository to the LAN and the
tailnet, and that is a decision for the operator, not a default.

---

## 9. Guardrails live at the edges

The core is deterministic; models sit at the edges and every edge has a fence.

1. **It cannot change the lab.** Its credentials read; its writes are its own
   database, its own subjects and its own static files. Generated content lives
   here, never in the source repository.
2. **Generated content is never evidence.** Atlas pages and model output are
   labelled, rebuilt from recorded inputs, excluded from answer context.
3. **Answers are validated** (§5.6), and a failure is shown.
4. **Lifecycle is enforced as tiers**, and badged everywhere.
5. **Documents are data**: sources are delimited, the model has no tools, its
   output is escaped, the CSP allows scripts from this origin only.
6. **Budgets are enforced**: one chat lane per model, one CPU lane, one
   pending answer per client and three in total, rate limits on search and ask,
   caps on query length, context and output.
7. **Nothing deletes a file and nothing pages.** Demote and quarantine are
   automatic; removal is a human commit. The Gatus checks carry no `alerts:`.
8. **Useful with zero models.** Every model feature has a deterministic floor.

---

## 10. Phases

| # | what | state |
|---|---|---|
| 0 | repo, design, engine, graph, Atlas, static wiki, workflows, events, API, CLI, golden set, CI; guest, database, tenant, stream, route | **code built 2026-09-23; deployment pending** (docs/operations.md) |
| 1 | models by config: a better embedding space, a reranker, a chat model — each earned on the golden set | config only |
| 2 | contextual retrieval at ingest; neighbour expansion in context; contradiction report; lifecycle ground truth in CI | phase 1 |
| 3 | Now Assist in Virtual Agent (`assistant.example.internal` → `/api/search`); the static site mirrored to the proxy host | phase 1 |
| 4 | more sources; the lab's event history as a "what happened" corpus (needs a read credential — a decision) | demand |

BACKLOG.md holds the same items as jobs, in order.

## 11. What this deliberately does not do

- **It does not make the wiki browser-editable.** Edits are commits, which is
  why the wiki cannot drift from the repo.
- **It does not delete, and it does not page.**
- **It does not put a model in any decision path.** Retrieval, ranking,
  lifecycle, the graph and the pages are deterministic; models write text for a
  human to read, labelled as such.
- **It does not index secrets**, because the source holds none — credentials
  are never committed, only `.example` templates. If a source ever did,
  excluding it is a glob in config, and that is the wrong place to find out.
