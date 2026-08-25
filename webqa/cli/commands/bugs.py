"""``webqa bugs`` -- list and inspect the defects the last run found."""

from __future__ import annotations

import typer
from rich.table import Table

from webqa.cli.context import require_config
from webqa.reports import bugs as bug_reports
from webqa.reports.models import BugCollection, BugReport, BugStatus
from webqa.util.console import banner, console, warn

SEVERITY_STYLE = {
    "critical": "webqa.fail",
    "high": "webqa.warn",
    "medium": "webqa.info",
    "low": "webqa.dim",
}

CONFIDENCE_STYLE = {
    "confirmed": "webqa.fail",
    "likely": "webqa.warn",
    "possible": "webqa.dim",
    "unknown": "webqa.dim",
}


def register(app: typer.Typer) -> None:
    app.command("bugs")(bugs_command)


def bugs_command(
    bug_id: str = typer.Option(
        None, "--id", help="Show one bug in full, e.g. --id BUG-003."
    ),
    severity: str = typer.Option(
        None, "--severity", "-s", help="Only bugs of this severity."
    ),
    show_all: bool = typer.Option(
        False, "--all", help="Include bugs the latest run did not reproduce."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print bugs as JSON."),
) -> None:
    """List the bugs recorded from the most recent `webqa test` run."""
    config = require_config()
    collection = bug_reports.load(bug_reports.bugs_path(config))

    if collection is None:
        console.print(
            "[webqa.error]No bugs have been recorded.[/webqa.error] "
            "Run [bold]webqa test[/bold] first."
        )
        raise typer.Exit(code=2)

    if bug_id:
        bug = collection.by_id(bug_id)
        if bug is None:
            console.print(f"[webqa.error]No bug matching '{bug_id}'.[/webqa.error]")
            raise typer.Exit(code=2)
        if json_output:
            console.print_json(data=bug.to_dict())
        else:
            banner("Bug report")
            _print_detail(bug)
        return

    selected = _select(collection, severity, show_all)
    if json_output:
        console.print_json(data=[bug.to_dict() for bug in selected])
        return

    banner("Bugs found")
    if not selected:
        console.print("[webqa.pass]No bugs match.[/webqa.pass]")
        return
    _print_table(selected, collection)


# -- selection ------------------------------------------------------------


def _select(
    collection: BugCollection, severity: str | None, show_all: bool
) -> list[BugReport]:
    bugs = collection.sorted_bugs()
    if not show_all:
        bugs = [bug for bug in bugs if bug.status is BugStatus.OPEN]
    if severity:
        wanted = severity.strip().lower()
        bugs = [bug for bug in bugs if bug.severity.value == wanted]
    return bugs


# -- output ---------------------------------------------------------------


def _print_table(bugs: list[BugReport], collection: BugCollection) -> None:
    table = Table(show_header=True, header_style="webqa.title", box=None, padding=(0, 2, 0, 0))
    table.add_column("Bug")
    table.add_column("Severity")
    table.add_column("Title")
    table.add_column("Confidence")
    table.add_column("Tests")

    for bug in bugs:
        severity_style = SEVERITY_STYLE.get(bug.severity.value, "webqa.dim")
        confidence_style = CONFIDENCE_STYLE.get(bug.confidence.value, "webqa.dim")
        table.add_row(
            bug.id,
            f"[{severity_style}]{bug.severity.value}[/{severity_style}]",
            bug.title[:58],
            f"[{confidence_style}]{bug.confidence.value}[/{confidence_style}]",
            ", ".join(bug.test_ids[:3]),
        )
    console.print(table)
    console.print()

    # Counted over what is shown, not over everything stored: a total that
    # does not match the rows above is a lie about the filter.
    counts: dict[str, int] = {}
    for bug in bugs:
        counts[bug.severity.value] = counts.get(bug.severity.value, 0) + 1
    console.print("  ".join(f"{level}: {count}" for level, count in counts.items()))

    hidden = len(collection.bugs) - len(bugs)
    if hidden > 0:
        console.print(
            f"[webqa.dim]{hidden} more not shown by this filter "
            f"(see [bold]webqa bugs --all[/bold]).[/webqa.dim]"
        )
    console.print(
        f"[webqa.dim]From run {collection.run_id or 'unknown'} against "
        f"{collection.target_url or 'an unrecorded target'}.[/webqa.dim]"
    )
    console.print(
        "[webqa.dim]Show one with [bold]webqa bugs --id BUG-001[/bold], "
        "or its history with [bold]webqa history --bug BUG-001[/bold].[/webqa.dim]"
    )


def _print_detail(bug: BugReport) -> None:
    severity_style = SEVERITY_STYLE.get(bug.severity.value, "webqa.dim")
    console.print(f"[bold]{bug.id}[/bold]  {bug.title}")
    console.print()
    console.print(
        f"  Severity:   [{severity_style}]{bug.severity.value}[/{severity_style}]"
    )
    console.print(f"  Confidence: {bug.confidence.value}")
    console.print(f"  Category:   {bug.category}")
    console.print(f"  Found by:   {', '.join(bug.test_ids)}")
    if bug.times_seen > 1:
        console.print(f"  Seen in:    {bug.times_seen} runs")
    if bug.status is BugStatus.NOT_REPRODUCED:
        warn("Not reproduced in the latest run.")

    if bug.expected:
        console.print()
        console.print("[webqa.title]Expected[/webqa.title]")
        console.print(f"  {bug.expected}")
    if bug.observed:
        console.print()
        console.print("[webqa.title]Observed[/webqa.title]")
        for line in bug.observed:
            console.print(f"  [webqa.fail]{line}[/webqa.fail]")
    if bug.explanation:
        console.print()
        console.print("[webqa.title]Why[/webqa.title]")
        for line in bug.explanation:
            if line:
                console.print(f"  {line}")
    if bug.sources:
        console.print()
        console.print("[webqa.title]Source[/webqa.title]")
        for ref in bug.sources:
            console.print(f"  → {ref}")
    if bug.network:
        console.print()
        console.print("[webqa.title]Network[/webqa.title]")
        for line in bug.network:
            console.print(f"  [webqa.dim]{line}[/webqa.dim]")
    if bug.console:
        console.print()
        console.print("[webqa.title]Console[/webqa.title]")
        for line in bug.console:
            console.print(f"  [webqa.dim]{line[:160]}[/webqa.dim]")
    if bug.evidence_dir:
        console.print()
        console.print(f"[webqa.dim]Evidence: {bug.evidence_dir}[/webqa.dim]")
    if bug.git_commit:
        branch = f" ({bug.git_branch})" if bug.git_branch else ""
        console.print(f"[webqa.dim]Commit: {bug.git_commit}{branch}[/webqa.dim]")
