"""``webqa status`` -- show the current project state."""

from __future__ import annotations

import typer
from rich.table import Table

from webqa.analyzer.project import load_analysis
from webqa.cli.context import require_config
from webqa.providers import provider_needs_endpoint, provider_requires_key
from webqa.util.console import banner, console, warn


def register(app: typer.Typer) -> None:
    app.command("status")(status_command)


def status_command() -> None:
    """Show configuration, analysis freshness and AI provider state."""
    banner()
    config = require_config()

    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0))
    table.add_column(style="webqa.dim")
    table.add_column()
    table.add_row("Project", config.project.name)
    table.add_row("Root", str(config.project_root))
    frontend = config.application.frontend_url or "[webqa.warn]not set[/webqa.warn]"
    backend = config.application.backend_url or "[webqa.dim]not set[/webqa.dim]"
    table.add_row("Frontend URL", frontend)
    table.add_row("Backend URL", backend)
    table.add_row("Browser", f"{config.browser.browser} (headless={config.browser.headless})")
    table.add_row("AI provider", config.ai.provider)
    if config.ai.model:
        table.add_row("AI model", config.ai.model)
    table.add_row(
        "AI fixes", "enabled" if config.security.allow_ai_fixes else "disabled (default)"
    )
    table.add_row(
        "Destructive actions",
        "allowed" if config.security.allow_destructive_actions else "blocked (default)",
    )
    console.print(table)
    console.print()

    _print_ai_state(config)
    _print_auth_state(config)
    _print_analysis_state(config)
    _print_history_state(config)


def _print_ai_state(config) -> None:
    if config.ai.provider == "null":
        warn("No AI provider configured (ai.provider: null).")
        console.print(
            "  [webqa.dim]Deterministic scanning and planning still work. "
            "AI planning and diagnosis do not.[/webqa.dim]"
        )
        console.print()
        return
    provider = config.ai.provider
    key = config.ai.resolve_api_key()
    if key:
        console.print(f"[green]✓[/green] {provider} API key found in environment")
    elif not provider_requires_key(provider):
        # A local server or a keyless gateway is configured, not broken.
        console.print(f"[green]✓[/green] {provider} needs no API key")
    else:
        warn(f"{provider} API key not found in the environment")

    # Two providers address a deployment the user named, so an unset endpoint
    # or model is a misconfiguration rather than a default waiting to apply.
    if provider_needs_endpoint(provider) and not config.ai.resolve_base_url():
        warn(f"{provider} has no endpoint. Set [bold]ai.base_url[/bold].")
    if not config.ai.resolve_model():
        warn(f"{provider} has no model. Set [bold]ai.model[/bold].")
    console.print()


def _print_auth_state(config) -> None:
    accounts = [("test_user", config.auth.test_user), ("admin_user", config.auth.admin_user)]
    lines: list[str] = []
    for label, account in accounts:
        resolved = account.resolve()
        missing = account.missing_env()
        if resolved and not missing:
            lines.append(f"[green]✓[/green] {label}: credentials available from the environment")
        elif missing:
            lines.append(
                f"[webqa.dim]•[/webqa.dim] {label}: not set ({', '.join(missing)})"
            )
    if lines:
        console.print("[webqa.title]Test accounts[/webqa.title]")
        for line in lines:
            console.print(f"  {line}")
        console.print()


def _print_analysis_state(config) -> None:
    analysis = load_analysis(config.analysis_path)
    if analysis is None:
        warn("No analysis cached. Run [bold]webqa scan[/bold].")
        return

    console.print("[webqa.title]Last analysis[/webqa.title]")
    console.print(f"  [webqa.dim]at[/webqa.dim] {analysis.analyzed_at}")
    console.print(f"  [webqa.dim]stack[/webqa.dim] {analysis.describe()}")
    counts = analysis.counts()
    summary = "  ".join(f"{key}={value}" for key, value in counts.items())
    console.print(f"  [webqa.dim]{summary}[/webqa.dim]")
    if analysis.git.is_repo and analysis.git.commit:
        console.print(
            f"  [webqa.dim]commit[/webqa.dim] {analysis.git.commit[:8]} "
            f"on {analysis.git.branch or 'detached'}"
        )


def _print_history_state(config) -> None:
    """What has been run before, if anything has."""
    from webqa.storage.history import History

    with History(config) as history:
        stats = history.stats()
        latest = history.recent_runs(limit=1)

    console.print()
    console.print("[webqa.title]History[/webqa.title]")
    if not stats["runs"]:
        console.print(
            "  [webqa.dim]No runs recorded. Run [bold]webqa test[/bold].[/webqa.dim]"
        )
        return

    run = latest[0]
    console.print(
        f"  [webqa.dim]runs[/webqa.dim] {stats['runs']}  "
        f"[webqa.dim]open bugs[/webqa.dim] {stats['open_bugs']}"
    )
    console.print(
        f"  [webqa.dim]last[/webqa.dim] {run.run_id} — "
        f"{run.passed} passed, {run.failed} failed, {run.errored} errored, "
        f"{run.skipped} skipped"
    )
