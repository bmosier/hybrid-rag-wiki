# ADR 0001 — What the architecture review changed

**Date:** 2026-09-22/23. **Status:** accepted, implemented in phase 0.

Three independent reviews were run against the first draft of
`docs/architecture.md` before any of the engine was built: retrieval and
applied LLMs, Postgres and data, and platform (Hatchet, NATS, this lab's
operations). Every finding below was checked against the corpus or the live
systems by the reviewer who raised it. This file is the record of what
changed and why, so the reasons survive the code.

## Retrieval and LLMs

| finding | decision |
|---|---|
| Registry `doc` columns point many rows at one file — rows 108 and 120 (RETIRED) name `known-issues.md`, so inferring a *document's* state from them marks the open-issues doc retired | a registry row sets the state of **that row and its entity only**, never of a document |
| A doc's opening lines mention other things' states in passing ("before it was decommissioned") | doc-head inference reads only the H1, a leading blockquote, a `**Status:**` line and bold spans in the first three lines |
| `RESOLVED <date>` is a lifecycle marker (every heading in known-issues-resolved) | new subject state `resolved`, history tier |
| Multiplying RRF scores by 0.35 is a rank shift whose size depends on how many lists a chunk is in — a retired #1-in-three-lists still beats a live #1-in-one; and a multiplier on a negative cross-encoder logit *promotes* | **tiers** for hard states (excluded / history / main), **rank offsets δ** inside RRF for soft ones: `Σ wᵢ/(k + rᵢ + δ)`; rerankers return σ(logit) and their order is fused with the first stage by RRF (w=2 vs 1) rather than replacing it |
| Nothing models *when* a statement was made; newer notes contradict older ones | `chunk.asserted_at` (a note's date; `git blame` for prose and rows); an older changelog chunk sharing an entity with a newer one gets δ=20; sources are shown to the model with dates |
| `ts_rank_cd` has no IDF — "reach" weighs the same as "sync-worker" | **BM25 in SQL** from `lexeme_df` (refreshed from `ts_stat` each ingest), k1=1.2, b=0.75 (0.3 for rows), heading terms counted twice |
| "Digit, dot, underscore, slash or hyphen" flags `read-only` and `2026`; a substring search for `192.0.2.1` matches every `.1xx` guest | one **typed literal extractor** (`zara/literals.py`) used at ingest, query and validation; `chunk_literal` matched by equality, trigram + boundary regex only as a fallback |
| An exact alias or address match is the strongest evidence the corpus has, and aliases collide (nextcloud is a never-built guest, an orphaned database and a 502 route) | entity links **pin a card** — a `service` entity grouping guest, routes, databases and doc — instead of being one more weakly-weighted list; `entity_alias` with longest match; short aliases only exact-case or backticked |
| 4 chars/token overestimates this corpus (~3.5) — "400-token" chunks were silently truncated at bge-small's 512 | 3.5 chars/token, target 256, cap 480; large tables split into row groups repeating the header; catalogue rows become `card` chunks on their documents; ⚠️ paragraphs attach like blockquotes |
| A 4B model on this CPU prefills at 20–60 tok/s: 4k tokens of context is 1–3 minutes before the first token | ≤1,500 source tokens from ≤6 sources; `ctx_budget` per model; status line per source; ≤300–512 output tokens; no model call when nothing passes the relevance floor |
| HyDE / multi-query cost 5–20 s and a small model invents IPs that then steer retrieval | not used at query time; the model's place is at ingest (contextualisation, phase 1) |
| Word overlap passes wrong IPs, ports and percentages, and state flips | validator checks **atoms**: every literal and number in an answer must appear in a cited source; IDF-weighted support ≥ 0.5; a sentence citing a history-tier source must carry a state cue |
| 150+ questions are needed to detect a few points of nDCG; `wiki-search-plan.md` quotes the very wrong answers it warns about | eval schema with graded labels by (path, anchor), `must_not_top`, dev/holdout split; files that quote wrong answers are tagged **`meta`**: searchable, never answer context |
| One Atlas page per entity out-numbers the sources and crowds them out of results | generated pages are **not ranked**; the entity card links to them; Atlas pages only for registry entities or entities named in ≥3 documents; co-mention edges need support ≥3 and NPMI ≥0.3 and are never used for expansion |
| Cut from phase 0 | Louvain topic pages (unstable URLs), PageRank as a ranking prior (kept for crawl order and graph layout), contradiction scan, contextualisation plumbing, `probe:` resolver |

## Postgres and data

| finding | decision |
|---|---|
| Sequence ids break the only data worth backing up: a rebuild renumbers every chunk and the answer log points at other passages | chunk ids are **derived**: `uuid5(ns, source‖path‖content_sha‖n)`; two schemas — **`zara`** (derived, rebuildable, truncatable) and **`ledger`** (answers, queries, feedback, evals, LLM calls, spaces, migrations) with **no foreign key into `zara`** and a quote snapshot per citation |
| A partial HNSW index is only provable from a literal, asyncpg prepares every statement, `ef_search` 40 caps `LIMIT 50` at 40, and at 2.5k rows the planner flips between exact and approximate — ruining model comparisons | **exact scan**, 100 % recall, a few ms; HNSW is the documented escape hatch past ~50k rows per space |
| On PG 18 a bare `GENERATED ALWAYS AS` column is VIRTUAL and cannot be indexed; `array_to_string` and `unaccent` are not IMMUTABLE | `tsv … GENERATED ALWAYS AS (…) STORED` over a `heading text` column; no unaccent (the corpus is ASCII) |
| Trigram traps: `_`/`%` are LIKE wildcards, `NATS` stems to `nat` | escape LIKE; boundary-regex recheck; ALL-CAPS literals matched case-sensitively |
| Reordering chunks collides with a non-deferrable unique | `UNIQUE (doc_id, ordinal) DEFERRABLE INITIALLY DEFERRED`; `ON CONFLICT (id)` as the arbiter; `embed_input_sha` separate from `content_sha` |
| asyncpg's pool opens 10 connections by default; `pg_hba`'s LAN catch-all lets any role into any database | pools min 1 / max 4 (API) and 5 (worker); `CONNECTION LIMIT 12`; a `reject` line for `zara` on every other database; `REVOKE CONNECT … FROM PUBLIC`; role timeouts |
| Migrations | numbered SQL, `ledger.schema_migrations` with sha256, an advisory lock, refusal to run if an applied file was edited |

## Platform: Hatchet, NATS, the lab

| finding | decision |
|---|---|
| A 5-minute Hatchet cron is 288 runs/day — +50 % on the shared broker | sources are polled by the **`zara-watch` daemon**; a Hatchet run happens only when something changed |
| NATS in the trigger path means "NATS down = no ingest" | the watcher triggers Hatchet **directly**; `zara.>` is the *record* of what happened, not the control path |
| SDK 1.37.1 defaults: 60 s execution timeout, 0 retries | every task declares its timeout and retries |
| Concurrency keys do not span workflows | every chat call goes through one **`generate`** workflow keyed on the model; answers at high priority |
| Stream events published before a subscriber are dropped; the stream ending does not prove completion | `POST /api/ask` returns sources + the extractive answer at once; `GET /api/ask/{id}/stream` relays **cumulative** snapshots every ~250 ms; completion and the validated answer come from Postgres |
| Embedding on the ingest critical path lets a model problem freeze the wiki | embedding is a child workflow off the critical path; `site` never waits for it; a sweep fills gaps |
| A bad fetch could tombstone the corpus | refuse to tombstone >10 % of documents in one run |
| All NATS users share one account; an `_INBOX.>` grant reads other clients' replies | `inbox_prefix="_INBOX_zara"` and a user that can publish only `zara.>` / `lab.wiki.>` and subscribe only its inbox, `lab.git.>` and `zara.>` |
| The wiki republishes a private repository to the LAN and the tailnet | Caddy `basic_auth` ships as an **opt-in import**, like `cam.example.internal`'s gate, and the API accepts connections only from Caddy (a decision for the operator, stated in the runbook) |
| A Gitea PAT reads every repository on the instance | a **read-only deploy key** on infra-docs, generated on the guest, added in the Gitea UI; clone over SSH with a pinned host key |
| Lab integration | registry rows, lab-patch policy row, drift-map note, expiries rows, Gatus checks **without `alerts:`** (a custom alert would page via gatus_escalate), NATS/Hatchet/Postgres docs — all in the infra-docs branch |
