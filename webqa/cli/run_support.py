"""Shared machinery for the commands that run tests.

`webqa test` and `webqa regression` do the same work around the edges: resolve
a target, refuse to touch an unexpected host without asking, print progress as
the browser goes, then record what happened as bugs and history. That belongs
in one place -- a regression run must record itself exactly the way a normal
run does, or history would depend on which command produced it.
"""

from __future__ import annotations

import os
import sys
from collections import Counter
from urllib.parse import urlsplit

import typer
from rich.markup import escape
from rich.table import Table

from webqa.analyzer.project import load_analysis
from webqa.browser.manager import BrowserUnavailable
from webqa.config.models import WebQAConfig
from webqa.reports import bugs as bug_reports
from webqa.reports.models import SEVERITY_ORDER, BugCollection
from webqa.storage.history import Change, History
from webqa.tests.executor import TestExecutor, check_target_reachable
from webqa.tests.models import TestCase, TestPlan
from webqa.tests.results import Interaction, Outcome, RunSummary, TestResult, Verdict
from webqa.tests.storage import last_run_path, load_plan, plan_path, save_run
from webqa.util.console import console, info, ok, warn
from webqa.util.git import collect as collect_git

STATUS_STYLE = {
    Outcome.PASSED: "webqa.pass",
    Outcome.FAILED: "webqa.fail",
    Outcome.ERROR: "webqa.error",
    Outcome.SKIPPED: "webqa.skip",
}

INTERACTION_STYLE = {
    Verdict.WORKS: ("✓", "webqa.pass"),
    Verdict.HELD_BACK: ("✓", "cyan"),
    Verdict.REFUSED: ("~", "webqa.warn"),
    Verdict.NO_EFFECT: ("?", "webqa.warn"),
    Verdict.BROKEN: ("✗", "webqa.fail"),
    Verdict.NOT_TESTED: ("-", "webqa.dim"),
}

#: A claim is shown with the strength of the evidence behind it.
CONFIDENCE_STYLE = {
    "confirmed": "webqa.fail",
    "likely": "webqa.warn",
    "possible": "webqa.dim",
    "unknown": "webqa.dim",
}


def require_plan(config: WebQAConfig) -> TestPlan:
    """Load the plan or exit telling the user to generate one."""
    plan = load_plan(plan_path(config))
    if plan is None:
        console.print(
            "[webqa.error]No test plan found.[/webqa.error] Run [bold]webqa plan[/bold] first."
        )
        raise typer.Exit(code=2)
    return plan


def apply_browser_flags(
    config: WebQAConfig,
    headed: bool,
    headless: bool,
    engine: str | None = None,
    browser: str | None = None,
) -> None:
    """Let command-line flags override the configured browser for this run."""
    browser = "chromium" if browser == "chrome" else browser
    for key, value, allowed in (
        ("engine", engine, ("playwright", "selenium")),
        ("browser", browser, ("chromium", "firefox", "webkit")),
    ):
        if value is None:
            continue
        if value not in allowed:
            console.print(
                f"[webqa.error]Unknown {key} '{value}'.[/webqa.error] "
                f"Choose from: {', '.join(allowed)}."
            )
            raise typer.Exit(code=2)
        setattr(config.browser, key, value)
    if headed:
        config.browser.headless = False
    if headless:
        config.browser.headless = True


def ask_for_credentials(config: WebQAConfig, tests: list[TestCase]) -> None:
    """Ask for a test login when the selected tests need one and none is set.

    The answers live in this process only; nothing is written to disk.
    """
    account = config.auth.test_user
    needing = sum(1 for test in tests if test.requires_credentials)
    if not needing or account.resolve().get("password"):
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return

    if not prompt_login(config, f"{needing} test(s) need to sign in."):
        console.print("[webqa.dim]Skipping the tests that need a login.[/webqa.dim]")


