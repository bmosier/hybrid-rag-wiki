from zara.literals import extract, numbers


def kinds(text):
    return {(l.kind, l.norm) for l in extract(text)}


def test_addresses_are_matched_whole():
    k = kinds("The router is 192.0.2.1 and Hatchet is 192.0.2.10:7077 on 192.0.2.0/24.")
    assert ("ip", "192.0.2.1") in k
    assert ("ip", "192.0.2.10:7077") in k and ("ip", "192.0.2.10") in k
    assert ("ip", "192.0.2.0/24") in k
    # 192.0.2.1 must not be found inside .10 -- equality, not substring
    assert sum(1 for kind, n in k if n == "192.0.2.1") == 1


def test_identifiers():
    k = kinds("LXC 101 serves workflows.example.internal; KV_APP_STATE and APP_EVENTS; fn/guest_state_watch; "
              "ops-patch.timer; /etc/app-events.conf; lab/hatchet/README.md; v0.98.9; known-issues #23")
    assert ("guest", "guest:101") in k
    assert ("host", "workflows.example.internal") in k
    assert ("const", "KV_APP_STATE") in k and ("const", "APP_EVENTS") in k
    assert ("fn", "fn/guest_state_watch") in k
    assert ("unit", "ops-patch.timer") in k
    assert ("path", "/etc/app-events.conf") in k
    assert ("repo_path", "lab/hatchet/README.md") in k          # case kept: paths are case-sensitive
    assert ("version", "v0.98.9") in k
    assert ("issue", "known-issues#23") in k


def test_prose_is_not_a_literal():
    k = kinds("a read-only, end-to-end check written in 2026 against the (see) path")
    assert not k


def test_subject_with_placeholders():
    k = kinds("publishes lab.status.probe.<endpoint>.<up|down> on the spine")
    assert ("subject", "lab.status.probe.<endpoint>.<up|down>") in k


def test_numbers_survive_sentence_punctuation():
    assert numbers("port 5433. And 7.34%, 4G, 720h.") >= {"5433", "7.34%", "4g", "720h"}
    assert "2" not in numbers("phase 2 of 3")          # list numbering is not a claim
