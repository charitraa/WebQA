"""``webqa history`` -- what previous runs found."""

from __future__ import annotations

import typer
from rich.table import Table

from webqa.cli.context import require_config
from webqa.storage.history import History
from webqa.util.console import banner, console

OUTCOME_STYLE = {
    "passed": "webqa.pass",
    "failed": "webqa.fail",
    "error": "webqa.error",
    "skipped": "webqa.skip",
}


def register(app: typer.Typer) -> None:
    app.command("history")(history_command)


def history_command(
    test_id: str = typer.Option(
        None, "--test", "-t", help="Show one test's history, e.g. --test TEST-004."
    ),
    bug_id: str = typer.Option(
        None, "--bug", "-b", help="Show when a bug was seen, e.g. --bug BUG-003."
    ),
    limit: int = typer.Option(15, "--limit", "-n", help="How many entries to show."),
    json_output: bool = typer.Option(False, "--json", help="Print as JSON."),
) -> None:
    """Show recorded runs, or the history of one test or bug."""
    config = require_config()

    with History(config) as history:
        if test_id:
            _test_history(history, test_id, limit, json_output)
            return
        if bug_id:
            _bug_history(history, bug_id, json_output)
            return
        _runs(history, limit, json_output)


# -- views ----------------------------------------------------------------


def _runs(history: History, limit: int, json_output: bool) -> None:
    runs = history.recent_runs(limit)
    if json_output:
        console.print_json(data=[run.__dict__ for run in runs])
        return

    banner("Test history")
    if not runs:
        console.print(
            "[webqa.dim]No runs have been recorded yet.[/webqa.dim] "
            "Run [bold]webqa test[/bold] first."
        )
        return

    table = Table(show_header=True, header_style="webqa.title", box=None, padding=(0, 2, 0, 0))
    table.add_column("Run")
    table.add_column("When")
    table.add_column("Pass", justify="right")
    table.add_column("Fail", justify="right")
    table.add_column("Error", justify="right")
    table.add_column("Skip", justify="right")
    table.add_column("Commit")

    for run in runs:
        table.add_row(
            run.run_id,
            _when(run.started_at),
            f"[webqa.pass]{run.passed}[/webqa.pass]" if run.passed else "0",
            f"[webqa.fail]{run.failed}[/webqa.fail]" if run.failed else "0",
            f"[webqa.error]{run.errored}[/webqa.error]" if run.errored else "0",
            f"[webqa.skip]{run.skipped}[/webqa.skip]" if run.skipped else "0",
            run.short_commit or "-",
        )
    console.print(table)
    console.print()

    stats = history.stats()
    console.print(
        f"[webqa.dim]{stats['runs']} run(s) recorded, "
        f"{stats['open_bugs']} open bug(s).[/webqa.dim]"
    )
    console.print(
        "[webqa.dim]One test: [bold]webqa history --test TEST-004[/bold].[/webqa.dim]"
    )


def _test_history(history: History, test_id: str, limit: int, json_output: bool) -> None:
    entries = history.test_history(test_id.upper(), limit)
    if json_output:
        console.print_json(data=[entry.__dict__ for entry in entries])
        return

    banner(f"History for {test_id.upper()}")
    if not entries:
        console.print(
            f"[webqa.dim]Nothing recorded for {test_id.upper()}.[/webqa.dim] "
            "That is not the same as it never having failed — it has not been run."
        )
        return

    console.print(f"[bold]{entries[0].name}[/bold]")
    console.print()
    for entry in entries:
        style = OUTCOME_STYLE.get(entry.outcome, "webqa.dim")
        console.print(
            f"  [webqa.dim]{_when(entry.started_at)}[/webqa.dim]  "
            f"[{style}]{entry.outcome.upper():<8}[/{style}] "
            f"[webqa.dim]{entry.run_id}"
            f"{'  ' + entry.git_commit[:8] if entry.git_commit else ''}[/webqa.dim]"
        )
        if entry.cause_summary:
            console.print(
                f"      [webqa.dim]{entry.cause_summary} "
                f"({entry.cause_confidence})[/webqa.dim]"
            )

    outcomes = [entry.outcome for entry in entries]
    console.print()
    console.print(
        f"[webqa.dim]{outcomes.count('passed')} pass, "
        f"{outcomes.count('failed')} fail, {outcomes.count('error')} error "
        f"across {len(entries)} recorded run(s).[/webqa.dim]"
    )


def _bug_history(history: History, bug_id: str, json_output: bool) -> None:
    bug = history.bug_history(bug_id)
    if bug is None:
        console.print(f"[webqa.error]No bug matching '{bug_id}'.[/webqa.error]")
        raise typer.Exit(code=2)

    if json_output:
        console.print_json(
            data={
                **{k: v for k, v in bug.__dict__.items() if k != "sightings"},
                "sightings": [sighting.__dict__ for sighting in bug.sightings],
            }
        )
        return

    banner(f"History for {bug.bug_id}")
    console.print(f"[bold]{bug.title}[/bold]")
    console.print()
    console.print(f"  Severity:  {bug.severity}")
    console.print(f"  Status:    {bug.status}")
    console.print(f"  Seen in:   {bug.times_seen} run(s)")
    console.print(f"  First run: {bug.first_seen_run or 'unknown'}")
    console.print(f"  Last run:  {bug.last_seen_run or 'unknown'}")
    if bug.resolved_in_run:
        console.print(
            f"  [webqa.pass]Stopped reproducing in {bug.resolved_in_run}[/webqa.pass]"
        )
    if not bug.sightings:
        return

    console.print()
    console.print("[webqa.title]Sightings[/webqa.title]")
    for sighting in bug.sightings:
        commit = f"  {sighting.git_commit[:8]}" if sighting.git_commit else ""
        console.print(
            f"  [webqa.dim]{_when(sighting.started_at)}[/webqa.dim]  "
            f"{sighting.run_id}{commit}  "
            f"[webqa.dim]{', '.join(sighting.test_ids)}[/webqa.dim]"
        )


def _when(timestamp: str) -> str:
    """A readable timestamp, or the raw value when it cannot be parsed."""
    if not timestamp:
        return "unknown"
    from datetime import datetime

    try:
        return datetime.fromisoformat(timestamp).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return timestamp[:16]
