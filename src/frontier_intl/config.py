"""Paths and model settings. Everything tunable lives here or in config/."""

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCES_PATH = ROOT / "config" / "sources.yaml"
MODELS_PATH = ROOT / "config" / "models.yaml"
PROMPTS_DIR = ROOT / "prompts"
REPORTS_DIR = ROOT / "reports"

USER_AGENT = "frontier-intl/0.1 (research prototype)"
DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class ModelConfig:
    model: str
    max_output_tokens: int | None = None
    reasoning_effort: str | None = None


def db_path() -> Path:
    return Path(os.getenv("FRONTIER_DB", ROOT / "data" / "frontier.db"))


def model_config(task: str, path: Path = MODELS_PATH) -> ModelConfig:
    return ModelConfig(**yaml.safe_load(path.read_text())[task])
