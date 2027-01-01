"""Locating, reading and writing ``.webqa/config.yaml``."""

from __future__ import annotations

from pathlib import Path

import yaml

from webqa.config.models import WebQAConfig

CONFIG_DIRNAME = ".webqa"
CONFIG_FILENAME = "config.yaml"


class ConfigError(RuntimeError):
    """Raised when a project is not initialised or its config is unreadable."""


def find_project_root(start: Path | None = None) -> Path | None:
    """Walk upwards from *start* looking for a ``.webqa`` directory."""
    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / CONFIG_DIRNAME / CONFIG_FILENAME).is_file():
            return candidate
    return None


def load_config(start: Path | None = None) -> WebQAConfig:
    """Load the config for the project containing *start*.

    Raises :class:`ConfigError` when no initialised project is found, so that
    callers can print an actionable message instead of a traceback.
    """
    root = find_project_root(start)
    if root is None:
        raise ConfigError(
            "No WebQA project found in this directory or any parent. Run `webqa init` first."
        )
    return load_config_from_root(root)


def load_config_from_root(root: Path) -> WebQAConfig:
    path = root / CONFIG_DIRNAME / CONFIG_FILENAME
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level.")

    raw["project_root"] = root
    return WebQAConfig.model_validate(raw)


def dump_config(config: WebQAConfig) -> str:
    """Serialise a config to YAML. ``project_root`` is intentionally excluded."""
    data = config.model_dump(mode="json", exclude_none=False)
    # Optional parts nobody turned on would only be noise in a new file.
    if config.ai.provider == "null":
        data.pop("ai", None)
    if not config.security.allow_ai_fixes:
        data["security"].pop("allow_ai_fixes", None)
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)


def save_config(config: WebQAConfig) -> Path:
    config.webqa_dir.mkdir(parents=True, exist_ok=True)
    config.config_path.write_text(dump_config(config), encoding="utf-8")
    return config.config_path
