from zara.corpus import lifecycle as L


def st(text, lenient=True):
    m = L.state_of(text, lenient=lenient)
    return m.state if m else None


def test_catalogue_descriptions():
    assert st("**RETIRED 2026-08-19** — the legacy worker's design; reasoning + reversal only") == "retired"
    assert st("**PLANNED 2026-09-20, NOTHING BUILT** — long-running agent jobs") == "planned"
    assert st("**BUILT 2026-09-16, WORKING END TO END 2026-09-20** — Remote Control") == "live"
    assert st("**DEMO BUILT 2026-09-14**, production tier NOT built") == "live"
    assert st("**shelved 2026-08-03, never built** — reasoning only") == "never-built"
    assert st("**NOT BUILT — a shopping list.**") == "planned"
    assert st("decommissioned — reversal only") == "retired"
    assert st("VM 304, stashed — history only") == "stopped"
    assert st("**Ships MODE=plan — arming waits on the failover test**") == "disarmed"
    # HOST_MODE=plan is about one knob, not the whole subject
    assert st("patching in waves; why the host is held at `HOST_MODE=plan`") is None
    # superseded is a doc notice, never a subject state
    assert st("**superseded for VPN** by tunnel-migration.md") is None


def test_head_reads_only_declarations():
    # a running service whose line five mentions a decommissioning
    head = ["# Fileserver — read-only SMB shares", "", "CT 204, running.",
            "Shares the archives that the legacy worker wrote before it was decommissioned."]
    assert L.head_state("Fileserver — read-only SMB shares", head) is None
    assert L.head_state("Plan", ["# Plan", "**PLANNED 2026-09-18, NOTHING BUILT.**"]).state == "planned"
    assert L.head_state("pcap ring — DECOMMISSIONED", []).state == "retired"


def test_rows():
    assert L.row_state({"id": "301", "state": "stop", "role": "RETIRED 2026-08-19. NEUTRALISED"}, "301").state == "retired"
    assert L.row_state({"host": "archiver.example.internal", "note": "RETIRED 2026-08-19 -- legacy"},
                       "archiver.example.internal").state == "retired"
    assert L.row_state({"id": "401", "state": "NEVER BUILT"}, "401").state == "never-built"
    assert L.row_state({"id": "101", "state": "run", "role": "NATS + Hatchet"}, "101").state == "live"
    assert L.row_state({"what": "pcap ring (RETIRED)"}, "pcap ring (RETIRED)").state == "retired"
    # a marker deep in a long note is about something else
    long_note = "PostgreSQL 18 + Adminer. " + "x " * 60 + "the RETIRED postgres-01 is gone"
    assert L.row_state({"id": "201", "state": "run", "role": long_note}, "201").state == "live"


def test_tiers_and_offsets():
    assert L.tier("retired", "current") == "history"
    assert L.tier("resolved", "current") == "history"
    assert L.tier("live", "superseded") == "excluded"
    assert L.tier("planned", "stale") == "main"
    assert L.delta("planned", "stale") == L.SUBJECT_DELTA["planned"] + L.DOC_DELTA["stale"]
    assert L.delta("live", "current") == 0
