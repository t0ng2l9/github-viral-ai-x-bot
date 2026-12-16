"""Configuration loader backed by environment variables and optional .env files."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


@dataclass
class PipelineConfig:
    """Runtime settings for the daily GitHub-to-X pipeline."""

    # GitHub sourcing settings
    github_token: str = ""
    github_source: str = "hybrid"  # hybrid | trending | search
    lookback_days: int = 7
    min_stars: int = 30
    readme_max_chars: int = 5000

    # LLM provider settings
    llm_provider: str = "auto"  # auto | gemini | openai_compatible | github_models | fallback
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.groq.com/openai/v1"
    openai_model: str = "llama-3.3-70b-versatile"
    github_models_enabled: bool = False
    github_models_base_url: str = "https://models.github.ai/inference"
    github_models_model: str = "openai/gpt-4.1-mini"
    allow_template_fallback: bool = False
    max_rewrite_attempts: int = 2

    # X (Twitter) API v2 OAuth 1.0a credentials
    x_api_key: str = ""
    x_api_secret: str = ""
    x_access_token: str = ""
    x_access_token_secret: str = ""

    # State and HTTP behavior
    state_file: Path = Path("posted.json")
    request_timeout: int = 20

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "PipelineConfig":
        """Load configuration from .env (if present) and process environment."""
        if env_file is not None:
            load_dotenv(dotenv_path=env_file, override=False)
        else:
            load_dotenv(override=False)

        state_path = Path(os.getenv("STATE_FILE", "posted.json").strip() or "posted.json")

        return cls(
            github_token=os.getenv("GITHUB_TOKEN", "").strip(),
            github_source=(os.getenv("GITHUB_SOURCE", "hybrid").strip().lower() or "hybrid"),
            lookback_days=max(1, _env_int("GITHUB_LOOKBACK_DAYS", 7)),
            min_stars=max(1, _env_int("GITHUB_MIN_STARS", 30)),
            readme_max_chars=max(500, _env_int("README_MAX_CHARS", 5000)),
            llm_provider=(os.getenv("LLM_PROVIDER", "auto").strip().lower() or "auto"),
            gemini_api_key=(
                os.getenv("GEMINI_API_KEY", "").strip()
                or os.getenv("GOOGLE_API_KEY", "").strip()
            ),
            gemini_model=(os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"),
            openai_api_key=(
                os.getenv("OPENAI_API_KEY", "").strip()
                or os.getenv("LLM_API_KEY", "").strip()
            ),
            openai_base_url=(
                os.getenv("OPENAI_BASE_URL", "https://api.groq.com/openai/v1").strip()
                or "https://api.groq.com/openai/v1"
            ),
            openai_model=(
                os.getenv("OPENAI_MODEL", "llama-3.3-70b-versatile").strip()
                or "llama-3.3-70b-versatile"
            ),
            github_models_enabled=_env_bool("GITHUB_MODELS_ENABLED", False),
            github_models_base_url=(
                os.getenv("GITHUB_MODELS_BASE_URL", "https://models.github.ai/inference").strip()
                or "https://models.github.ai/inference"
            ),
            github_models_model=(
                os.getenv("GITHUB_MODELS_MODEL", "openai/gpt-4.1-mini").strip()
                or "openai/gpt-4.1-mini"
            ),
            allow_template_fallback=_env_bool("ALLOW_TEMPLATE_FALLBACK", False),
            max_rewrite_attempts=max(0, _env_int("MAX_REWRITE_ATTEMPTS", 2)),
            x_api_key=os.getenv("X_API_KEY", "").strip(),
            x_api_secret=os.getenv("X_API_SECRET", "").strip(),
            x_access_token=os.getenv("X_ACCESS_TOKEN", "").strip(),
            x_access_token_secret=os.getenv("X_ACCESS_TOKEN_SECRET", "").strip(),
            state_file=state_path,
            request_timeout=max(5, _env_int("REQUEST_TIMEOUT", 20)),
        )

    @property
    def has_x_credentials(self) -> bool:
        return all(
            [
                self.x_api_key,
                self.x_api_secret,
                self.x_access_token,
                self.x_access_token_secret,
            ]
        )

    def resolve_llm_provider(self, dry_run: bool = False) -> str:
        """Determine the active LLM backend based on config and available keys."""
        provider = self.llm_provider
        if provider == "gemini":
            if self.gemini_api_key:
                return "gemini"
            if dry_run or self.allow_template_fallback:
                return "fallback"
            raise ValueError(
                "LLM_PROVIDER is set to 'gemini', but GEMINI_API_KEY is missing."
            )

        if provider in {"openai", "openai_compatible", "openai-compatible"}:
            if self.openai_api_key:
                return "openai_compatible"
            if dry_run or self.allow_template_fallback:
                return "fallback"
            raise ValueError(
                "LLM_PROVIDER is set to 'openai_compatible', but OPENAI_API_KEY is missing."
            )

        if provider in {"github", "github_models", "github-models"}:
            if self.github_token:
                return "github_models"
            if dry_run or self.allow_template_fallback:
                return "fallback"
            raise ValueError(
                "LLM_PROVIDER is set to 'github_models', but GITHUB_TOKEN is missing."
            )

        if provider == "fallback":
            return "fallback"

        # Default "auto" mode: Gemini Free Tier -> OpenAI-compatible -> GitHub Models -> fallback.
        if self.gemini_api_key:
            return "gemini"
        if self.openai_api_key:
            return "openai_compatible"
        if self.github_models_enabled and self.github_token:
            return "github_models"
        if dry_run or self.allow_template_fallback:
            return "fallback"
        raise ValueError(
            "No LLM API key configured. Set GEMINI_API_KEY (recommended free tier), "
            "OPENAI_API_KEY + OPENAI_BASE_URL, or GITHUB_MODELS_ENABLED=true with GITHUB_TOKEN, "
            "or pass --dry-run to preview."
        )
