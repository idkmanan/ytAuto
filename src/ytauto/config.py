"""Configuration loading.

Combines `config.yaml` (user-facing options) with `.env` (secrets).
All paths are resolved relative to the project root.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"


class Branding(BaseModel):
    handle: str = "@yourchannel"
    credit_template: str = "Full episode: {source_url}"


class ChannelConfig(BaseModel):
    niche: str = "Entrepreneurship / B2B"
    audience_description: str = ""
    branding: Branding = Field(default_factory=Branding)


class SourceConfig(BaseModel):
    type: Literal["channel", "playlist", "video"] = "channel"
    url: str
    max_per_run: int = 1


class PipelineConfig(BaseModel):
    whisper_model: str = "base.en"
    whisper_device: Literal["cpu", "cuda"] = "cpu"
    clips_per_source: int = 6
    clip_min_seconds: int = 25
    clip_max_seconds: int = 45
    caption_style: Literal["viral", "minimal"] = "viral"
    reframe_smoothing: float = 0.3
    # Compilation mode: stitch multiple short clips into a single 45s short
    compilation: bool = False
    compilation_total_seconds: int = 45
    compilation_min_clips: int = 3
    compilation_segment_min: int = 8
    compilation_segment_max: int = 18


class UploadConfig(BaseModel):
    daily_limit: int = 1
    default_visibility: Literal["public", "unlisted", "private"] = "public"
    category_id: int = 22
    hashtag_pool: list[str] = Field(default_factory=lambda: ["#shorts"])
    jitter_minutes: int = 20


class DiscoveryConfig(BaseModel):
    """Autonomous source discovery (used by `ytauto discover` / `ytauto auto`).

    `queries` are passed to yt-dlp's `ytsearch` (no Data API quota burn).
    Filters are applied per-result; only candidates passing all filters are
    returned, ranked by view-velocity.
    """
    queries: list[str] = Field(default_factory=list)
    results_per_query: int = 15
    # Velocity = views / hours_since_upload. 50 v/hr is a moderate floor;
    # raise to 200+ for stricter quality, lower for niche topics.
    min_views_per_hour: float = 50.0
    max_age_days: int = 14
    min_duration_seconds: int = 1200    # 20 min — typical podcast floor
    max_duration_seconds: int = 14400   # 4 hr — Joe Rogan ceiling
    # Optional allowlist of channel handles or IDs (e.g. "@MyFirstMillionPod",
    # "UC9-y-6csu5WGm29I7JiwpnA"). Empty list = no allowlist.
    allowed_channels: list[str] = Field(default_factory=list)


class AnalyticsConfig(BaseModel):
    """Phase-2 metric collection cadence.

    `pull-metrics` will skip clips uploaded longer than `max_age_days` ago
    (we don't keep polling forever — Phase 3 ranking only needs the first
    1-2 weeks of data).
    """
    max_age_days: int = 30


class Config(BaseModel):
    channel: ChannelConfig = Field(default_factory=ChannelConfig)
    sources: list[SourceConfig] = Field(default_factory=list)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    upload: UploadConfig = Field(default_factory=UploadConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    analytics: AnalyticsConfig = Field(default_factory=AnalyticsConfig)
    retention_days: int = 14

    # Secrets (from env)
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    log_level: str = "INFO"


def load_config() -> Config:
    """Load config.yaml + .env. Falls back to defaults if config.yaml is missing."""
    load_dotenv(PROJECT_ROOT / ".env")

    yaml_path = PROJECT_ROOT / "config.yaml"
    if yaml_path.exists():
        raw = yaml.safe_load(yaml_path.read_text()) or {}
    else:
        raw = {}

    # YAML keys with all entries commented out parse to None; coerce to
    # the right empty type so pydantic validation doesn't blow up.
    if raw.get("sources") is None:
        raw["sources"] = []
    # Same coerce-None-to-empty-list trick for `discovery.queries` /
    # `discovery.allowed_channels` if the user comments them all out.
    disc = raw.get("discovery")
    if isinstance(disc, dict):
        if disc.get("queries") is None:
            disc["queries"] = []
        if disc.get("allowed_channels") is None:
            disc["allowed_channels"] = []

    raw["groq_api_key"] = os.environ.get("GROQ_API_KEY", "")
    raw["groq_model"] = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
    raw["log_level"] = os.environ.get("LOG_LEVEL", "INFO")

    return Config(**raw)


def ensure_data_dirs() -> None:
    """Create the data subdirectories used by the pipeline."""
    for sub in ("sources", "transcripts", "clips", "processed", "final"):
        (DATA_DIR / sub).mkdir(parents=True, exist_ok=True)
