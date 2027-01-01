"""``webqa regression`` -- re-run what history knows and compare."""

from __future__ import annotations

import typer
from rich.table import Table

from webqa.cli.context import require_config
from webqa.cli.run_support import (
    apply_browser_flags,
    ask_for_credentials,
    confirm_target,
    ensure_reachable,
    execute,
    print_bugs,
    record,
    require_plan,
    resolve_target,
)
from webqa.reports import bugs as bug_reports
from webqa.storage.history import History
from webqa.tests.regression import (
    Baseline,
    RegressionReport,
    Selection,
    Verdict,
    baseline_from_history,
    bug_test_ids,
    compare,
    select,
)
from webqa.util.console import banner, console, ok, warn

VERDICT_STYLE = {
    Verdict.REGRESSED: "webqa.fail",
    Verdict.FIXED: "webqa.pass",
    Verdict.STILL_FAILING: "webqa.warn",
    Verdict.STILL_PASSING: "webqa.pass",
    Verdict.NEW: "webqa.info",
    Verdict.NOT_RUN: "webqa.skip",
}

OUTCOME_STYLE = {
    "passed": "webqa.pass",
    "failed": "webqa.fail",
    "error": "webqa.error",
    "skipped": "webqa.skip",
}


def register(app: typer.Typer) -> None:
    app.command("regression")(regression_command)


def regression_command(
    url: str = typer.Argument(
        None,
        help="URL of the running application. Defaults to application.frontend_url.",
        show_default=False,
    ),
    passing: bool = typer.Option(
        False, "--passing", help="Only tests that were passing (the strict suite)."
    ),
    failing: bool = typer.Option(
        False, "--failing", help="Only tests that were failing (did the fixes land?)."
    ),
    run_all: bool = typer.Option(
        False, "--all", help="Every enabled test, compared against history."
    ),
    bug_id: str = typer.Option(
        None, "--bug", "-b", help="Only the tests that found this bug, e.g. --bug BUG-003."
    ),
    baseline_run: str = typer.Option(
        None, "--baseline", help="Compare against one recorded run instead of last-known."
    ),
    headed: bool = typer.Option(False, "--headed", help="Show the browser window."),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser window."),
    engine: str = typer.Option(
        None, "--engine", help="playwright, or selenium to use your installed browser."
    ),
    browser: str = typer.Option(None, "--browser", help="chrome, firefox or webkit."),
    limit: int = typer.Option(None, "--limit", "-n", help="Run at most this many tests."),
    seed: int = typer.Option(None, "--seed", help="Test-data seed, to replay a run."),
    strict: bool = typer.Option(
        False, "--strict", help="Fail on any failure, not only on regressions."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print results as JSON."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the non-local confirmation."),
) -> None:
    """Re-run tests WebQA has run before and report what changed."""
    config = require_config()

    if not json_output:
        banner("Regression suite")

    plan = require_plan(config)
    apply_browser_flags(config, headed, headless, engine, browser)

    # Preconditions in order of specificity: there is no point asking for a
    # URL when there is nothing to compare against or nothing to run.
    with History(config) as history:
        baseline = baseline_from_history(history, baseline_run)

    if baseline_run and not baseline:
        console.print(f"[webqa.error]No run recorded as '{baseline_run}'.[/webqa.error]")
        console.print(
            "[webqa.dim]See what is recorded with [bold]webqa history[/bold].[/webqa.dim]"
        )
        raise typer.Exit(code=2)
    if not baseline:
        console.print(
            "[webqa.error]No history to compare against.[/webqa.error] "
            "Run [bold]webqa test[/bold] at least once first."
        )
        raise typer.Exit(code=2)

    only_tests = None
    if bug_id:
        only_tests, title = bug_test_ids(
            bug_reports.load(bug_reports.bugs_path(config)), bug_id
        )
        if not only_tests:
            console.print(
                f"[webqa.error]No bug matching '{bug_id}'[/webqa.error], "
                "or it records no tests."
            )
            raise typer.Exit(code=2)
        console.print(f"[webqa.dim]Checking {bug_id}: {title}[/webqa.dim]")

    selection = _selection(passing, failing, run_all)
    selected, excluded = select(plan, baseline, selection, only_tests)
    if limit:
        selected = selected[:limit]

    if not selected:
        warn("No tests to run for this selection.")
        _print_excluded(excluded)
        raise typer.Exit(code=2)

    target = resolve_target(url, config)
    if not json_output:
        console.print(
            f"[webqa.dim]{len(selected)} test(s), against "
            f"{_baseline_label(baseline)}.[/webqa.dim]"
        )
        confirm_target(target, config, selected, yes)
    ensure_reachable(target)
    if not json_output:
        ask_for_credentials(config, selected)

    summary = execute(config, target, selected, plan, seed, quiet=json_output)
    collection, _changes, recorded = record(config, summary)

    report = compare(summary, baseline)
    report.excluded = excluded

    if json_output:
        console.print_json(data=_as_json(report, summary))
    else:
        _print_report(report)
        print_bugs(collection)
        if not recorded:
            warn("This run was not added to the history database.")

    raise typer.Exit(code=report.exit_code(strict))


