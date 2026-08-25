"""Shared CLI helpers for loading project configuration."""

from __future__ import annotations

from pathlib import Path

import typer

from webqa.config.loader import ConfigError, load_config
from webqa.config.models import WebQAConfig
from webqa.util.console import console


def require_config(start: Path | None = None) -> WebQAConfig:
    """Load the project config or exit with an actionable message."""
    try:
        return load_config(start)
    except ConfigError as exc:
        console.print(f"[webqa.error]{exc}[/webqa.error]")
        raise typer.Exit(code=2) from exc


def require_analysis(config: WebQAConfig):
    """Load the cached analysis or exit telling the user to scan first."""
    from webqa.analyzer.project import load_analysis

    analysis = load_analysis(config.analysis_path)
    if analysis is None:
        console.print(
            "[webqa.error]No project analysis found.[/webqa.error] "
            "Run [bold]webqa scan[/bold] first."
        )
        raise typer.Exit(code=2)
    return analysis
