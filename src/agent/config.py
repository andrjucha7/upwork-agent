"""Typed configuration, loaded once at startup.

Everything the agent needs comes from here. No scattered os.getenv calls elsewhere.
"""

from __future__ import annotations

import os
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

# The repo root, which is where config/, context/, prompts/ and migrations/ live.
# parents[2] is correct for a source checkout (src/agent/config.py -> repo root) and
# for an editable install, but NOT for an installed wheel, where this file sits in
# site-packages/agent/ and parents[2] lands in the interpreter's lib directory. The
# Docker image installs non-editable, so it sets AGENT_ROOT explicitly.
ROOT = Path(os.environ.get("AGENT_ROOT") or Path(__file__).resolve().parents[2])
CONFIG_DIR = ROOT / "config"
CONTEXT_DIR = ROOT / "context"
PROMPTS_DIR = ROOT / "prompts"
MIGRATIONS_DIR = ROOT / "migrations"

UPWORK_MCP_URL = "https://mcp.upwork.com/mcp"


# --------------------------------------------------------------- settings.yaml


class RunSettings(BaseModel):
    daily_job_cap: int = 30
    score_threshold: int = 7
    max_proposals_per_day: int = 12
    fetch_detail_for_scores_above: int = 5
    dry_run_default: bool = False


class ModelSettings(BaseModel):
    scoring: str = "claude-haiku-4-5"
    profile_analyzer: str = "claude-haiku-4-5"
    proposal: str = "claude-opus-5"
    scoring_batch_size: int = 10


class ConnectsSettings(BaseModel):
    track_only: bool = True
    cost_per_connect_usd: float = 0.15
    warn_monthly_spend_above_usd: float = 200


class SubmissionSettings(BaseModel):
    """The kill switch and budget for the one write this agent may perform.

    `enabled` defaults to False so a fresh checkout or a freshly provisioned VPS
    cannot submit anything until someone turns it on deliberately. The daily caps
    are the backstop against a mis-tap or a runaway loop: Accept submits in one tap
    by the operator's choice, so there is no second confirmation to catch a mistake.
    """

    enabled: bool = False
    max_per_day: int = 10
    max_connects_per_day: int = 60


class DigestSettings(BaseModel):
    channel: Literal["telegram", "none"] = "telegram"
    send_at: str = "07:00"
    include_draft_inline: bool = True
    max_jobs: int = 15


class Settings(BaseModel):
    run: RunSettings = Field(default_factory=RunSettings)
    models: ModelSettings = Field(default_factory=ModelSettings)
    connects: ConnectsSettings = Field(default_factory=ConnectsSettings)
    submission: SubmissionSettings = Field(default_factory=SubmissionSettings)
    digest: DigestSettings = Field(default_factory=DigestSettings)
    rubric_version: int = 1


# --------------------------------------------------------------- searches.yaml


class SearchDefaults(BaseModel):
    verified_payment_only: bool = True
    sort: str = "recency"
    limit: int = 4
    max_pages: int = 1
    proposals_max: int | None = 30


class Search(BaseModel):
    name: str
    query: str
    enabled: bool = True
    priority: int = 2
    limit: int | None = None
    max_pages: int | None = None
    job_type: str | None = None
    experience_level: str | None = None
    budget_min: float | None = None
    proposals_max: int | None = None
    client_hires_min: int | None = None
    notes: str | None = None

    def params(self, defaults: SearchDefaults) -> dict[str, Any]:
        """Build the find_jobs `params` payload, applying defaults."""
        p: dict[str, Any] = {
            "query": self.query,
            "limit": self.limit or defaults.limit,
            "sort": defaults.sort,
        }
        if defaults.verified_payment_only:
            p["verified_payment_only"] = True
        pm = self.proposals_max if self.proposals_max is not None else defaults.proposals_max
        if pm is not None:
            p["proposals_max"] = pm
        for key in ("job_type", "experience_level", "budget_min", "client_hires_min"):
            if (val := getattr(self, key)) is not None:
                p[key] = val
        return p


class SearchConfig(BaseModel):
    defaults: SearchDefaults = Field(default_factory=SearchDefaults)
    searches: list[Search] = Field(default_factory=list)

    def enabled(self) -> list[Search]:
        return sorted(
            (s for s in self.searches if s.enabled),
            key=lambda s: (s.priority, s.name),
        )