def prompt_login(config: WebQAConfig, reason: str) -> bool:
    """Ask for the test account. False when nobody is there or they skip it."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    account = config.auth.test_user
    console.print()
    console.print(
        f"[bold]{reason}[/bold] Use a test account. "
        "The login is used for this run only and is not saved."
    )
    login = typer.prompt("Email or username (Enter to skip)", default="", show_default=False)
    if not login.strip():
        return False
    password = typer.prompt("Password", hide_input=True)
    account.email_env = account.email_env or "WEBQA_TEST_EMAIL"
    account.password_env = account.password_env or "WEBQA_TEST_PASSWORD"
    os.environ[account.email_env] = login.strip()
    os.environ[account.password_env] = password
    if account.username_env:
        os.environ[account.username_env] = login.strip()
    return True


def ensure_reachable(target: str) -> None:
    """Exit with one clear message when the application is not up."""
    error = check_target_reachable(target)
    if error:
        console.print(f"[webqa.error]{error}[/webqa.error]")
        console.print(
            "[webqa.dim]Start the application first, then run this command again.[/webqa.dim]"
        )
        raise typer.Exit(code=2)


def execute(
    config: WebQAConfig,
    target: str,
    tests: list[TestCase],
    plan: TestPlan,
    seed: int | None,
    quiet: bool,
    discover: bool = False,
    page: str | None = None,
) -> RunSummary:
    """Run *tests* against *target*, reporting progress as they go."""
    analysis = load_analysis(config.analysis_path)
    git_info = collect_git(config.project_root)
    reporter = Reporter(console, quiet=quiet)
    executor = TestExecutor(
        config,
        base_url=target,
        git_info=git_info if analysis is None else analysis.git,
        on_event=reporter.handle,
        seed=seed,
        analysis=analysis,
        ask_login=None if quiet else lambda where: prompt_login(
            config, f"Sign in at {where} to test the pages behind it."
        ),
    )
    try:
        summary = executor.run(tests, plan=plan, discover=discover, page=page)
    except BrowserUnavailable as exc:
        console.print(f"[webqa.error]{escape(str(exc))}[/webqa.error]")
        raise typer.Exit(code=2) from exc
    save_run(summary, last_run_path(config))
    return summary


def record(
    config: WebQAConfig, summary: RunSummary
) -> tuple[BugCollection, list[Change], bool]:
    """Turn a finished run into bugs and history.

    Bug ids come from the stored collection, falling back to the history
    database, so a deleted `bugs.json` does not renumber every known defect.
    """
    with History(config) as history:
        previous = (
            bug_reports.load(bug_reports.bugs_path(config)) or history.bug_collection()
        )
        collection = bug_reports.build(summary, config, previous=previous)
        bug_reports.save(collection, bug_reports.bugs_path(config))

        # What changed is read before this run is recorded, or the run becomes
        # its own predecessor and every comparison comes out empty.
        changes = history.changes_since_previous(summary)
        recorded = history.record(summary, collection)
    return collection, changes, recorded


# -- selection and safety -------------------------------------------------


def resolve_target(url: str | None, config: WebQAConfig) -> str:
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


def confirm_target(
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
    if config.security.save_test_records:
        console.print(
            "  [webqa.warn]--allow-changes is on: test records will be created there.[/webqa.warn]"
        )
    console.print(f"  Target: [bold]{target}[/bold]")
    console.print()

    if yes:
        console.print("[webqa.dim]Continuing (--yes).[/webqa.dim]")
        return
    if not typer.confirm("Continue?", default=False):
        raise typer.Exit(code=1)


# -- live reporting -------------------------------------------------------


class Reporter:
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
                f"[bold][{index:02d}/{total:02d}][/bold] {escape(test.name)} "
                f"[webqa.dim]({test.id}, {test.category.value})[/webqa.dim]"
            )
        elif kind == "step":
            self._print_step(payload)
        elif kind == "remote_api":
            warn(
                f"The app is using a remote backend: {payload}. Tests act on its real data."
            )
        elif kind == "note":
            info(payload)
        elif kind == "waiting":
            seconds, problem = payload
            self.console.print(f"  [webqa.warn]{escape(problem)}[/webqa.warn]")
            self.console.print(f"  [webqa.dim]Trying once more in {seconds}s...[/webqa.dim]")
        elif kind == "interaction":
            self._print_interaction(payload)
        elif kind == "test_end":
            self._print_test_end(payload)

    def _print_interaction(self, used: Interaction) -> None:
        mark, style = INTERACTION_STYLE[used.verdict]
        self.console.print(
            f"    [{style}]{mark}[/{style}] {escape(used.control)} "
            f"[webqa.dim]{escape(used.detail)}[/webqa.dim]",
            highlight=False,
        )

    def _print_step(self, step) -> None:
        marker = "[green]✓[/green]" if step.ok else "[red]✗[/red]"
        detail = step.detail or step.description
        self.console.print(f"  {marker} {detail}")
        if step.error:
            self.console.print(f"      [webqa.fail]{step.error}[/webqa.fail]")
        # Exploring a page reports each control's requests next to the control.
        for line in [] if step.action == "explore" else step.network:
            style = "red" if _is_failure_line(line) else "webqa.dim"
            self.console.print(f"      [{style}]{line}[/{style}]")
        for message in [] if step.action == "explore" else step.console_errors[:3]:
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
        if result.message:
            self.console.print(f"  [webqa.dim]{escape(result.message)}[/webqa.dim]")
        self._print_cause(result)
        if result.evidence_dir:
            self.console.print(f"  [webqa.dim]Evidence: {result.evidence_dir}[/webqa.dim]")

    def _print_cause(self, result: TestResult) -> None:
        """Show what the debugger concluded, and how strongly."""
        analysis = result.analysis
        cause = analysis.primary() if analysis else None
        if cause is None:
            return
        style = CONFIDENCE_STYLE.get(cause.confidence.value, "webqa.dim")
        self.console.print(
            f"  [bold]Cause:[/bold] {cause.summary} "
            f"[{style}]({cause.confidence.value})[/{style}]"
        )
        for line in cause.explanation[:3]:
            if line:
                self.console.print(f"      [webqa.dim]{line}[/webqa.dim]")
        for ref in cause.sources[:3]:
            self.console.print(f"      [webqa.dim]→ {ref}[/webqa.dim]")


def print_changes(changes: list[Change]) -> None:
    """What moved since the previous run."""
    if not changes:
        return
    regressions = [c for c in changes if c.is_regression]
    fixes = [c for c in changes if c.is_fix]
    other = [c for c in changes if not c.is_regression and not c.is_fix]

    console.print()
    console.print("[webqa.title]Since the previous run[/webqa.title]")
    for change in regressions:
        console.print(
            f"  [webqa.fail]REGRESSED[/webqa.fail] {change.test_id} {change.name} "
            f"[webqa.dim](was {change.was})[/webqa.dim]"
        )
    for change in fixes:
        console.print(
            f"  [webqa.pass]FIXED[/webqa.pass] {change.test_id} {change.name} "
            f"[webqa.dim](was {change.was})[/webqa.dim]"
        )
    for change in other:
        console.print(
            f"  [webqa.warn]CHANGED[/webqa.warn] {change.test_id} {change.name} "
            f"[webqa.dim]({change.was} -> {change.now})[/webqa.dim]"
        )


def print_bugs(collection) -> None:
    """Point at the bug reports this run produced."""
    if not collection.bugs:
        return
    # The collection also remembers bugs from earlier runs. Counting those as
    # this run's result makes a fixed app look as broken as before.
    now = [b for b in collection.bugs if b.last_seen_run == collection.run_id]
    older = len(collection.bugs) - len(now)
    counts = Counter(bug.severity.value for bug in now)
    shown = "  ".join(f"{s.value}: {counts[s.value]}" for s in SEVERITY_ORDER if counts[s.value])
    console.print()
    console.print(
        f"[webqa.title]{len(now)} bug(s) in this run[/webqa.title]  "
        f"[webqa.dim]{shown}[/webqa.dim]"
    )
    if older:
        console.print(f"[webqa.dim]{older} older bug(s) did not show up this time.[/webqa.dim]")
    console.print(
        "[webqa.dim]See them with [bold]webqa bugs[/bold], or write a report with "
        "[bold]webqa report[/bold].[/webqa.dim]"
    )


def print_coverage(summary: RunSummary) -> None:
    """What was used and what was not, so a gap is never mistaken for a pass."""
    used = summary.interactions()
    if used:
        counts = Counter(i.verdict for i in used)
        console.print()
        console.print(f"[webqa.title]Buttons and actions[/webqa.title]  {len(used)} found")
        for verdict in Verdict:
            if counts[verdict]:
                mark, style = INTERACTION_STYLE[verdict]
                console.print(f"  [{style}]{mark} {counts[verdict]} {verdict.label}[/{style}]")
        for verdict in (Verdict.BROKEN, Verdict.NO_EFFECT, Verdict.REFUSED):
            _print_used([i for i in used if i.verdict is verdict], verdict)
        if counts[Verdict.HELD_BACK]:
            console.print(
                "[webqa.dim]Held back: the button works and sends its request, but WebQA "
                "stopped it so nothing was changed. To really create, edit and delete "
                "test records, add [bold]--allow-changes[/bold].[/webqa.dim]"
            )
    coverage = summary.coverage
    if coverage is not None:
        total = len(coverage.api_exercised) + len(coverage.api_missed)
        console.print()
        console.print(
            f"[webqa.title]API requests[/webqa.title]  {len(coverage.api_exercised)} of "
            f"{total} in the source were sent"
        )
        if coverage.api_missed:
            console.print("  [webqa.dim]Never sent in this run:[/webqa.dim]")
            for line in coverage.api_missed[:12]:
                console.print(f"  [webqa.dim]- {escape(line)}[/webqa.dim]", highlight=False)
            if len(coverage.api_missed) > 12:
                console.print(
                    f"  [webqa.dim]... and {len(coverage.api_missed) - 12} more in "
                    ".webqa/reports/last-run.json[/webqa.dim]"
                )


def _print_used(used: list[Interaction], verdict: Verdict) -> None:
    if not used:
        return
    mark, style = INTERACTION_STYLE[verdict]
    console.print()
    console.print(f"[{style}]{verdict.label[0].upper()}{verdict.label[1:]}[/{style}]")
    for item in used[:15]:
        console.print(
            f"  [{style}]{mark}[/{style}] {escape(item.page)}: {escape(item.control)} "
            f"[webqa.dim]{escape(item.detail)}[/webqa.dim]",
            highlight=False,
        )
    if len(used) > 15:
        console.print(f"  [webqa.dim]... and {len(used) - 15} more[/webqa.dim]")


def print_causes(summary: RunSummary) -> None:
    """One line per failure: what WebQA concluded, and how sure it is."""
    explained = [
        (result, result.analysis.primary())
        for test in summary.results
        for result in test.findings or [test]
        if result.analysis and result.analysis.primary() is not None
    ]
    if not explained:
        return

    console.print()
    console.print("[webqa.title]Root causes[/webqa.title]")
    for result, cause in explained:
        style = CONFIDENCE_STYLE.get(cause.confidence.value, "webqa.dim")
        where = str(cause.sources[0]) if cause.sources else "no source located"
        console.print(
            f"  [webqa.dim]{result.test_id}[/webqa.dim] {cause.summary} "
            f"[{style}]({cause.confidence.value})[/{style}]"
        )
        console.print(f"        [webqa.dim]{where}[/webqa.dim]")


def _is_failure_line(line: str) -> bool:
    tail = line.rsplit("->", 1)[-1].strip()
    if tail.startswith("failed") or tail.startswith("no response"):
        return True
    return tail[:3].isdigit() and int(tail[:3]) >= 400


# -- output ---------------------------------------------------------------


def print_summary(summary: RunSummary) -> None:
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

    print_coverage(summary)
    print_causes(summary)

    bundles = summary.evidence_bundles()
    if bundles:
        console.print()
        ok(f"Evidence bundles for {len(bundles)} failure(s):")
        for path in bundles[:8]:
            console.print(f"  [webqa.dim]{path}[/webqa.dim]")
        if len(bundles) > 8:
            console.print(f"  [webqa.dim]... and {len(bundles) - 8} more[/webqa.dim]")
        console.print(
            "[webqa.dim]Each holds what was captured for that failure: screenshot, DOM, "
            "console log and network record"
            + (", plus a trace" if any(r.trace for r in summary.results) else "")
            + ".[/webqa.dim]"
        )
    elif summary.failed or summary.errored:
        console.print()
        ok("Results for each failure are recorded in .webqa/reports/last-run.json")
