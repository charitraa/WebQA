"""Typed configuration model for a WebQA project.

The on-disk representation is ``.webqa/config.yaml``. Every field has a
default so that a partially-written config still loads; validation errors are
raised only for values that would make WebQA behave unsafely (for example an
unknown browser name).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

BrowserName = Literal["chromium", "firefox", "webkit"]
ProviderName = Literal["openai", "anthropic", "gemini", "nvidia", "ollama", "null"]


class ProjectConfig(BaseModel):
    name: str = "unnamed-project"
    root: str = "."


class ApplicationConfig(BaseModel):
    frontend_url: str | None = None
    backend_url: str | None = None
    #: Extra path prefixes that identify API traffic when the backend is served
    #: from the same origin as the frontend (e.g. a Vite dev-server proxy).
    api_prefixes: list[str] = Field(default_factory=lambda: ["/api"])


class BrowserConfig(BaseModel):
    browser: BrowserName = "chromium"
    headless: bool = False
    slow_mo: int = 0
    viewport_width: int = 1280
    viewport_height: int = 800
    #: Record a Playwright trace. "off", "on", or "retain-on-failure".
    trace: Literal["off", "on", "retain-on-failure"] = "retain-on-failure"
    #: Capture screenshots. Same three settings as `trace`: "retain-on-failure"
    #: keeps a test's final screenshot only when the test did not pass.
    #: A screenshot an explicit `screenshot` step asked for is always kept.
    screenshot: Literal["off", "on", "retain-on-failure"] = "retain-on-failure"
    #: Capture the whole scrollable page rather than just the viewport.
    full_page_screenshots: bool = True

    @field_validator("slow_mo")
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("slow_mo must be >= 0")
        return v


class TestingConfig(BaseModel):
    #: Per-action timeout in milliseconds.
    timeout: int = 30_000
    retries: int = 1
    #: Hard ceiling on agent steps for a single test, protecting against loops.
    max_steps: int = 40

    @field_validator("timeout")
    @classmethod
    def _positive_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("timeout must be > 0")
        return v

    @field_validator("retries", "max_steps")
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("value must be >= 0")
        return v


class AIConfig(BaseModel):
    provider: ProviderName = "null"
    model: str | None = None
    #: Environment variable holding the API key. Keys are never stored in YAML.
    api_key_env: str | None = None
    base_url: str | None = None
    temperature: float = 0.0
    max_tokens: int = 4096
    #: Hard cap on how many characters of context are handed to the model.
    max_context_chars: int = 60_000
    #: Seconds to wait for a single completion before giving up. Large hosted
    #: models can queue for minutes, so this is generous by default.
    timeout: int = 300

    def resolve_base_url(self) -> str | None:
        """The API endpoint, defaulting per provider when not configured."""
        if self.base_url:
            return self.base_url.rstrip("/")
        return PROVIDER_BASE_URLS.get(self.provider)

    def resolve_model(self) -> str | None:
        """The model id, falling back to a documented per-provider default."""
        return self.model or PROVIDER_DEFAULT_MODELS.get(self.provider)

    def resolve_api_key(self) -> str | None:
        """Read the API key from the environment. Never returns config text."""
        env_name = self.api_key_env or _default_key_env(self.provider)
        if not env_name:
            return None
        return os.environ.get(env_name)


def _default_key_env(provider: str) -> str | None:
    return {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "nvidia": "NVIDIA_API_KEY",
    }.get(provider)


#: Default API endpoints. NVIDIA and Ollama both speak the OpenAI wire format.
PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "ollama": "http://localhost:11434/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}

#: A sensible starting model per provider, overridable via `ai.model`.
PROVIDER_DEFAULT_MODELS: dict[str, str] = {
    "openai": "gpt-4o-mini",
    "nvidia": "meta/llama-3.1-8b-instruct",
    "ollama": "llama3.1",
    "anthropic": "claude-sonnet-4-5",
    "gemini": "gemini-2.0-flash",
}


class TestAccount(BaseModel):
    """A test account referenced only by environment variable names."""

    email_env: str | None = None
    password_env: str | None = None
    username_env: str | None = None

    def resolve(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for field, key in (
            (self.email_env, "email"),
            (self.password_env, "password"),
            (self.username_env, "username"),
        ):
            if field:
                value = os.environ.get(field)
                if value:
                    out[key] = value
        return out

    def missing_env(self) -> list[str]:
        names = [n for n in (self.email_env, self.password_env, self.username_env) if n]
        return [n for n in names if not os.environ.get(n)]


class AuthConfig(BaseModel):
    test_user: TestAccount = Field(default_factory=TestAccount)
    admin_user: TestAccount = Field(default_factory=TestAccount)


class SecurityConfig(BaseModel):
    allow_destructive_actions: bool = False
    allow_ai_fixes: bool = False
    #: Hosts considered safe to test without an extra confirmation prompt.
    allowed_hosts: list[str] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "0.0.0.0", "[::1]"]
    )
    #: Substrings that mark a URL as production even if the host looks local.
    production_markers: list[str] = Field(default_factory=lambda: ["prod", "www."])
    #: Emit a warning + confirmation before testing a non-allowed host.
    confirm_non_local: bool = True


class ScanConfig(BaseModel):
    #: Directories never walked during source analysis.
    exclude_dirs: list[str] = Field(
        default_factory=lambda: [
            "node_modules",
            ".git",
            ".webqa",
            "dist",
            "build",
            ".next",
            ".venv",
            "venv",
            "__pycache__",
            "coverage",
            ".pytest_cache",
            ".mypy_cache",
        ]
    )
    #: Skip files larger than this (bytes); minified bundles carry no signal.
    max_file_bytes: int = 1_000_000
    #: Subdirectories to treat as source roots. Empty means "whole project".
    source_dirs: list[str] = Field(default_factory=list)


class WebQAConfig(BaseModel):
    """Root configuration object."""

    project: ProjectConfig = Field(default_factory=ProjectConfig)
    application: ApplicationConfig = Field(default_factory=ApplicationConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    testing: TestingConfig = Field(default_factory=TestingConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    scan: ScanConfig = Field(default_factory=ScanConfig)

    #: Absolute path of the project root. Set by the loader, not by YAML.
    project_root: Path = Field(default=Path("."), exclude=True)

    model_config = {"arbitrary_types_allowed": True}

    @model_validator(mode="after")
    def _normalise(self) -> WebQAConfig:
        object.__setattr__(self, "project_root", Path(self.project_root).resolve())
        return self

    # -- derived paths -----------------------------------------------------

    @property
    def webqa_dir(self) -> Path:
        return self.project_root / ".webqa"

    @property
    def config_path(self) -> Path:
        return self.webqa_dir / "config.yaml"

    @property
    def database_path(self) -> Path:
        return self.webqa_dir / "database.sqlite"

    @property
    def tests_dir(self) -> Path:
        return self.webqa_dir / "tests"

    @property
    def reports_dir(self) -> Path:
        return self.webqa_dir / "reports"

    @property
    def screenshots_dir(self) -> Path:
        return self.webqa_dir / "screenshots"

    @property
    def traces_dir(self) -> Path:
        return self.webqa_dir / "traces"

    @property
    def memory_dir(self) -> Path:
        return self.webqa_dir / "memory"

    @property
    def evidence_dir(self) -> Path:
        return self.webqa_dir / "evidence"

    @property
    def analysis_path(self) -> Path:
        return self.memory_dir / "analysis.json"

    def all_dirs(self) -> list[Path]:
        return [
            self.webqa_dir,
            self.tests_dir,
            self.reports_dir,
            self.screenshots_dir,
            self.traces_dir,
            self.memory_dir,
            self.evidence_dir,
        ]

    def database_url(self) -> str:
        """SQLAlchemy URL. Overridable so PostgreSQL can be used later."""
        override = os.environ.get("WEBQA_DATABASE_URL")
        if override:
            return override
        return f"sqlite+pysqlite:///{self.database_path}"
