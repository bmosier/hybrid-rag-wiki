"""Every workflow in tenant `wiki`.

Rules from the review (ADR 0001), each learned the hard way somewhere:

* **Every task declares its timeout and retries.** SDK 1.37.1 defaults to a
  60 s execution timeout and zero retries -- far too short for an ingest, and
  gatus_escalate in the lab tier already found that out.
* **Outputs are small** -- ids and counts, never file lists. A step that needs
  the changed paths recomputes them from the two shas.
* **Concurrency is per source for ingest, per model for generation, and one
  lane for the CPU.** Hatchet's concurrency keys do not span workflows, so
  every chat call goes through `zara-generate`, and `zara-generate` and
  `zara-embed-batch` run only on the one-slot `cpu` worker, where they cannot
  overlap under the guest's cpulimit.
* **No durable tasks.** A resumed durable task replays from the top
  (infra-docs known-issues-resolved #27); nothing here needs a durable wait,
  so nothing takes the risk.
* **Embedding is off the critical path.** Ingest spawns embed batches and does
  not wait: a model that is slow or down leaves the wiki current and search
  lexical, and the hourly sweep fills the gap.
* **Crons are UTC** -- Hatchet has no timezone -- commented with Pacific time.
"""

from __future__ import annotations

from datetime import timedelta

from hatchet_sdk import ConcurrencyExpression, ConcurrencyLimitStrategy, Context, EmptyModel, Priority
from pydantic import BaseModel

from zara import ops
from zara.hatchet_app.client import hatchet
from zara.runtime import Runtime

RR = ConcurrencyLimitStrategy.GROUP_ROUND_ROBIN


def rt(ctx: Context) -> Runtime:
    return ctx.lifespan["rt"]


# --- ingest -------------------------------------------------------------------------------

class IngestInput(BaseModel):
    source_id: str
    force_full: bool = False
    force_tombstones: bool = False
    reason: str = ""


ingest = hatchet.workflow(
    name="zara-ingest",
    description="git diff since the watermark → documents, chunks, graph, site; embedding spawned, not awaited",
    input_validator=IngestInput,
    concurrency=ConcurrencyExpression(expression="input.source_id", max_runs=1, limit_strategy=RR),
)


@ingest.task(execution_timeout=timedelta(minutes=10), retries=3, backoff_factor=2.0, backoff_max_seconds=120)
async def plan(input: IngestInput, ctx: Context) -> dict:
    # Reads HEAD now rather than trusting whatever sha triggered the run: a
    # queued run that finds the watermark already current is a cheap no-op.
    return await ops.ingest_plan(rt(ctx), input.source_id, input.force_full, ctx.workflow_run_id)


@ingest.task(parents=[plan], execution_timeout=timedelta(minutes=30), retries=1)
async def index(input: IngestInput, ctx: Context) -> dict:
    p = ctx.task_output(plan)
    if p["noop"]:
        return {"noop": True}
    try:
        return await ops.ingest_index(rt(ctx), p, input.force_tombstones)
    except Exception as exc:
        await ops.ingest_failed(rt(ctx), p, repr(exc))
        raise


@ingest.task(parents=[index], execution_timeout=timedelta(minutes=5), retries=2)
async def embed(input: IngestInput, ctx: Context) -> dict:
    """Spawn embedding batches for every configured space and return at once."""
    if ctx.task_output(plan)["noop"]:
        return {"noop": True}
    return await _spawn_embeds(rt(ctx), ctx, tag=ctx.task_output(plan)["head"][:12])


@ingest.task(parents=[index], execution_timeout=timedelta(minutes=10), retries=2)
async def graph(input: IngestInput, ctx: Context) -> dict:
    if ctx.task_output(plan)["noop"]:
        return {"noop": True}
    return await ops.ingest_graph(rt(ctx), input.source_id)


@ingest.task(parents=[graph], execution_timeout=timedelta(minutes=20), retries=1)
async def site(input: IngestInput, ctx: Context) -> dict:
    if ctx.task_output(plan)["noop"]:
        return {"noop": True}
    # Through the site-build workflow, so ingest and the daily staleness pass
    # share its one-at-a-time lane instead of racing to swap the symlink.
    return await site_build.aio_run(SiteInput(reason=f"ingest {ctx.task_output(plan)['head'][:10]}"))


@ingest.task(parents=[site, embed], execution_timeout=timedelta(minutes=5), retries=3, backoff_factor=2.0)
async def finalize(input: IngestInput, ctx: Context) -> dict:
    p = ctx.task_output(plan)
    if p["noop"]:
        return {"noop": True}
    stats = dict(ctx.task_output(index))
    stats["graph"] = ctx.task_output(graph)
    return await ops.ingest_finalize(rt(ctx), p, stats)


# --- embedding --------------------------------------------------------------------------

class EmbedBatchInput(BaseModel):
    space: str
    chunk_ids: list[str]


