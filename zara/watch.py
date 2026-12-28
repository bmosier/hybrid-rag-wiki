"""zara-watch: notice that a source changed, and start an ingest.

A small long-running process, NOT a Hatchet cron (ADR 0001): a five-minute
cron is 288 runs a day on the lab's shared broker -- +50 % -- to find nothing
on 287 of them. This polls with `git ls-remote` (one ref lookup), and a
Hatchet run exists only when something actually changed.

It triggers Hatchet DIRECTLY. The `zara.source.<id>.changed` event it
publishes is the record, not the trigger: with NATS down the lab still gets
its wiki updated, it just loses the history line.

It also live-tails `lab.git.<owner>.<repo>.push` on the lab spine for the day
Gitea's webhook is configured (there are none today). The poll stays the
durable path; the tail only makes it faster.

Its own health is `zara.source.polled_at`, which the API turns into a 503 at
/healthz/ingest when it goes stale -- the lab's watch-for-absence pattern.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

from zara.events import token
from zara.runtime import Runtime

log = logging.getLogger("zara.watch")

POLL_S = int(os.environ.get("ZARA_POLL_S", "120"))
RETRIGGER_S = int(os.environ.get("ZARA_RETRIGGER_S", "900"))


def _repo_of(uri: str) -> str | None:
    """gitea@host:owner/repo.git or https://host/owner/repo.git → owner/repo"""
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", uri)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


class Watcher:
    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.triggered: dict[str, tuple[str, float]] = {}
        self.poll_now = asyncio.Event()
        self.last_fail_event: dict[str, float] = {}

    async def trigger(self, source_id: str, head: str, watermark: str | None, why: str) -> None:
        from zara.hatchet_app.workflows import IngestInput, ingest
        ref = await ingest.aio_run_no_wait(IngestInput(source_id=source_id, reason=why))
        self.triggered[source_id] = (head, time.monotonic())
        log.info("ingest %s triggered for %s at %s (%s)", ref.workflow_run_id, source_id, head[:10], why)
        await self.rt.events.publish(f"source.{token(source_id)}.changed", {
            "source": source_id, "from": watermark, "to": head, "why": why,
            "hatchet_run_id": ref.workflow_run_id})

    async def poll(self, source_id: str, why: str = "poll") -> None:
        git = self.rt.git(source_id)
        try:
            head = await asyncio.wait_for(asyncio.to_thread(git.remote_head), 60)
        except Exception as exc:  # noqa: BLE001
            async with self.rt.pool.acquire() as conn:
                await conn.execute("UPDATE zara.source SET poll_error=$2 WHERE id=$1", source_id, repr(exc)[:500])
            now = time.monotonic()
            if now - self.last_fail_event.get(source_id, 0) > 1800:
                self.last_fail_event[source_id] = now
                await self.rt.events.publish(f"source.{token(source_id)}.poll-failed",
                                             {"source": source_id, "error": repr(exc)[:300]})
            log.warning("poll %s failed: %r", source_id, exc)
            return
        async with self.rt.pool.acquire() as conn:
            cfg = self.rt.cfg.source(source_id)
            await conn.execute(
                """INSERT INTO zara.source (id, uri, ref, web_url, head_sha, polled_at, poll_error)
                   VALUES ($1,$2,$3,$4,$5,now(),NULL)
                   ON CONFLICT (id) DO UPDATE SET head_sha=EXCLUDED.head_sha, polled_at=now(), poll_error=NULL""",
                source_id, cfg.uri, cfg.ref, cfg.web_url, head)
            watermark = await conn.fetchval("SELECT watermark_sha FROM zara.source WHERE id=$1", source_id)
        if head == watermark:
            return
        last = self.triggered.get(source_id)
        if last and last[0] == head and time.monotonic() - last[1] < RETRIGGER_S:
            return   # an ingest for this head is queued or running; retry only after a while
        await self.trigger(source_id, head, watermark, why)

    async def on_push(self, msg) -> None:
        """lab.git.<owner>.<repo>.push → poll that source now."""
        try:
            parts = msg.subject.split(".")
            repo = f"{parts[2]}/{parts[3]}".lower()
        except Exception:  # noqa: BLE001
            return
        for s in self.rt.cfg.sources:
            if _repo_of(s.uri) == repo:
                log.info("push event for %s", s.id)
                self.poll_now.set()

    async def run(self) -> None:
        if self.rt.events.configured:
            try:
                await self.rt.events.subscribe(self.rt.cfg.lab_git_subject, self.on_push)
            except Exception as exc:  # noqa: BLE001 -- the poll is the durable path
                log.warning("lab.git tail unavailable: %r", exc)
        while True:
            for s in self.rt.cfg.sources:
                await self.poll(s.id)
            try:
                await asyncio.wait_for(self.poll_now.wait(), POLL_S)
            except asyncio.TimeoutError:
                pass
            self.poll_now.clear()


async def amain() -> None:
    rt = await Runtime(name="watch", pool_max=2).start()
    try:
        await Watcher(rt).run()
    finally:
        await rt.close()


def main() -> None:
    logging.basicConfig(level=os.environ.get("ZARA_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
