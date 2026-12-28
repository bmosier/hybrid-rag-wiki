"""Doc state: is the document still true? Derived, never typed.

The freshness vocabulary mirrors infra-docs's expiries.tsv `source` column,
deliberately -- a date somebody typed is the weakest kind of fact, so most
documents carry a way of ASKING rather than a date (wiki-search-plan §3).

| freshness            | resolver                                                    |
|----------------------|-------------------------------------------------------------|
| never (default)      | current. Reasoning does not decay                           |
| git:<p>[,<p>]        | stale when a named path changed after `verified`            |
| registry:<id>        | stale when that registry row changed after `verified`       |
| static               | verified + max_age_days: notice at 80 %, stale past it      |
| covered:<path>       | superseded; the successor is linked                         |
| probe:<fn>           | unknown -- reading a function's spine events needs LAB_EVENTS read access this project was deliberately not given |

`unknown` is REPORTED, not skipped -- inherited from fn/expiry_watch, where a
`static` row with no date is a finding rather than a blank.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass
class DocState:
    state: str
    why: str
    superseded_by: str | None = None


def _as_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def resolve(front: dict, *, path_changed_at: dict[str, str] | None = None,
            registry_row_changed_at: dict[str, str] | None = None,
            superseded_by_text: bool = False, today: date | None = None) -> DocState:
    """Resolve one document's state from its front matter and git facts.

    ``path_changed_at``        repo path → last commit date (ISO) touching it
    ``registry_row_changed_at`` registry row key → last blame date of its line
    """
    today = today or date.today()
    freshness = str(front.get("freshness") or "never").strip()
    verified = _as_date(front.get("verified"))

    if front.get("superseded_by"):
        succ = str(front["superseded_by"])
        return DocState("superseded", f"superseded by {succ} (front matter)", succ)
    if freshness.startswith("covered:"):
        succ = freshness.split(":", 1)[1]
        return DocState("superseded", f"covered by {succ}", succ)

    if freshness == "never":
        if superseded_by_text:
            return DocState("notice", "the catalogue or the document says it is partly superseded; "
                                      "read the successor before acting on it")
        return DocState("current", "freshness: never -- reasoning, not measurements")

    if freshness == "static":
        max_age = front.get("max_age_days")
        if verified is None:
            return DocState("unknown", "freshness: static with no `verified` date")
        if not max_age:
            return DocState("unknown", "freshness: static with no `max_age_days`")
        age = (today - verified).days
        if age > int(max_age):
            return DocState("stale", f"verified {verified}, {age} days ago; max age {max_age}")
        if age > 0.8 * int(max_age):
            return DocState("notice", f"verified {verified}, {age} of {max_age} days")
        return DocState("current", f"verified {verified}, {age} of {max_age} days")

    if freshness.startswith("git:"):
        if verified is None:
            return DocState("unknown", f"{freshness} with no `verified` date")
        paths = [p.strip() for p in freshness[4:].split(",") if p.strip()]
        changed = []
        for p in paths:
            when = _as_date((path_changed_at or {}).get(p))
            if when is None:
                return DocState("unknown", f"{p} is not in the source tree")
            if when > verified:
                changed.append(f"{p} ({when})")
        if changed:
            return DocState("stale", f"changed since verified {verified}: " + ", ".join(changed))
        return DocState("current", f"no change to {', '.join(paths)} since {verified}")

    if freshness.startswith("registry:"):
        if verified is None:
            return DocState("unknown", f"{freshness} with no `verified` date")
        key = freshness.split(":", 1)[1].strip()
        when = _as_date((registry_row_changed_at or {}).get(key))
        if when is None:
            return DocState("unknown", f"registry row {key!r} not found")
        if when > verified:
            return DocState("stale", f"registry row {key} changed {when}, after verified {verified}")
        return DocState("current", f"registry row {key} unchanged since {verified}")

    if freshness.startswith("probe:"):
        return DocState("unknown", f"{freshness}: probe sources read the lab's event history, "
                                   "which this project has no credential for")

    return DocState("unknown", f"unrecognised freshness {freshness!r}")
