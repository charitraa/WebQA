"""``webqa test`` -- run the plan's tests in a real browser."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import typer
from rich.table import Table

from webqa.analyzer.project import load_analysis
from webqa.cli.context import require_config
from webqa.config.models import WebQAConfig
from webqa.tests.executor import TestExecutor, check_target_reachable
from webqa.tests.models import TestCase, TestPlan
from webqa.tests.results import Outcome, RunSummary, TestResult
from webqa.tests.storage import load_plan, plan_path
from webqa.util.console import banner, console, ok, warn
from webqa.util.git import collect as collect_git

STATUS_STYLE = {
    Outcome.PASSED: "webqa.pass",
    Outcome.FAILED: "webqa.fail",
    Outcome.ERROR: "webqa.error",
    Outcome.SKIPPED: "webqa.skip",
}


def register(app: typer.Typer) -> None:
    app.command("test")(test_command)


def test_command(
    url: str = typer.Argument(
        None,
        help="URL of the running application. Defaults to application.frontend_url.",
        show_default=False,
    ),
    test_id: str = typer.Option(None, "--id", help="Run a single test, e.g. --id 04."),
    run_all: bool = typer.Option(False, "--all", help="Run every test in the plan."),
    category: str = typer.Option(None, "--category", "-c", help="Only run this category."),
    headed: bool = typer.Option(False, "--headed", help="Show the browser window."),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser window."),
    limit: int = typer.Option(None, "--limit", "-n", help="Run at most this many tests."),
    seed: int = typer.Option(
        None, "--seed", help="Test-data seed. Omit for a fresh run; pass one to replay."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print results as JSON."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the non-local confirmation."),
) -> None:
    """Execute tests against a running application."""
    config = require_config()

    if not json_output:
        banner("Browser test execution")

    plan = load_plan(plan_path(config))
    if plan is None:
        console.print(
            "[webqa.error]No test plan found.[/webqa.error] Run [bold]webqa plan[/bold] first."
        )
        raise typer.Exit(code=2)

    target = _resolve_target(url, config)
    if headed:
        config.browser.headless = False
    if headless:
        config.browser.headless = True

    selected = _select_tests(plan, test_id, category, run_all, limit)
    if not selected:
        warn("No tests matched the selection.")
        raise typer.Exit(code=2)

    if not json_output:
        _confirm_target(target, config, selected, yes)

    error = check_target_reachable(target)
    if error:
        console.print(f"[webqa.error]{error}[/webqa.error]")
        console.print(
            "[webqa.dim]Start the application first, then run this command again.[/webqa.dim]"
        )
        raise typer.Exit(code=2)

    analysis = load_analysis(config.analysis_path)
    git_info = collect_git(config.project_root)

    reporter = _Reporter(console, quiet=json_output)
    executor = TestExecutor(
        config,
        base_url=target,
        git_info=git_info if analysis is None else analysis.git,
        on_event=reporter.handle,
        seed=seed,
    )
    summary = executor.run(selected, plan=plan)

    _save_results(config, summary)

    if json_output:
        console.print_json(data=summary.to_dict())
    else:
        _print_summary(summary)

    raise typer.Exit(code=summary.exit_code())


# -- selection and safety -------------------------------------------------


def _resolve_target(url: str | None, config: WebQAConfig) -> str:
    target = url or config.application.frontend_url
    if not target:
        console.print(
            "[webqa.error]No target URL.[/webqa.error] Pass one as an argument or set "
            "[bold]application.frontend_url[/bold] in .webqa/config.yaml."
        )
        raise typer.Exit(code=2)
    if not target.startswith(("http://", "https://")):
        target = f"http://{target}"
    return target.rstrip("/")


def _select_tests(
    plan: TestPlan, test_id: str | None, category: str | None, run_all: bool, limit: int | None
) -> list[TestCase]:
    if test_id:
        test = plan.by_id(test_id)
        if test is None:
            console.print(f"[webqa.error]No test matching '{test_id}'.[/webqa.error]")
            raise typer.Exit(code=2)
        return [test]

    tests = plan.enabled_tests()
    if category:
        normalised = category.strip().lower().replace("-", "_")
        tests = [t for t in tests if t.category.value == normalised]
        if not tests:
            console.print(f"[webqa.error]No tests in category '{category}'.[/webqa.error]")
            raise typer.Exit(code=2)
    if limit:
        tests = tests[:limit]
    return tests


def _confirm_target(
    target: str, config: WebQAConfig, tests: list[TestCase], yes: bool
) -> None:
    """Warn before testing anything that is not a local development server."""
    host = urlsplit(target).hostname or ""
    if host in config.security.allowed_hosts:
        return
    if not config.security.confirm_non_local:
        return

    looks_production = any(
        marker.lower() in target.lower() for marker in config.security.production_markers
    )
    console.print()
    if looks_production:
        warn("Production environment detected.")
    else:
        warn(f"'{host}' is not a local development host.")

    writes = [t for t in tests if t.destructive]
    if writes:
        console.print(
            f"  [webqa.warn]{len(writes)} selected test(s) create or modify data.[/webqa.warn]"
        )
    console.print(f"  Target: [bold]{target}[/bold]")
    console.print()

    if yes:
        console.print("[webqa.dim]Continuing (--yes).[/webqa.dim]")
        return
    if not typer.confirm("Continue?", default=False):
        raise typer.Exit(code=1)


# -- live reporting -------------------------------------------------------


class _Reporter:
    """Prints progress as the run proceeds, in the spec's step-by-step style."""

    def __init__(self, output, quiet: bool = False) -> None:
        self.console = output
        self.quiet = quiet

    def handle(self, kind: str, payload) -> None:
        if self.quiet:
            return
        if kind == "browser_launched":
            self.console.print()
            self.console.print(
                f"[green]✓[/green] Browser launched: [webqa.dim]{payload}[/webqa.dim]"
            )
        elif kind == "test_start":
            index, total, test = payload
            self.console.print()
            self.console.print(
                f"[bold][{index:02d}/{total:02d}][/bold] {test.name} "
                f"[webqa.dim]({test.id}, {test.category.value})[/webqa.dim]"
            )
        elif kind == "step":
            self._print_step(payload)
        elif kind == "test_end":
            self._print_test_end(payload)

    def _print_step(self, step) -> None:
        marker = "[green]✓[/green]" if step.ok else "[red]✗[/red]"
        detail = step.detail or step.description
        self.console.print(f"  {marker} {detail}")
        if step.error:
            self.console.print(f"      [webqa.fail]{step.error}[/webqa.fail]")
        for line in step.network:
            style = "red" if _is_failure_line(line) else "webqa.dim"
            self.console.print(f"      [{style}]{line}[/{style}]")
        for message in step.console_errors[:3]:
            self.console.print(f"      [red]console: {message[:110]}[/red]")

    def _print_test_end(self, result: TestResult) -> None:
        for expectation in result.expectations:
            if expectation.passed:
                continue
            marker = "[webqa.warn]~[/webqa.warn]" if expectation.soft else "[red]✗[/red]"
            self.console.print(f"  {marker} {expectation.description}")
            self.console.print(f"      [webqa.dim]observed: {expectation.observed}[/webqa.dim]")
        style = STATUS_STYLE[result.outcome]
        self.console.print(
            f"  [bold]Result:[/bold] [{style}]{result.outcome.value.upper()}[/{style}] "
            f"[webqa.dim]({result.duration_ms:.0f}ms)[/webqa.dim]"
        )
        if result.message and result.outcome is not Outcome.PASSED:
            self.console.print(f"  [webqa.dim]{result.message}[/webqa.dim]")
        if result.evidence_dir:
            self.console.print(f"  [webqa.dim]Evidence: {result.evidence_dir}[/webqa.dim]")