# -- selection ------------------------------------------------------------


def _selection(passing: bool, failing: bool, run_all: bool) -> Selection:
    chosen = [
        name
        for name, flag in (("--passing", passing), ("--failing", failing), ("--all", run_all))
        if flag
    ]
    if len(chosen) > 1:
        console.print(
            f"[webqa.error]{' and '.join(chosen)} cannot be combined.[/webqa.error]"
        )
        raise typer.Exit(code=2)
    if passing:
        return Selection.PASSING
    if failing:
        return Selection.FAILING
    if run_all:
        return Selection.ALL
    return Selection.KNOWN


def _baseline_label(baseline: Baseline) -> str:
    if baseline.source == "run":
        return f"run {baseline.run_id}"
    return "the last known outcome of each test"


# -- output ---------------------------------------------------------------


def _print_report(report: RegressionReport) -> None:
    console.print()
    table = Table(show_header=True, header_style="webqa.title", box=None, padding=(0, 2, 0, 0))
    table.add_column("Test")
    table.add_column("Name")
    table.add_column("Before")
    table.add_column("Now")
    table.add_column("")

    for comparison in report.comparisons:
        if comparison.verdict is Verdict.NOT_RUN:
            continue
        style = VERDICT_STYLE[comparison.verdict]
        before = comparison.previous or "-"
        now = comparison.current or "-"
        table.add_row(
            comparison.test_id,
            comparison.name[:44],
            f"[{OUTCOME_STYLE.get(before, 'webqa.dim')}]{before}[/]",
            f"[{OUTCOME_STYLE.get(now, 'webqa.dim')}]{now}[/]",
            f"[{style}]{comparison.verdict.value.replace('_', ' ')}[/{style}]",
        )
    console.print(table)
    console.print()

    if report.has_regressions:
        console.print("[webqa.fail]Regression detected.[/webqa.fail]")
        console.print()
        console.print("[webqa.title]Previously passing, now failing[/webqa.title]")
        for comparison in report.regressions:
            console.print(f"  [webqa.fail]{comparison.test_id}[/webqa.fail] {comparison.name}")
            if comparison.baseline_run:
                console.print(
                    f"        [webqa.dim]passed in {comparison.baseline_run}, "
                    f"now {comparison.current}[/webqa.dim]"
                )
            if comparison.cause:
                console.print(f"        [webqa.dim]{comparison.cause}[/webqa.dim]")
    else:
        ok(report.headline())

    if report.fixes:
        console.print()
        console.print("[webqa.title]Now passing[/webqa.title]")
        for comparison in report.fixes:
            console.print(
                f"  [webqa.pass]{comparison.test_id}[/webqa.pass] {comparison.name} "
                f"[webqa.dim](was {comparison.previous})[/webqa.dim]"
            )

    if report.still_failing:
        console.print()
        console.print(
            f"[webqa.title]Still failing[/webqa.title] "
            f"[webqa.dim]({len(report.still_failing)}, not counted as regressions)"
            f"[/webqa.dim]"
        )
        for comparison in report.still_failing[:8]:
            console.print(f"  [webqa.warn]{comparison.test_id}[/webqa.warn] {comparison.name}")

    not_run = report.of(Verdict.NOT_RUN)
    if not_run:
        console.print()
        console.print(
            f"[webqa.dim]{len(not_run)} known test(s) were not exercised, so nothing "
            f"is claimed about them.[/webqa.dim]"
        )
    _print_excluded(report.excluded)


def _print_excluded(excluded: list[tuple[str, str]]) -> None:
    if not excluded:
        return
    console.print()
    console.print(
        f"[webqa.dim]{len(excluded)} test(s) left out of this suite:[/webqa.dim]"
    )
    for test_id, reason in excluded[:6]:
        console.print(f"  [webqa.dim]{test_id} — {reason}[/webqa.dim]")
    if len(excluded) > 6:
        console.print(f"  [webqa.dim]... and {len(excluded) - 6} more[/webqa.dim]")


def _as_json(report: RegressionReport, summary) -> dict:
    return {
        "baseline_run_id": report.baseline_run_id,
        "baseline_source": report.baseline_source,
        "headline": report.headline(),
        "counts": report.counts(),
        "comparisons": [
            {
                "test_id": c.test_id,
                "name": c.name,
                "verdict": c.verdict.value,
                "previous": c.previous,
                "current": c.current,
                "baseline_run": c.baseline_run,
                "cause": c.cause,
            }
            for c in report.comparisons
        ],
        "excluded": [{"test_id": t, "reason": r} for t, r in report.excluded],
        "run": summary.to_dict(),
    }
