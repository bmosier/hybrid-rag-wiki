"""NATS: the record of everything the platform does.

Two rules, both from the architecture review (ADR 0001):

* **Events are the record, never the control path.** Nothing here triggers
  work -- the watcher triggers Hatchet directly -- so a NATS outage costs
  history, never an ingest. Publishing is best-effort with a two-second
  ceiling and a failure counter; nothing waits on it.
* **A private inbox.** Every NATS user in this lab shares one account, so a
  client subscribed to ``_INBOX.>`` would receive other clients' replies --
  including the lab bridge's LAB_EVENTS deliveries this project was
  deliberately given no credential to read. Replies come to ``_INBOX_zara``.

Subjects: ``zara.<domain>.<entity>.<detail>``, past tense, JSON
``{id, ts, source, data}`` -- the lab's own taxonomy rules plus an ``id``,
which doubles as the JetStream ``Nats-Msg-Id`` so a retried publish is
stored once. A thin slice goes to the lab's spine as ``lab.wiki.*``.
docs/events.md is the catalogue: subjects are an interface.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid

from zara.config import Config
from zara.util import iso

log = logging.getLogger("zara.events")

INBOX_PREFIX = "_INBOX_zara"
_TOKEN = re.compile(r"[^A-Za-z0-9_-]+")


def token(s: str) -> str:
    """A safe subject token: ``infra-docs`` stays, ``a.b/c`` becomes ``a-b-c``."""
    return _TOKEN.sub("-", str(s)).strip("-") or "x"


class Events:
    def __init__(self, cfg: Config, source: str = "hybrid-rag-wiki") -> None:
        self.cfg = cfg
        self.source = source
        self.url = os.environ.get(cfg.nats_url_env)
        self.user = os.environ.get(cfg.nats_user_env)
        self.password = os.environ.get(cfg.nats_password_env)
        self._nc = None
        self._js = None
        self._lock = asyncio.Lock()
        self.published = 0
        self.failures = 0
        self.last_error: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.url)

    async def _connect(self):
        if self._nc is not None and self._nc.is_connected:
            return self._js
        async with self._lock:
            if self._nc is not None and self._nc.is_connected:
                return self._js
            import nats
            self._nc = await nats.connect(
                self.url, user=self.user, password=self.password, name=f"zara/{self.source}",
                inbox_prefix=INBOX_PREFIX.encode(), connect_timeout=2,
                max_reconnect_attempts=-1, reconnect_time_wait=2, allow_reconnect=True)
            self._js = self._nc.jetstream()
            return self._js

    async def publish(self, suffix: str, data: dict, *, lab: bool = False,
                      event_id: str | None = None) -> bool:
        """Publish ``zara.<suffix>`` (or ``lab.wiki.<suffix>``). Never raises."""
        if not self.configured:
            return False
        subject = f"{self.cfg.lab_prefix if lab else self.cfg.subject_prefix}.{suffix}"
        eid = event_id or str(uuid.uuid4())
        body = json.dumps({"id": eid, "ts": iso(), "source": self.source, "data": data},
                          default=str).encode()
        try:
            js = await asyncio.wait_for(self._connect(), 2)
            await asyncio.wait_for(js.publish(subject, body, headers={"Nats-Msg-Id": eid}), 2)
            self.published += 1
            return True
        except Exception as exc:  # noqa: BLE001 -- telemetry must never fail the work
            self.failures += 1
            self.last_error = f"{subject}: {exc!r}"[:300]
            log.warning("publish %s failed: %r", subject, exc)
            return False

    async def subscribe(self, subject: str, handler) -> None:
        """A core-NATS live tail (``lab.git.>``, ``zara.>``). Not durable, on purpose:
        the watcher's poll is the durable path; a tail only makes it faster."""
        await self._connect()
        await self._nc.subscribe(subject, cb=handler)

    async def close(self) -> None:
        if self._nc is not None:
            try:
                await self._nc.drain()
            except Exception:  # noqa: BLE001
                pass
            self._nc = None
