"""Entities and aliases from a registry, mentions from chunks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from zara import literals
from zara.corpus import lifecycle

# Registry section → entity kind. Sections not listed keep their own name.
SECTION_KIND = {
    "guests": "guest",
    "routes": "route",
    "devtools": "tool",
    "storage": "mount",
    "net": "iface",
    "paths": "config",
    "postgres": "database",
    "reserved": "reserved",
    "access": "access",
}

# Bare names that are ORDINARY WORDS link only when qualified or
# code-formatted (ADR 0001): an edge from every "functions" to CT 101 would
# make the graph useless and the answers wrong.
#
# Product names are deliberately NOT here. "postgres", "gitea", "hatchet"
# in this corpus almost always mean the deployment's instance of that
# thing, and the guest, route and database that share the name all belong to
# one service -- so linking them is right, and a strict alias for "postgres"
# once made "where does postgres live" pin the card of the default `postgres`
# DATABASE instead of the Postgres service on CT 201.
COMMON_WORDS = {
    "agent", "functions", "ops", "database", "access", "host", "net", "paths", "storage",
    "backups", "monitoring", "patching", "randomness", "ids", "disruption", "metrics", "mount",
    "id", "what", "target", "addr", "iface", "db", "any lxc", "workstation repo", "dash",
    "status", "files", "events", "hook", "claude", "jobs", "wiki", "cert", "vault", "va", "fn",
}


@dataclass
class EntitySpec:
    kind: str
    key: str
    name: str
    state: str | None = None
    attrs: dict = field(default_factory=dict)
    aliases: dict[str, bool] = field(default_factory=dict)   # alias → strict
    chunk_row_key: tuple[str, str] | None = None             # (section, row_key) of the defining row
    refs: list[tuple[str, str, str]] = field(default_factory=list)  # (column, literal kind, norm)


def _alias(spec: EntitySpec, alias: str, strict: bool | None = None) -> None:
    a = alias.strip().lower()
    if len(a) < 2:
        return
    if strict is None:
        strict = len(a) < 4 or a in COMMON_WORDS or a.isdigit()
    spec.aliases[a] = spec.aliases.get(a, True) and strict


def registry_entities(sections: list) -> list[EntitySpec]:
    """One entity per registry row. ``sections`` are parsed TSV sections."""
    out: list[EntitySpec] = []
    for sec in sections:
        if sec.kind != "tsv-table":
            continue
        kind = SECTION_KIND.get(sec.title, sec.title)
        for row in sec.rows:
            key = row.key
            f = row.fields
            st = lifecycle.row_state(f, key)
            spec = EntitySpec(kind=kind, key=key, name=key,
                              state=st.state if st and st.state in lifecycle.SUBJECT_STATES else None,
                              attrs=dict(f), chunk_row_key=(sec.title, key))
            if kind == "guest":
                spec.name = f.get("name") or key
                gk = "VM" if f.get("kind") == "vm" else "LXC"
                _alias(spec, f"{gk} {key}", strict=False)
                _alias(spec, f"CT {key}", strict=False)
                if spec.name and spec.name != "-":
                    _alias(spec, spec.name)
                addr = (f.get("addr") or "").split()[0] if f.get("addr") else ""
                if literals.PATTERNS[0][1].fullmatch(addr or "-"):
                    _alias(spec, addr, strict=False)
            elif kind == "route":
                _alias(spec, key, strict=False)
                # The first label names the thing people say: postgres.example.internal
                # → "postgres", git.example.internal → "git". The route's service
                # is then what "where does postgres live" pins as its card.
                label = key.split(".", 1)[0]
                if label and label != key:
                    _alias(spec, label)
            elif kind == "mount":
                _alias(spec, key, strict=False)
                tail = key.rstrip("/").rsplit("/", 1)[-1]
                if tail and "-" in tail:
                    _alias(spec, tail, strict=False)    # archive-lv, fast-lv
                if f.get("mount") == "vg0/data" or key == "vg0/data":
                    _alias(spec, "vg0/data", strict=False)
            elif kind == "iface":
                _alias(spec, key, strict=not re.search(r"\d", key))
            elif kind == "database":
                spec.name = f"{key} (database)"
                for name in re.split(r"[,\s]+", key):
                    if name:
                        _alias(spec, f"{name} database", strict=False)
                        _alias(spec, f"{name} db", strict=False)
                        _alias(spec, name, strict=True)
            else:
                _alias(spec, key)
            for col, val in f.items():
                if col == sec.header[0] if sec.header else False:
                    continue
                for lit in literals.extract(val or ""):
                    if lit.kind in ("ip", "guest", "host", "repo_path"):
                        spec.refs.append((col, lit.kind, lit.norm))
            out.append(spec)
    return out


# --- mentions ------------------------------------------------------------------

@dataclass
class Gazetteer:
    """Alias → entity ids, compiled into one regex, longest alias first."""

    loose: dict[str, list[int]]
    strict: dict[str, list[int]]
    _rx: re.Pattern[str] | None = None
    _strict_rx: re.Pattern[str] | None = None

    def compile(self) -> "Gazetteer":
        def rx(words: list[str]) -> re.Pattern[str] | None:
            if not words:
                return None
            words = sorted(set(words), key=len, reverse=True)
            alt = "|".join(re.escape(w) for w in words)
            return re.compile(rf"(?<![\w./-])(?:{alt})(?![\w/-]|\.\w)", re.I)
        self._rx = rx(list(self.loose))
        self._strict_rx = rx(list(self.strict))
        return self

    def find(self, text: str) -> dict[int, int]:
        """entity id → count. Strict aliases count only inside backticks."""
        hits: dict[int, int] = {}
        if self._rx is not None:
            for m in self._rx.finditer(text):
                for eid in self.loose.get(m.group(0).lower(), []):
                    hits[eid] = hits.get(eid, 0) + 1
        if self._strict_rx is not None:
            for span in re.finditer(r"`([^`\n]{1,60})`", text):
                inner = span.group(1).strip().lower()
                for eid in self.strict.get(inner, []):
                    hits[eid] = hits.get(eid, 0) + 1
        return hits


def subject_family(norm: str) -> str:
    """lab.status.gatus.<endpoint>.<up|down> → lab.status.gatus; "lab.>" → "" (too broad to be a thing)."""
    parts = [p for p in norm.split(".") if p and not p.startswith("<") and p not in ("*", ">")]
    return ".".join(parts[:3]) if len(parts) >= 2 else ""
