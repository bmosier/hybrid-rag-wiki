"""The one Hatchet client, and the cron story.

Tenant `wiki` on the lab's engine (CT 101): the token encodes the
tenant and the gRPC address, so nothing here names either. The engine's gRPC
is plaintext on the LAN (the lab's compose sets SERVER_GRPC_INSECURE), which
is why the environment sets HATCHET_CLIENT_TLS_STRATEGY=none.

Hatchet evaluates every cron expression in UTC and takes no timezone
(infra-docs functions/client.py tells the whole story). Schedules here are
written in UTC and commented with the Pacific time they are meant to land at.
"""

from __future__ import annotations

from hatchet_sdk import Hatchet

hatchet = Hatchet()
