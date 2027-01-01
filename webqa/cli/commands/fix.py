"""``webqa fix`` -- propose, review and verify a fix for one bug."""

from __future__ import annotations

import typer
from rich.syntax import Syntax

from webqa.agent.fixer import (
    AppliedFix,
    Fix,
    FixError,
    apply,
    latest_backup,
    propose,
    revert,
)
from webqa.cli.context import require_config
from webqa.cli.run_support import (
    apply_browser_flags,
    ensure_reachable,
    execute,
    record,
    require_plan,
    resolve_target,
)
from webqa.config.models import WebQAConfig
from webqa.providers import get_provider
from webqa.reports import bugs as bug_reports
from webqa.reports.models import BugReport
from webqa.storage.history import History
from webqa.tests.regression import (
    Selection,
    Verdict,
    baseline_from_history,
    compare,
    select,
)
from webqa.tests.results import Outcome, RunSummary
from webqa.util.console import banner, console, ok, warn
from webqa.util.git import collect as collect_git

CONFIDENCE_STYLE = {
    "confirmed": "webqa.fail",
    "likely": "webqa.warn",
    "possible": "webqa.dim",
    "unknown": "webqa.dim",
}


def register(app: typer.Typer) -> None:
    app.command("fix", hidden=True)(fix_command)


def fix_command(
    bug_id: str = typer.Argument(..., help="The bug to fix, e.g. BUG-004."),
    url: str = typer.Argument(
        None, help="URL of the running application, for verification.", show_default=False
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the proposed change and stop. Nothing is written."
    ),
    do_revert: bool = typer.Option(
        False, "--revert", help="Undo the last fix applied for this bug."
    ),
    verify: bool = typer.Option(
        True, "--verify/--no-verify", help="Re-run the bug's tests after applying."
    ),
    regression: bool = typer.Option(
        True,
        "--regression/--no-regression",
        help="After verifying, re-run what was passing to check nothing else broke.",
    ),
    revert_on_failure: bool = typer.Option(
        False,
        "--revert-on-failure",
        help="Undo the change automatically if the bug's tests still fail.",
    ),
    headed: bool = typer.Option(False, "--headed", help="Show the browser window."),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser window."),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Apply without prompting. Only after reviewing a --dry-run."
    ),
) -> None:
    """Propose a fix for a bug, apply it on confirmation, then verify it."""
    config = require_config()
    banner("AI fix")

    if do_revert:
        _revert(config, bug_id)
        return

    bug = _require_bug(config, bug_id)
    _require_permission(config)
    provider = _require_provider(config)

    console.print(f"[bold]{bug.id}[/bold]  {bug.title}")
    console.print(
        f"  [webqa.dim]severity {bug.severity.value} · diagnosis "
        f"{bug.confidence.value} · found by {', '.join(bug.test_ids)}[/webqa.dim]"
    )
    if bug.confidence.value in {"possible", "unknown"}:
        warn(
            f"This diagnosis is only '{bug.confidence.value}'. A fix built on it "
            "is a suggestion, not a correction."
        )

    console.print()
    with console.status("[webqa.ai]Asking the model for a fix...[/webqa.ai]"):
        try:
            fix = propose(bug, config, provider)
        except FixError as exc:
            console.print(f"[webqa.error]{exc}[/webqa.error]")
            raise typer.Exit(code=1) from exc

    _print_proposal(fix)
    if not fix.is_applicable:
        raise typer.Exit(code=1)

    if dry_run:
        console.print()
        console.print(
            "[webqa.dim]--dry-run: nothing was written. Re-run without it to apply."
            "[/webqa.dim]"
        )
        return

    _warn_about_uncommitted(config, fix)
    if not yes:
        console.print()
        if not typer.confirm(f"Apply this change to {len(fix.files())} file(s)?", default=False):
            console.print("[webqa.dim]Nothing was written.[/webqa.dim]")
            raise typer.Exit(code=1)

    try:
        applied = apply(fix, config)
    except FixError as exc:
        console.print(f"[webqa.error]{exc}[/webqa.error]")
        raise typer.Exit(code=1) from exc

    console.print()
    ok(f"Applied to {', '.join(applied.files)}")
    console.print(
        f"[webqa.dim]Originals saved in "
        f"{_display(applied.backup_dir, config)} — undo with "
        f"[bold]webqa fix {bug.id} --revert[/bold].[/webqa.dim]"
    )
    console.print("[webqa.dim]Nothing was committed; the change is yours to review.[/webqa.dim]")

    if not verify:
        console.print()
        warn("Not verified: the fix has not been shown to work.")
        raise typer.Exit(code=0)

    _verify(config, bug, applied, url, headed, headless, regression, revert_on_failure)


# -- preconditions --------------------------------------------------------


