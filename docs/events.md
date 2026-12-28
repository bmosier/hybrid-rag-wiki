# Events — the NATS subject catalogue

**Subjects are an interface.** Renaming one means touching every consumer, the
same rule infra-docs's functions-plan §6.1 lives by. Add a subject here in the
same change that first publishes it.

Rules, the lab's own plus one:

- `zara.<domain>.<entity>.<detail>` — past tense, always. A subject that reads
  like a command is a queue, and queues belong inside Hatchet.
- Payload `{id, ts, source, data}`. `id` is also the JetStream `Nats-Msg-Id`,
  so a retried publish is stored once.
- **Events are the record, never the control path.** Nothing in this project
  is triggered by its own events; the watcher calls Hatchet directly. NATS
  down costs history, not ingests.
- Publishing is best-effort: two-second ceiling, never raises, counted
  (`/healthz/api` shows published / failures / last error).

Stream `ZARA_EVENTS`: `zara.>`, file storage, 30 days (the Hatchet tenant's
retention too, so both histories cover the same window), 256 MB, discard old,
2-minute duplicate window. Created by infra-docs's `lab/nats/bootstrap.sh` as
`fn` — the `zara` user cannot create, change or delete a stream.

## zara.*

| subject | when | data |
|---|---|---|
| `zara.source.<id>.changed` | the watcher saw a new head and triggered an ingest | `source, from, to, why, hatchet_run_id` |
| `zara.source.<id>.poll-failed` | `ls-remote` failed (at most one per 30 min per source) | `source, error` |
| `zara.ingest.run.started` | a plan found work | `run_id, source, from, to, full, index, tombstone` |
| `zara.ingest.docs.indexed` | documents written | `run_id, source, docs_indexed, docs_unchanged, docs_tombstoned, docs_failed, chunks_written, chunks_deleted, errors[≤20]` |
| `zara.ingest.run.finished` | watermark advanced | `run_id, source, to, watermark_moved, counts` |
| `zara.ingest.run.failed` | a step failed after its retries | `run_id, source, error` |
| `zara.graph.rebuilt` | entities, aliases, mentions, edges rewritten | `source, entities, aliases, mentions, edges, services` |
| `zara.site.published` | a build was swapped in | `reason, build, doc_pages, atlas_pages, graph_nodes, seconds` |
| `zara.embed.batch.completed` | the CLI or sweep drained a backlog | `space, embedded, seconds` |
| `zara.embed.space.activated` | `zara spaces activate` | `space` |
| `zara.doc.state.changed` | the staleness pass moved a document | `path, from, to, why` |
| `zara.search.query.answered` | every `/api/search` | `query_log_id, results, history, card, ms, degraded` |
| `zara.answer.requested` | every `/api/ask` | `answer_id, status, sources, query` |
| `zara.answer.generated` | a model answer was validated and stored | `answer_id, status, support_ratio, model, template, ttft_ms, unsupported` |
| `zara.answer.failed` | the model call failed mid-stream | `answer_id, error` |
| `zara.llm.call.completed` | every chat and rerank call | `role, model, template, ok, latency_ms, input_tokens, output_tokens, error` |
| `zara.feedback.recorded` | 👍 / 👎 | `answer_id, query_log_id, verdict, note` |
| `zara.eval.run.finished` | an evaluation run | `space, profile, split, retrievers, n, hit1, recall5, recall10, mrr, ndcg10, violation3, history_recall5` |

Query text travels on `answer.requested` (first 300 characters): this is the
operator's own lab, and captured real questions are how the golden set grows.

## lab.wiki.* — into the lab's spine

A deliberately thin slice, so the lab sees its wiki working without this
project writing its internals into `LAB_EVENTS`:

| subject | when |
|---|---|
| `lab.wiki.index.completed` | once per successful ingest run |
| `lab.wiki.index.failed` | once per failed ingest run |
| `lab.wiki.staleness.reported` | once per daily staleness pass |

infra-docs's `functions/bridge.py` stores them (a subject with no route is
stored and triggers nothing); a route is one line when something wants to
react.

## What the `zara` user can do

```
publish:   zara.>  lab.wiki.>
subscribe: _INBOX_zara.>  lab.git.>  zara.>
```

`_INBOX_zara`, not `_INBOX`: every user in the lab shares one account, and a
client subscribed to `_INBOX.>` receives other clients' replies — including the
lab bridge's `LAB_EVENTS` deliveries, which this project was deliberately given
no credential to read. `lab.git.>` is a live tail only (no history), and it is
silent until Gitea has a webhook.
