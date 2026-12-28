"""Run a worker pool: `python -m zara.hatchet_app.worker main|cpu`.

Two pools from one image, like the lab's functions tier:

  main  slots 6 -- ingest, site builds, staleness, evaluation, the sweep
  cpu   slots 1 -- embedding batches and chat generation, one at a time,
                   so a CPU-bound model never competes with in-process ONNX
                   under the guest's cpulimit (ADR 0001)

Registering a workflow is an explicit line in workflows.MAIN / CPU: a task
dropped into the package does not start running on the next deploy without
appearing in a diff.
"""

from __future__ import annotations

import logging
import os
import sys

from zara.hatchet_app.client import hatchet
from zara.hatchet_app import workflows as W
from zara.runtime import Runtime


def main() -> None:
    logging.basicConfig(level=os.environ.get("ZARA_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    pool = sys.argv[1] if len(sys.argv) > 1 else "main"
    slots = int(os.environ.get("ZARA_WORKER_SLOTS", "6" if pool == "main" else "1"))
    runs = W.MAIN if pool == "main" else W.CPU

    async def lifespan():
        rt = await Runtime(name=f"worker-{pool}", pool_max=4 if pool == "main" else 2).start()
        try:
            yield {"rt": rt}
        finally:
            await rt.close()

    worker = hatchet.worker(f"zara-{pool}", slots=slots, workflows=runs, lifespan=lifespan)
    worker.start()


if __name__ == "__main__":
    main()