def _require_bug(config: WebQAConfig, bug_id: str) -> BugReport:
    collection = bug_reports.load(bug_reports.bugs_path(config))
    if collection is None:
        console.print(
            "[webqa.error]No bugs have been recorded.[/webqa.error] "
            "Run [bold]webqa test[/bold] first."
        )
        raise typer.Exit(code=2)
    bug = collection.by_id(bug_id)
    if bug is None:
        console.print(f"[webqa.error]No bug matching '{bug_id}'.[/webqa.error]")
        console.print("[webqa.dim]List them with [bold]webqa bugs[/bold].[/webqa.dim]")
        raise typer.Exit(code=2)
    return bug


def _require_permission(config: WebQAConfig) -> None:
    if config.security.allow_ai_fixes:
        return
    console.print(
        "[webqa.error]AI fixes are disabled.[/webqa.error] They modify your source, "
        "so they are off until you turn them on."
    )
    console.print(
        "  [webqa.dim]Set [bold]security.allow_ai_fixes: true[/bold] in "
        ".webqa/config.yaml to enable them.[/webqa.dim]"
    )
    raise typer.Exit(code=2)


def _require_provider(config: WebQAConfig):
    provider = get_provider(config.ai)
    if not provider.is_available():
        console.print(
            "[webqa.error]No AI provider is configured.[/webqa.error] "
            "A fix has to be written by a model; WebQA does not invent one."
        )
        console.print(
            "  [webqa.dim]Set [bold]ai.provider[/bold] in .webqa/config.yaml and "
            "export the matching API key.[/webqa.dim]"
        )
        raise typer.Exit(code=2)
    return provider


def _warn_about_uncommitted(config: WebQAConfig, fix: Fix) -> None:
    """Say so before overwriting work that is not committed."""
    git = collect_git(config.project_root)
    if not git.is_repo:
        warn("This is not a git repository, so the change cannot be undone with git.")
        return
    touched = set(fix.files()) & set(git.changed_files)
    if touched:
        warn(f"Uncommitted changes in: {', '.join(sorted(touched))}")
        console.print(
            "  [webqa.dim]WebQA backs the files up, but committing first is safer."
            "[/webqa.dim]"
        )


# -- output ---------------------------------------------------------------


def _print_proposal(fix: Fix) -> None:
    if fix.declined:
        console.print(f"[webqa.warn]No fix proposed:[/webqa.warn] {fix.declined}")
        for label, reason in fix.rejected:
            console.print(f"  [webqa.dim]{label}: {reason}[/webqa.dim]")
        if fix.rejected:
            console.print(
                "  [webqa.dim]Nothing was applied: a proposal is applied whole "
                "or not at all.[/webqa.dim]"
            )
        return

    style = CONFIDENCE_STYLE.get(fix.confidence.value, "webqa.dim")
    console.print(
        f"[webqa.title]Proposed fix[/webqa.title] {fix.summary} "
        f"[{style}]({fix.confidence.value})[/{style}]"
    )
    console.print(f"[webqa.dim]from {fix.provider}[/webqa.dim]")
    for edit in fix.edits:
        if edit.explanation:
            console.print(f"  [webqa.dim]{edit.relative}:{edit.line} — {edit.explanation}"
                          f"[/webqa.dim]")
    console.print()
    console.print(Syntax(fix.diff(), "diff", theme="ansi_dark", background_color="default"))


def _display(path, config: WebQAConfig) -> str:
    try:
        return str(path.resolve().relative_to(config.project_root))
    except ValueError:
        return str(path)


# -- verification ---------------------------------------------------------


def _verify(
    config: WebQAConfig,
    bug: BugReport,
    applied: AppliedFix,
    url: str | None,
    headed: bool,
    headless: bool,
    regression: bool,
    revert_on_failure: bool,
) -> None:
    """Re-run the bug's tests, then check nothing else broke."""
    plan = require_plan(config)
    apply_browser_flags(config, headed, headless)
    target = resolve_target(url, config)
    ensure_reachable(target)

    wanted = [test for test in plan.tests if test.id in set(bug.test_ids)]
    if not wanted:
        warn(
            f"The plan has none of the tests that found {bug.id}, so the fix "
            "cannot be verified."
        )
        raise typer.Exit(code=0)

    console.print()
    console.print(f"[webqa.title]Verifying {bug.id}[/webqa.title]")
    summary = execute(config, target, wanted, plan, seed=None, quiet=False)
    record(config, summary)

    console.print()
    _judge(config, bug, applied, summary, revert_on_failure)

    if not regression:
        console.print(
            "[webqa.dim]Regression suite skipped: nothing is claimed about the "
            "rest of the application.[/webqa.dim]"
        )
        raise typer.Exit(code=0)

    _regression_check(config, plan, target, bug)


