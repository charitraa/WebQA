"""``webqa test`` -- run the plan's tests in a real browser."""

from __future__ import annotations

import typer

from webqa.cli.context import require_config
from webqa.cli.run_support import (
    apply_browser_flags,
    ask_for_credentials,
    confirm_target,
    ensure_reachable,
    execute,
    print_bugs,
    print_changes,
    print_summary,
    record,
    require_plan,
    resolve_target,
)
from webqa.tests.models import TestCase, TestPlan
from webqa.util.console import banner, console, warn


def register(app: typer.Typer) -> None:
    app.command("test")(test_command)


def test_command(
    url: str = typer.Argument(
        None,
        help="URL of the running application. Defaults to application.frontend_url.",
        show_default=False,
    ),
    test_id: str = typer.Option(None, "--id", help="Run a single test, e.g. --id 04."),
    page: str = typer.Option(
        None, "--page", help="Test everything on one page, e.g. --page /users."
    ),
    run_all: bool = typer.Option(False, "--all", help="Run every test in the plan."),
    category: str = typer.Option(None, "--category", "-c", help="Only run this category."),
    headed: bool = typer.Option(False, "--headed", help="Show the browser window."),
    headless: bool = typer.Option(False, "--headless", help="Hide the browser window."),
    engine: str = typer.Option(
        None, "--engine", help="playwright, or selenium to use your installed browser."
    ),
    browser: str = typer.Option(None, "--browser", help="chrome, firefox or webkit."),
    limit: int = typer.Option(None, "--limit", "-n", help="Run at most this many tests."),
    seed: int = typer.Option(
        None, "--seed", help="Test-data seed. Omit for a fresh run; pass one to replay."
    ),
    json_output: bool = typer.Option(False, "--json", help="Print results as JSON."),
    allow_changes: bool = typer.Option(
        False,
        "--allow-changes",
        help="Really save: create test records, then edit and delete only those.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the non-local confirmation."),
) -> None:
    """Execute tests against a running application."""
    config = require_config()

    if not json_output:
        banner("Browser test execution")

    plan = require_plan(config)
    target = resolve_target(url, config)
    apply_browser_flags(config, headed, headless, engine, browser)
    if allow_changes:
        config.security.save_test_records = True

    if page and not page.startswith("/"):
        console.print("[webqa.error]--page takes a path on the site, such as /users.[/webqa.error]")
        raise typer.Exit(code=2)
    selected = [] if page else _select_tests(plan, test_id, category, run_all, limit)
    # Asking for particular tests means those tests and nothing more.
    discover = config.testing.discover_pages and not (test_id or category or limit or page)
    if not selected and not discover and not page:
        warn("No tests matched the selection.")
        raise typer.Exit(code=2)

    if not json_output:
        confirm_target(target, config, selected, yes)
    ensure_reachable(target)
    if not json_output:
        ask_for_credentials(config, selected)

    summary = execute(config, target, selected, plan, seed, json_output, discover, page)
    collection, changes, recorded = record(config, summary)

    if json_output:
        console.print_json(data=summary.to_dict())
    else:
        print_summary(summary)
        print_changes(changes)
        print_bugs(collection)
        if not recorded:
            warn("This run was not added to the history database.")

    raise typer.Exit(code=summary.exit_code())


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
