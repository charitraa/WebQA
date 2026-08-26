"""``webqa scan`` -- analyse the project's source code."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.markup import escape
from rich.table import Table

from webqa.analyzer.models import ProjectAnalysis
from webqa.analyzer.project import ProjectScanner, save_analysis
from webqa.cli.context import require_config
from webqa.util.console import banner, console, ok, warn


def register(app: typer.Typer) -> None:
    app.command("scan")(scan_command)


def scan_command(
    show_routes: bool = typer.Option(False, "--routes", help="List every discovered route."),
    show_forms: bool = typer.Option(False, "--forms", help="List every discovered form."),
    show_apis: bool = typer.Option(False, "--apis", help="List every discovered API call."),
    show_warnings: bool = typer.Option(
        False, "--warnings", help="Show everything the analyzer could not determine."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print the analysis as JSON."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Only print the summary counts."),
) -> None:
    """Analyse the application source and cache the result."""
    config = require_config()

    if not json_output:
        banner()
        console.print(f"[webqa.dim]Project:[/webqa.dim] {config.project.name}")
        console.print(f"[webqa.dim]Root:[/webqa.dim]    {config.project_root}")
        console.print()

    if json_output or quiet:
        scanner = ProjectScanner(config)
        analysis = scanner.scan()
    else:
        with console.status("[webqa.info]Analysing source code...", spinner="dots") as status:
            scanner = ProjectScanner(
                config, on_progress=lambda message: status.update(f"[webqa.info]{message}...")
            )
            analysis = scanner.scan()

    path = save_analysis(analysis, config.analysis_path)

    if json_output:
        console.print_json(data=analysis.to_dict())
        return

    _print_summary(analysis, config.project_root)

    if show_routes:
        _print_routes(analysis)
    if show_forms:
        _print_forms(analysis)
    if show_apis:
        _print_apis(analysis)
    if show_warnings or analysis.warnings:
        _print_warnings(analysis, verbose=show_warnings)

    console.print()
    ok(f"Analysis saved to {_display_path(path, config.project_root)}")
    console.print("[webqa.dim]Next:[/webqa.dim] [bold]webqa plan[/bold] to generate a test plan.")


# -- rendering ------------------------------------------------------------


def _print_summary(analysis: ProjectAnalysis, root: Path) -> None:
    stack = analysis.describe()
    console.print(f"[webqa.title]Project:[/webqa.title] {stack}")
    console.print()

    frameworks = [f for f in analysis.frameworks if f.category in _HEADLINE_CATEGORIES]
    for framework in frameworks[:8]:
        version = f" {framework.version}" if framework.version else ""
        ok(f"{framework.name}{version} detected")
    if frameworks:
        console.print()

    counts = analysis.counts()
    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0))
    table.add_column(style="webqa.dim")
    table.add_column(justify="right", style="bold")
    table.add_row("Routes discovered", str(counts["routes"]))
    table.add_row("Components", str(counts["components"]))
    table.add_row("Forms", str(counts["forms"]))
    table.add_row("API calls (client)", str(counts["api_calls"]))
    table.add_row("API endpoints (backend)", str(counts["endpoints"]))
    table.add_row("Authentication flows", str(counts["auth_flows"]))
    table.add_row("Buttons / links", str(counts["elements"]))
    table.add_row("Potential workflows", str(counts["workflows"]))
    console.print(table)
    console.print()

    stats = analysis.stats
    console.print(
        f"[webqa.dim]{stats.files_scanned} files scanned, "
        f"{stats.files_skipped} skipped, {stats.parse_errors} parse errors "
        f"in {stats.duration_seconds:.2f}s[/webqa.dim]"
    )
    if analysis.git.is_repo:
        dirty = " [webqa.warn](uncommitted changes)[/webqa.warn]" if analysis.git.dirty else ""
        console.print(
            f"[webqa.dim]Git: {analysis.git.branch or 'detached'} @ "
            f"{(analysis.git.commit or '')[:8]}{dirty}[/webqa.dim]"
        )


_HEADLINE_CATEGORIES = {
    "frontend",
    "meta-framework",
    "build",
    "language",
    "backend",
    "backend-api",
}


def _print_routes(analysis: ProjectAnalysis) -> None:
    console.print()
    table = Table(title="Routes", title_justify="left", header_style="webqa.title")
    table.add_column("Path")
    table.add_column("Component")
    table.add_column("Protected", justify="center")
    table.add_column("Source", style="webqa.dim")
    for route in analysis.routes:
        # Source data is escaped: a SvelteKit path such as `routes/[id]/+page`
        # is otherwise read as Rich markup and silently disappears from the
        # output, leaving a source reference that points at no file.
        table.add_row(
            escape(route.path),
            escape(route.component) if route.component else "[webqa.dim]-[/webqa.dim]",
            "[webqa.warn]yes[/webqa.warn]" if route.is_protected else "",
            escape(str(route.source)),
        )
    console.print(table)


def _print_forms(analysis: ProjectAnalysis) -> None:
    console.print()
    table = Table(title="Forms", title_justify="left", header_style="webqa.title")
    table.add_column("Component")
    table.add_column("Fields")
    table.add_column("Submit")
    table.add_column("Routes")
    table.add_column("Source", style="webqa.dim")
    for form in analysis.forms:
        field_names = ", ".join(
            f.name or f.accessible_name or f.input_type for f in form.fields[:6]
        )
        if len(form.fields) > 6:
            field_names += f" (+{len(form.fields) - 6})"
        table.add_row(
            escape(form.component or "-"),
            escape(field_names),
            escape(form.submit_label or "-"),
            escape(", ".join(form.routes) or "-"),
            escape(str(form.source)),
        )
    console.print(table)


def _print_apis(analysis: ProjectAnalysis) -> None:
    console.print()
    table = Table(title="API calls", title_justify="left", header_style="webqa.title")
    table.add_column("Method")
    table.add_column("URL")
    table.add_column("Auth", justify="center")
    table.add_column("Errors", justify="center")
    table.add_column("Source", style="webqa.dim")
    for call in analysis.api_calls:
        table.add_row(
            call.method,
            escape(call.url_template),
            "yes" if call.sends_auth else "",
            "yes" if call.has_error_handling else "[webqa.warn]no[/webqa.warn]",
            escape(str(call.source)),
        )
    console.print(table)

    if analysis.endpoints:
        table = Table(title="Backend endpoints", title_justify="left", header_style="webqa.title")
        table.add_column("Method")
        table.add_column("Path")
        table.add_column("Framework")
        table.add_column("Auth", justify="center")
        table.add_column("Source", style="webqa.dim")
        for endpoint in analysis.endpoints:
            auth = (
                "yes" if endpoint.auth_required
                else ("no" if endpoint.auth_required is False else "?")
            )
            table.add_row(
                endpoint.method,
                escape(endpoint.path),
                escape(endpoint.framework),
                auth,
                escape(str(endpoint.source)),
            )
        console.print(table)


def _print_warnings(analysis: ProjectAnalysis, verbose: bool) -> None:
    if not analysis.warnings:
        return
    console.print()
    limit = len(analysis.warnings) if verbose else 5
    warn(f"{len(analysis.warnings)} thing(s) the analyzer could not determine:")
    for warning in analysis.warnings[:limit]:
        location = f" ({warning.file})" if warning.file else ""
        console.print(f"    [webqa.dim]{warning.scope}:[/webqa.dim] {warning.message}{location}")
    if not verbose and len(analysis.warnings) > limit:
        console.print(
            f"    [webqa.dim]... and {len(analysis.warnings) - limit} more "
            f"(use --warnings)[/webqa.dim]"
        )


def _display_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)
