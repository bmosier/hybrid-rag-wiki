# Workflows — Hatchet durable pipelines

Only `zara/hatchet_app/` imports the Hatchet SDK. Every task is a thin wrapper
over a function in `zara/ops.py` that the CLI can also call, so the engine is
never the only way to rebuild the index.

| workflow | trigger | concurrency | timeout / retries | does |
|---|---|---|---|---|
| `zara-ingest` | the watcher, `aio_run_no_wait` | one per `input.source_id`, round-robin | per task below | plan → index → (embed ∥ graph → site) → finalize |
| `  plan` | | | 10 min / 3 | fetch, HEAD **now**, the diff since the watermark; a no-op when current |
| `  index` | | | 30 min / 1 | parse, chunk, upsert per document; tombstones behind the 10 % guard |
| `  embed` | | | 5 min / 2 | spawns `zara-embed-batch` children with child keys; does **not** wait |
| `  graph` | | | 10 min / 2 | entities, aliases, services, mentions, typed edges, PageRank |
| `  site` | | | 20 min / 1 | runs `zara-site-build` and waits |
| `  finalize` | | | 5 min / 3 | compare-and-set the watermark, BM25 statistics, ANALYZE, events |
| `zara-embed-batch` | ingest, the sweep | constant key `cpu`, max 1 | 5 min / 2, schedule 2 h | one batch into one space; **cpu pool only** |
| `zara-embed-sweep` | cron `17 * * * *` | — | 5 min / 1 | spawns batches for whatever the ingest missed |
| `zara-site-build` | ingest, staleness | constant key `site`, max 1 | 15 min / 1 | render, then an atomic symlink swap |
| `zara-doc-staleness` | cron `15 15 * * *` (07:15 PST) | — | 10 min / 2 | freshness → doc state; rebuilds the site on any transition |
| `zara-generate` | `POST /api/ask` | key `input.model`, max 1 | 10 min / 0, schedule 90 s, priority HIGH | stream a model answer, validate it, store it; **cpu pool only** |
| `zara-eval` | cron `40 16 * * 1` (Mon 08:40 PST), manual | — | 30 min / 0 | golden set → `ledger.eval_run` |

## Two pools

`zara-main` (6 slots) runs everything except the two CPU-bound tasks;
`zara-cpu` (1 slot) runs `zara-embed-batch` and `zara-generate` and nothing
else. Hatchet's concurrency keys do not span workflows, so the one-slot pool is
what actually keeps in-process ONNX embedding and a model runtime from
competing under the guest's `cpulimit 3`.

## Things that are true on purpose

- **Every task declares a timeout.** SDK 1.37.1's default is 60 s.
- **Outputs are ids and counts.** The index step recomputes the changed paths
  from the two shas rather than receiving a file list.
- **No durable tasks.** A resumed durable task replays from the top
  (infra-docs known-issues-resolved #27); nothing here needs a durable wait.
- **The watermark moves only in `finalize`, by compare-and-set,** so a retried
  or raced run can never move it backwards, and every earlier step is safe to
  re-run: derived chunk ids, `ON CONFLICT` upserts, guarded embedding writes,
  a fresh build directory per site build.
- **Crons are UTC.** Hatchet has no timezone; each is commented with its
  Pacific time.
- **Nothing is triggered by a NATS event.** The watcher calls Hatchet directly.
