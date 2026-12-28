"""Configuration: one YAML file for shape, environment variables for secrets.

The YAML (``ZARA_CONFIG``, default ``/etc/zara/zara.yaml``, else
``./zara.yaml``) says what exists -- sources, model bindings, weights. Secrets
never appear in it: every credential is named by the environment variable
that holds it (``dsn_env``, ``token_env``, ``api_key_env``), so the file can be
committed as an example and diffed in review.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from zara.corpus.source import SourceConfig


@dataclass
class SpaceConfig:
    id: str
    provider: str                 # fastembed | openai | hash
    model: str = ""
    dims: int = 384
    query_prefix: str = ""
    doc_prefix: str = ""
    base_url: str | None = None
    api_key_env: str | None = None
    max_tokens: int = 512
    batch: int = 32
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelConfig:
    provider: str = "none"        # none | openai | fastembed
    model: str = ""
    base_url: str | None = None
    api_key_env: str | None = None
    context_tokens: int = 8192
    max_output_tokens: int = 700
    temperature: float = 0.2
    concurrency: int = 1
    timeout_s: float = 300.0
    flavor: str = "cohere"        # rerank response shape: cohere | tei
    extra_body: dict[str, Any] = field(default_factory=dict)


@dataclass
class Profile:
    """Fusion weights and limits. Defaults from ADR 0001; tuned only by the eval set."""

    lexical: float = 1.0
    dense: float = 1.0
    literal: float = 1.5          # applied only when the query contains a typed literal
    entities: float = 0.5         # linked entities and one typed hop
    k: int = 60
    n_lexical: int = 50
    n_dense: int = 50
    n_literal: int = 20
    n_entities: int = 20
    per_doc_cap: int = 3
    rerank_top: int = 30
    dense_floor: float = 0.62     # bge-small cosine; a different space wants its own
    ctx_sources: int = 6          # answer context: at most this many sources…
    ctx_tokens: int = 1500        # …and this many source tokens (CPU prefill, ADR 0001)


@dataclass
class Config:
    database_dsn_env: str = "ZARA_DATABASE_URL"
    pool_max: int = 5
    data_dir: Path = Path("/var/lib/zara")
    sources: list[SourceConfig] = field(default_factory=list)
    spaces: list[SpaceConfig] = field(default_factory=list)
    default_space: str | None = None
    rerank: ModelConfig = field(default_factory=ModelConfig)
    chat: ModelConfig = field(default_factory=ModelConfig)
    contextualize: ModelConfig = field(default_factory=ModelConfig)
    profiles: dict[str, Profile] = field(default_factory=lambda: {"default": Profile()})
    nats_url_env: str = "ZARA_NATS_URL"
    nats_user_env: str = "ZARA_NATS_USER"
    nats_password_env: str = "ZARA_NATS_PASSWORD"
    stream: str = "ZARA_EVENTS"
    subject_prefix: str = "zara"
    lab_prefix: str = "lab.wiki"
    lab_git_subject: str = "lab.git.*.*.push"
    site_title: str = "Hybrid RAG Wiki"
    site_base_url: str = ""
    ask_rate_per_min: int = 6
    max_query_chars: int = 500

    @property
    def dsn(self) -> str | None:
        return os.environ.get(self.database_dsn_env)

    def source(self, source_id: str) -> SourceConfig:
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(f"no source {source_id!r} in config")

    def space(self, space_id: str) -> SpaceConfig:
        for s in self.spaces:
            if s.id == space_id:
                return s
        raise KeyError(f"no embedding space {space_id!r} in config")

    @property
    def site_dir(self) -> Path:
        return self.data_dir / "site"

    @property
    def sources_dir(self) -> Path:
        return self.data_dir / "sources"

    @property
    def models_dir(self) -> Path:
        # The image bakes the default embedding model under /opt/models so a
        # HuggingFace outage is not a lab outage (wiki-search-plan §4.3).
        return Path(os.environ.get("ZARA_MODELS_DIR", str(self.data_dir / "models")))


def _model(d: dict | None) -> ModelConfig:
    return ModelConfig(**(d or {}))


def load(path: str | Path | None = None) -> Config:
    path = path or os.environ.get("ZARA_CONFIG")
    if path is None:
        for cand in ("/etc/zara/zara.yaml", "zara.yaml"):
            if Path(cand).exists():
                path = cand
                break
    raw: dict[str, Any] = {}
    if path and Path(path).exists():
        raw = yaml.safe_load(Path(path).read_text()) or {}

    db = raw.get("database", {})
    models = raw.get("models", {})
    nats = raw.get("nats", {})
    site = raw.get("site", {})
    api = raw.get("api", {})
    search = raw.get("search", {})

    cfg = Config(
        database_dsn_env=db.get("dsn_env", "ZARA_DATABASE_URL"),
        pool_max=int(db.get("pool_max", 5)),
        data_dir=Path(os.environ.get("ZARA_DATA_DIR", raw.get("data_dir", "/var/lib/zara"))),
        sources=[SourceConfig(**s) for s in raw.get("sources", [])],
        spaces=[SpaceConfig(**s) for s in models.get("spaces", [])],
        default_space=models.get("default_space"),
        rerank=_model(models.get("rerank")),
        chat=_model(models.get("chat")),
        contextualize=_model(models.get("contextualize")),
        nats_url_env=nats.get("url_env", "ZARA_NATS_URL"),
        nats_user_env=nats.get("user_env", "ZARA_NATS_USER"),
        nats_password_env=nats.get("password_env", "ZARA_NATS_PASSWORD"),
        stream=nats.get("stream", "ZARA_EVENTS"),
        subject_prefix=nats.get("subject_prefix", "zara"),
        lab_prefix=nats.get("lab_prefix", "lab.wiki"),
        lab_git_subject=nats.get("lab_git_subject", "lab.git.*.*.push"),
        site_title=site.get("title", "Hybrid RAG Wiki"),
        site_base_url=site.get("base_url", ""),
        ask_rate_per_min=int(api.get("ask_rate_per_min", 6)),
        max_query_chars=int(api.get("max_query_chars", 500)),
    )
    profiles = search.get("profiles")
    if profiles:
        cfg.profiles = {name: Profile(**p) for name, p in profiles.items()}
    if not cfg.spaces:
        cfg.spaces = [SpaceConfig(id="hash-256", provider="hash", dims=256)]
    if cfg.default_space is None:
        cfg.default_space = cfg.spaces[0].id
    return cfg