# ------------------------------------------------------------ preferences.yaml
# Loaded as a plain dict: the prefilter and the scorer read it, and the shape is
# expected to keep changing as the operator tunes it. Typing it would mean editing
# Python every time a penalty is added.


class Preferences(BaseModel):
    rate: dict[str, Any] = Field(default_factory=dict)
    bootstrap: dict[str, Any] = Field(default_factory=dict)
    engagement: dict[str, Any] = Field(default_factory=dict)
    client: dict[str, Any] = Field(default_factory=dict)
    availability: dict[str, Any] = Field(default_factory=dict)
    hard_excludes: list[Any] = Field(default_factory=list)
    soft_penalties: dict[str, Any] = Field(default_factory=dict)

    @property
    def bootstrap_active(self) -> bool:
        b = self.bootstrap
        if not b.get("enabled"):
            return False
        return int(b.get("contracts_won", 0)) < int(b.get("disable_after_contracts", 0))

    @property
    def hourly_floor(self) -> float:
        if self.bootstrap_active:
            return float(self.bootstrap.get("hourly_floor", 0))
        return float(self.rate.get("hourly_min", 0))

    @property
    def fixed_floor(self) -> float:
        if self.bootstrap_active:
            return float(self.bootstrap.get("fixed_floor", 0))
        return float(self.rate.get("fixed_min", 0))

    def excluded_keywords(self) -> list[str]:
        for item in self.hard_excludes:
            if isinstance(item, dict) and "keywords" in item:
                return [k.lower() for k in item["keywords"]]
        return []


# ---------------------------------------------------------------- environment


class Env(BaseModel):
    database_url: str
    anthropic_api_key: str
    # Identity-linked API keys must name the workspace the request acts in, or the
    # API rejects every call with `workspace_id_required`. Plain workspace keys
    # carry that scope already and need this unset.
    anthropic_workspace_id: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    upwork_org_uid: str | None = None
    oauth_callback_port: int = 8765
    # Interface the one-shot OAuth callback listener binds. Loopback is right on a
    # workstation. In a container it must be 0.0.0.0: Docker publishes a port by DNAT
    # to the container's eth0 address, so a server on the container's own loopback is
    # unreachable from the published port. That is not an exposure as long as the host
    # side publishes to 127.0.0.1 (see docs/deploy-vps.md §5).
    oauth_callback_bind: str = "127.0.0.1"


def _require(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(
            f"{name} is not set. Copy .env.example to .env and fill it in."
        )
    return val


# ------------------------------------------------------------------- assembly


class Config(BaseModel):
    settings: Settings
    searches: SearchConfig
    preferences: Preferences
    env: Env

    # Context files are read lazily — they are large and only the writer needs most.
    @staticmethod
    def read_context(name: str) -> str:
        return (CONTEXT_DIR / name).read_text(encoding="utf-8")

    @staticmethod
    def read_prompt(name: str) -> str:
        return (PROMPTS_DIR / name).read_text(encoding="utf-8")

    @staticmethod
    def read_config_doc(name: str) -> str:
        return (CONFIG_DIR / name).read_text(encoding="utf-8")

    def proposal_examples(self) -> str:
        """Concatenate the few-shot proposal examples, newest-format first."""
        d = CONTEXT_DIR / "proposal_examples"
        parts = [
            f.read_text(encoding="utf-8")
            for f in sorted(d.glob("*.md"))
            if f.name != "README.md"
        ]
        return "\n\n---\n\n".join(parts)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


@cache
def load() -> Config:
    """Load and validate all configuration. Cached — call freely."""
    load_dotenv(ROOT / ".env")
    return Config(
        settings=Settings(**_load_yaml(CONFIG_DIR / "settings.yaml")),
        searches=SearchConfig(**_load_yaml(CONFIG_DIR / "searches.yaml")),
        preferences=Preferences(**_load_yaml(CONFIG_DIR / "preferences.yaml")),
        env=Env(
            database_url=_require("DATABASE_URL"),
            anthropic_api_key=_require("ANTHROPIC_API_KEY"),
            anthropic_workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID"),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID"),
            upwork_org_uid=os.environ.get("UPWORK_ORG_UID"),
            oauth_callback_port=int(os.environ.get("OAUTH_CALLBACK_PORT", "8765")),
            oauth_callback_bind=os.environ.get("OAUTH_CALLBACK_BIND", "127.0.0.1"),
        ),
    )