def _judge(
    config: WebQAConfig,
    bug: BugReport,
    applied: AppliedFix,
    summary: RunSummary,
    revert_on_failure: bool,
) -> None:
    """Decide whether the fix worked, from what the re-run observed.

    The question is whether *the bug* still reproduces, not whether every test
    that once found it now passes. A test can keep failing for a different
    reason -- fixing a crash can reveal the slow request it was hiding -- and
    reverting a working fix because of that would be wrong.
    """
    reproduced = _reproduces(summary, bug, config)
    failures = [r for r in summary.results if r.outcome is not Outcome.PASSED]

    if reproduced:
        console.print(f"[webqa.fail]{bug.id} still reproduces:[/webqa.fail] {_outcomes(summary)}")
        _offer_revert(config, bug, applied, revert_on_failure)

    with History(config) as history:
        previously = history.last_known_outcomes()
    newly_broken = [
        result
        for result in failures
        if (entry := previously.get(result.test_id)) is not None
        and entry.outcome == Outcome.PASSED.value
    ]
    if newly_broken:
        console.print(
            f"[webqa.fail]{bug.id} no longer reproduces, but the change broke "
            f"test(s) that were passing:[/webqa.fail]"
        )
        for result in newly_broken:
            console.print(f"  [webqa.fail]{result.test_id}[/webqa.fail] {result.name}")
        _offer_revert(config, bug, applied, revert_on_failure)

    ok(f"{bug.id} no longer reproduces: {_outcomes(summary)}")
    if failures:
        console.print()
        warn(
            f"{len(failures)} of its test(s) still fail, for a different reason "
            "than the bug being fixed:"
        )
        for result in failures:
            cause = result.analysis.primary() if result.analysis else None
            detail = cause.summary if cause else result.message
            console.print(f"  [webqa.warn]{result.test_id}[/webqa.warn] {result.name}")
            if detail:
                console.print(f"        [webqa.dim]{detail}[/webqa.dim]")
        console.print(
            "[webqa.dim]Those are separate findings; the next run files them as "
            "their own bugs.[/webqa.dim]"
        )


def _reproduces(summary: RunSummary, bug: BugReport, config: WebQAConfig) -> bool:
    """Whether this run found the same defect again.

    Identity is the bug's fingerprint -- the same thing that groups sightings
    across runs -- so "the same defect" means the same defect, not merely
    "a test failed again".
    """
    collection = bug_reports.build(summary, config)
    return any(found.fingerprint == bug.fingerprint for found in collection.bugs)


def _offer_revert(
    config: WebQAConfig, bug: BugReport, applied: AppliedFix, revert_on_failure: bool
) -> None:
    if revert_on_failure:
        restored = revert(applied.backup_dir, config)
        warn(f"Reverted {', '.join(restored)} (--revert-on-failure).")
        raise typer.Exit(code=1)
    console.print(
        f"[webqa.dim]The change is still applied. Undo it with "
        f"[bold]webqa fix {bug.id} --revert[/bold].[/webqa.dim]"
    )
    raise typer.Exit(code=1)


def _regression_check(config: WebQAConfig, plan, target: str, bug: BugReport) -> None:
    """A fix is only good if it did not break something that worked."""
    with History(config) as history:
        baseline = baseline_from_history(history)

    tests, _excluded = select(plan, baseline, Selection.PASSING)
    tests = [test for test in tests if test.id not in set(bug.test_ids)]
    if not tests:
        console.print(
            "[webqa.dim]No previously-passing tests to re-run, so nothing is "
            "claimed about side effects.[/webqa.dim]"
        )
        return

    console.print()
    console.print(
        f"[webqa.title]Checking for side effects[/webqa.title] "
        f"[webqa.dim]({len(tests)} previously-passing test(s))[/webqa.dim]"
    )
    summary = execute(config, target, tests, plan, seed=None, quiet=False)
    record(config, summary)
    report = compare(summary, baseline)

    console.print()
    if report.has_regressions:
        console.print("[webqa.fail]The fix broke something that was working:[/webqa.fail]")
        for comparison in report.regressions:
            console.print(
                f"  [webqa.fail]{comparison.test_id}[/webqa.fail] {comparison.name} "
                f"[webqa.dim](was {comparison.previous})[/webqa.dim]"
            )
        console.print(
            f"[webqa.dim]Undo with [bold]webqa fix {bug.id} --revert[/bold].[/webqa.dim]"
        )
        raise typer.Exit(code=1)

    ok(f"No regressions in {len(report.of(Verdict.STILL_PASSING))} re-run test(s).")


def _outcomes(summary: RunSummary) -> str:
    return ", ".join(
        f"{result.test_id} {result.outcome.value}" for result in summary.results
    )


# -- revert ---------------------------------------------------------------


def _revert(config: WebQAConfig, bug_id: str) -> None:
    backup = latest_backup(config, bug_id)
    if backup is None:
        console.print(
            f"[webqa.error]No fix has been applied for '{bug_id}'.[/webqa.error]"
        )
        raise typer.Exit(code=2)
    try:
        restored = revert(backup, config)
    except FixError as exc:
        console.print(f"[webqa.error]{exc}[/webqa.error]")
        raise typer.Exit(code=1) from exc

    ok(f"Restored {', '.join(restored)}")
    console.print(f"[webqa.dim]from {_display(backup, config)}[/webqa.dim]")