def _is_failure_line(line: str) -> bool:
    tail = line.rsplit("->", 1)[-1].strip()
    if tail.startswith("failed") or tail.startswith("no response"):
        return True
    return tail[:3].isdigit() and int(tail[:3]) >= 400


# -- output ---------------------------------------------------------------


def _save_results(config: WebQAConfig, summary: RunSummary) -> Path:
    config.reports_dir.mkdir(parents=True, exist_ok=True)
    path = config.reports_dir / "last-run.json"
    path.write_text(
        json.dumps(summary.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return path


def _print_summary(summary: RunSummary) -> None:
    console.print()
    table = Table(show_header=True, header_style="webqa.title", box=None, padding=(0, 2, 0, 0))
    table.add_column("Test")
    table.add_column("Name")
    table.add_column("Result")
    for result in summary.results:
        style = STATUS_STYLE[result.outcome]
        table.add_row(
            result.test_id,
            result.name[:52],
            f"[{style}]{result.outcome.value.upper()}[/{style}]",
        )
    console.print(table)
    console.print()

    parts = [f"[bold]{summary.total}[/bold] run"]
    if summary.passed:
        parts.append(f"[webqa.pass]{summary.passed} passed[/webqa.pass]")
    if summary.failed:
        parts.append(f"[webqa.fail]{summary.failed} failed[/webqa.fail]")
    if summary.errored:
        parts.append(f"[webqa.error]{summary.errored} errored[/webqa.error]")
    if summary.skipped:
        parts.append(f"[webqa.skip]{summary.skipped} skipped[/webqa.skip]")
    console.print("  ".join(parts))
    console.print(f"[webqa.dim]Finished in {summary.duration_ms / 1000:.1f}s[/webqa.dim]")
    if summary.seed is not None:
        console.print(f"[webqa.dim]Replay this run with --seed {summary.seed}[/webqa.dim]")

    skipped = [r for r in summary.results if r.outcome is Outcome.SKIPPED]
    if skipped:
        console.print()
        console.print("[webqa.title]Skipped[/webqa.title]")
        for result in skipped[:8]:
            console.print(f"  [webqa.dim]{result.test_id}[/webqa.dim] {result.message}")

    bundles = summary.evidence_bundles()
    if bundles:
        console.print()
        ok(f"Evidence bundles for {len(bundles)} failure(s):")
        for path in bundles[:8]:
            console.print(f"  [webqa.dim]{path}[/webqa.dim]")
        if len(bundles) > 8:
            console.print(f"  [webqa.dim]... and {len(bundles) - 8} more[/webqa.dim]")
        console.print(
            "[webqa.dim]Each holds the screenshot, DOM, console log, network record "
            "and trace for that failure.[/webqa.dim]"
        )
    elif summary.failed or summary.errored:
        console.print()
        ok("Results for each failure are recorded in .webqa/reports/last-run.json")