# NB: `hatchet.task(...)` returns a DECORATOR; the Standalone you can run,
# spawn and register is the function it decorates. Hence the names below.
@hatchet.task(
    name="zara-embed-batch",
    input_validator=EmbedBatchInput,
    # One lane for the CPU: embedding and generation never overlap.
    concurrency=ConcurrencyExpression(expression="'cpu'", max_runs=1, limit_strategy=RR),
    execution_timeout=timedelta(minutes=5),
    schedule_timeout=timedelta(hours=2),
    retries=2,
    backoff_factor=2.0,
)
async def embed_batch(input: EmbedBatchInput, ctx: Context) -> dict:
    return await ops.embed_chunk_ids(rt(ctx), input.space, input.chunk_ids)


async def _spawn_embeds(runtime: Runtime, ctx: Context, tag: str) -> dict:
    """Batches sized for ~20 s each on this CPU; a child key per batch so a
    retried parent does not spawn the same batch twice."""
    await ops.ensure_spaces(runtime)
    spawned = 0
    for space in runtime.cfg.spaces:
        size = max(32, space.batch * 2)
        for n, ids in enumerate(await ops.embed_batches(runtime, space.id, size)):
            await embed_batch.aio_run_no_wait(EmbedBatchInput(space=space.id, chunk_ids=ids),
                                              child_key=f"{space.id}:{tag}:{n}")
            spawned += 1
    return {"batches": spawned}


@hatchet.task(name="zara-embed-sweep", on_crons=["17 * * * *"],   # hourly, :17 past
              execution_timeout=timedelta(minutes=5), retries=1)
async def embed_sweep(input: EmptyModel, ctx: Context) -> dict:
    """Fill whatever the ingest-time batches missed -- a model that was down, a new space."""
    from datetime import datetime, timezone
    return await _spawn_embeds(rt(ctx), ctx, tag=datetime.now(timezone.utc).strftime("%Y%m%d%H"))


# --- the site -----------------------------------------------------------------------------

class SiteInput(BaseModel):
    reason: str = ""


@hatchet.task(
    name="zara-site-build",
    input_validator=SiteInput,
    concurrency=ConcurrencyExpression(expression="'site'", max_runs=1, limit_strategy=RR),
    execution_timeout=timedelta(minutes=15),
    schedule_timeout=timedelta(minutes=30),
    retries=1,
)
async def site_build(input: SiteInput, ctx: Context) -> dict:
    return await ops.build_site(rt(ctx), input.reason)


# --- staleness ------------------------------------------------------------------------------

# 15:15 UTC = 07:15 PST / 08:15 PDT -- before the lab's own decay reports
# (cert_expiry_watch 07:30, expiry_watch 07:45 PST), as wiki-search-plan §7 asked.
@hatchet.task(name="zara-doc-staleness", on_crons=["15 15 * * *"],
              execution_timeout=timedelta(minutes=10), retries=2)
async def doc_staleness(input: EmptyModel, ctx: Context) -> dict:
    out = await ops.staleness_pass(rt(ctx))
    if out["transitions"]:
        # Badges are baked into the static pages.
        await site_build.aio_run_no_wait(SiteInput(reason="doc states changed"))
    return {"counts": out["counts"], "transitions": len(out["transitions"])}


# --- answers ----------------------------------------------------------------------------------

class GenerateInput(BaseModel):
    answer_id: int
    model: str


@hatchet.task(
    name="zara-generate",
    input_validator=GenerateInput,
    concurrency=ConcurrencyExpression(expression="input.model", max_runs=1, limit_strategy=RR),
    execution_timeout=timedelta(minutes=10),
    schedule_timeout=timedelta(seconds=90),
    retries=0,
    default_priority=Priority.HIGH,
)
async def generate(input: GenerateInput, ctx: Context) -> dict:
    runtime = rt(ctx)

    async def snapshot(payload: str) -> None:
        await ctx.aio_put_stream(payload)

    # A moment for the API's subscriber to attach: stream events published
    # before anyone listens are dropped (Hatchet's docs). Snapshots are
    # cumulative, so a subscriber that is still late loses nothing but time.
    import asyncio
    await asyncio.sleep(0.5)
    return await ops.generate(runtime, input.answer_id, snapshot)


# --- evaluation --------------------------------------------------------------------------------

class EvalInput(BaseModel):
    split: str = "dev"
    space: str | None = None
    profile: str = "default"


@hatchet.task(name="zara-eval", input_validator=EvalInput, on_crons=["40 16 * * 1"],  # Mon 08:40 PST
              execution_timeout=timedelta(minutes=30), retries=0)
async def evaluate(input: EvalInput, ctx: Context) -> dict:
    from zara.evals import run_eval
    return await run_eval(rt(ctx), split=input.split, space=input.space, profile=input.profile)


MAIN = [ingest, embed_sweep, site_build, doc_staleness, evaluate]
CPU = [embed_batch, generate]
