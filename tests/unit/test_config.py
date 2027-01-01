"""Configuration model and loader."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from webqa.config.loader import (
    ConfigError,
    dump_config,
    find_project_root,
    load_config,
    save_config,
)
from webqa.config.models import BrowserConfig, TestingConfig, WebQAConfig


def test_defaults_are_safe() -> None:
    config = WebQAConfig()
    assert config.security.allow_destructive_actions is False
    assert config.security.allow_ai_fixes is False
    assert "localhost" in config.security.allowed_hosts
    assert config.ai.provider == "null"


def test_derived_paths_live_under_webqa(tmp_path: Path) -> None:
    config = WebQAConfig(project_root=tmp_path)
    assert config.webqa_dir == tmp_path / ".webqa"
    for path in config.all_dirs():
        assert path.is_relative_to(tmp_path / ".webqa")
    assert config.database_path.name == "database.sqlite"


def test_invalid_values_are_rejected() -> None:
    with pytest.raises(ValueError):
        BrowserConfig(slow_mo=-1)
    with pytest.raises(ValueError):
        TestingConfig(timeout=0)
    with pytest.raises(ValueError):
        BrowserConfig(browser="lynx")


def test_round_trip_through_yaml(tmp_path: Path) -> None:
    config = WebQAConfig(project_root=tmp_path)
    config.project.name = "demo"
    config.application.frontend_url = "http://localhost:5173"
    save_config(config)

    loaded = load_config(tmp_path)
    assert loaded.project.name == "demo"
    assert loaded.application.frontend_url == "http://localhost:5173"
    assert loaded.project_root == tmp_path.resolve()


def test_dumped_yaml_excludes_project_root(tmp_path: Path) -> None:
    text = dump_config(WebQAConfig(project_root=tmp_path))
    assert "project_root" not in yaml.safe_load(text)


def test_config_never_stores_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "hunter2")
    config = WebQAConfig(project_root=tmp_path)
    config.auth.test_user.password_env = "WEBQA_TEST_PASSWORD"
    save_config(config)

    written = config.config_path.read_text(encoding="utf-8")
    assert "hunter2" not in written
    assert "WEBQA_TEST_PASSWORD" in written
    assert config.auth.test_user.resolve()["password"] == "hunter2"


def test_missing_env_is_reported(monkeypatch) -> None:
    monkeypatch.delenv("WEBQA_ABSENT", raising=False)
    config = WebQAConfig()
    config.auth.test_user.email_env = "WEBQA_ABSENT"
    assert config.auth.test_user.missing_env() == ["WEBQA_ABSENT"]


def test_find_project_root_walks_upwards(tmp_path: Path) -> None:
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    save_config(WebQAConfig(project_root=tmp_path))
    assert find_project_root(nested) == tmp_path.resolve()


def test_uninitialised_project_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="webqa init"):
        load_config(tmp_path)


def test_malformed_yaml_raises_config_error(tmp_path: Path) -> None:
    webqa_dir = tmp_path / ".webqa"
    webqa_dir.mkdir()
    (webqa_dir / "config.yaml").write_text("project: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_database_url_can_be_overridden(tmp_path: Path, monkeypatch) -> None:
    config = WebQAConfig(project_root=tmp_path)
    assert config.database_url().startswith("sqlite+pysqlite:///")
    monkeypatch.setenv("WEBQA_DATABASE_URL", "postgresql://localhost/webqa")
    assert config.database_url() == "postgresql://localhost/webqa"


def test_engine_defaults_to_playwright_and_rejects_unknown_ones() -> None:
    assert BrowserConfig().engine == "playwright"
    assert BrowserConfig(engine="selenium").engine == "selenium"
    with pytest.raises(ValidationError):
        BrowserConfig(engine="cypress")
