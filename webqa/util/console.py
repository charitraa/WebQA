"""Shared Rich console and small presentation helpers."""

from __future__ import annotations

import os

from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from rich.theme import Theme

WEBQA_THEME = Theme(
    {
        "webqa.pass": "bold green",
        "webqa.fail": "bold red",
        "webqa.error": "bold red",
        "webqa.skip": "dim",
        "webqa.warn": "bold yellow",
        "webqa.info": "cyan",
        "webqa.dim": "dim",
        "webqa.title": "bold cyan",
        "webqa.ai": "magenta",
        "webqa.browser": "blue",
    }
)

console = Console(theme=WEBQA_THEME, highlight=False)
err_console = Console(theme=WEBQA_THEME, stderr=True, highlight=False)


def banner(subtitle: str = "Autonomous Web Application QA") -> None:
    """Print the WebQA header panel."""
    if os.environ.get("WEBQA_NO_BANNER"):
        return
    text = Text()
    text.append("WebQA AI Agent\n", style="bold cyan")
    text.append(subtitle, style="dim")
    console.print(Panel(text, expand=False, border_style="cyan", padding=(0, 4)))


def ok(message: str) -> None:
    console.print(f"[green]✓[/green] {message}")


def bad(message: str) -> None:
    console.print(f"[red]✗[/red] {message}")


def warn(message: str) -> None:
    console.print(f"[webqa.warn]⚠[/webqa.warn] {message}")


def info(message: str) -> None:
    console.print(f"[webqa.dim]•[/webqa.dim] {message}")


def not_implemented(feature: str) -> None:
    """Explicitly surface unimplemented functionality (spec section 23)."""
    console.print(f"[webqa.warn]NOT IMPLEMENTED[/webqa.warn] {feature}")


def status_style(status: str) -> str:
    return {
        "pass": "webqa.pass",
        "passed": "webqa.pass",
        "fail": "webqa.fail",
        "failed": "webqa.fail",
        "error": "webqa.error",
        "skipped": "webqa.skip",
        "blocked": "webqa.warn",
    }.get(status.lower(), "webqa.dim")


def render_status(status: str) -> Text:
    return Text(status.upper(), style=status_style(status))
