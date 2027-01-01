"""``webqa plan`` -- generate a test plan from the project analysis."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from webqa.agent.planner import AIPlanner, merge_ai_tests
from webqa.cli.context import require_analysis, require_config
from webqa.providers import get_provider
from webqa.tests.categories import CATEGORY_ORDER
from webqa.tests.generator import TestGenerator, fingerprint
from webqa.tests.models import TestCategory, TestPlan
from webqa.tests.storage import load_plan, plan_path, save_plan
from webqa.util.console import banner, console, info, ok, warn
from webqa.util.redaction import secret_values_from_env


def register(app: typer.Typer) -> None:
    app.command("plan")(plan_command)


def plan_command(
    show: bool = typer.Option(False, "--show", help="Print the full plan instead of a summary."),
    category: str = typer.Option(
        None, "--category", "-c", help="Only generate tests in this category."
    ),
    use_ai: bool = typer.Option(
        False, "--ai", hidden=True, help="Ask the configured provider for additional tests."
    ),
    no_ai: bool = typer.Option(False, "--no-ai", hidden=True, help="Skip that step."),
    steps: bool = typer.Option(False, "--steps", help="Show every step of every test."),
    json_output: bool = typer.Option(False, "--json", help="Print the plan as JSON."),
    output: Path = typer.Option(None, "--output", "-o", help="Write the plan to this path."),
    force: bool = typer.Option(
        False, "--force", help="Overwrite an existing plan without asking."
    ),
) -> None:
    """Generate a structured, reproducible test plan."""
    config = require_config()
    analysis = require_analysis(config)

    if not json_output:
        banner("Test plan generation")

    destination = output or plan_path(config)
    existing = load_plan(destination)
    if existing is not None and not force and not json_output:
        warn(f"A plan already exists at {_display(destination, config.project_root)}")
        if not typer.confirm("Regenerate it?", default=True):
            raise typer.Exit(code=0)

    if not json_output:
        _warn_if_analysis_is_stale(analysis, existing)

    generator = TestGenerator(analysis, project_name=config.project.name)
    plan = generator.generate()

    if category:
        wanted = _parse_category(category)
        plan.tests = [t for t in plan.tests if t.category is wanted]
        plan.renumber()

    if use_ai and not no_ai:
        _run_ai_enrichment(plan, analysis, config, json_output)

    problems = plan.validate_all()
    if problems and not json_output:
        warn(f"{len(problems)} generated test(s) failed validation and were kept out:")
        for test_id, issues in list(problems.items())[:5]:
            console.print(f"    [webqa.dim]{test_id}:[/webqa.dim] {'; '.join(issues)}")
        plan.tests = [t for t in plan.tests if t.id not in problems]
        plan.renumber()

    saved = save_plan(plan, destination)

    if json_output:
        console.print_json(data=plan.to_dict())
        return

    _print_summary(plan)
    if show or steps:
        _print_tests(plan, with_steps=steps)

    console.print()
    ok(f"Plan saved to {_display(saved, config.project_root)}")
    console.print(
        "[webqa.dim]Next:[/webqa.dim] [bold]webqa plan --show[/bold] to review, "
        "or [bold]webqa test[/bold] to run it."
    )


# -- helpers --------------------------------------------------------------


def _run_ai_enrichment(plan: TestPlan, analysis, config, quiet: bool) -> None:
    provider = get_provider(config.ai)
    provider.set_extra_secrets(secret_values_from_env(config))

    if not provider.is_available():
        warn(
            f"AI provider '{config.ai.provider}' is not available "
            "(missing API key?). The plan is deterministic only."
        )
        return

    planner = AIPlanner(
        provider,
        analysis,
        allow_destructive=config.security.allow_destructive_actions,
    )
    with console.status(
        f"[webqa.ai]Asking {provider.describe()} for additional tests...", spinner="dots"
    ):
        result = planner.enrich(plan)

    if result.error:
        warn(f"AI planning did not contribute: {result.error}")
        return

    merge_ai_tests(plan, result, provider)
    ok(f"AI proposed {len(result.accepted) + len(result.rejected)} test(s); "
       f"{len(result.accepted)} accepted")
    if result.rejected:
        warn(f"{len(result.rejected)} proposal(s) rejected by validation:")
        for rejected in result.rejected[:5]:
            console.print(
                f"    [webqa.dim]{rejected.name}:[/webqa.dim] {'; '.join(rejected.reasons[:3])}"
            )
    if result.prompt_tokens:
        console.print(
            f"[webqa.dim]Tokens: {result.prompt_tokens} in, "
            f"{result.completion_tokens or 0} out[/webqa.dim]"
        )


def _warn_if_analysis_is_stale(analysis, existing: TestPlan | None) -> None:
    if existing is None or not existing.analysis_fingerprint:
        return
    if existing.analysis_fingerprint != fingerprint(analysis):
        info("The source has changed since the previous plan was generated.")


def _parse_category(value: str) -> TestCategory:
    normalised = value.strip().lower().replace("-", "_")
    for member in TestCategory:
        if member.value == normalised:
            return member
    valid = ", ".join(c.value for c in TestCategory)
    console.print(f"[webqa.error]Unknown category '{value}'.[/webqa.error] Valid: {valid}")
    raise typer.Exit(code=2)


def _print_summary(plan: TestPlan) -> None:
    console.print(f"[webqa.title]Generated {len(plan.tests)} test(s)[/webqa.title]")
    if not any("explore" in test.tags for test in plan.tests):
        console.print(
            "No pages could be read from the source. [bold]webqa test[/bold] finds them in "
            "the browser by following links, and tests each one."
        )
    generator_line = f"Generator: {plan.generator}"
    if plan.ai_model:
        generator_line += f" ({plan.ai_provider}:{plan.ai_model})"
    console.print(f"[webqa.dim]{generator_line}[/webqa.dim]")
    console.print()

    counts = plan.category_counts()
    table = Table(show_header=True, header_style="webqa.title", box=None, padding=(0, 2, 0, 0))
    table.add_column("Category")
    table.add_column("Tests", justify="right")
    for category in CATEGORY_ORDER:
        count = counts.get(category.value, 0)
        if count:
            table.add_row(category.value, str(count))
    console.print(table)
    console.print()

    priorities = plan.priority_counts()
    parts = [
        f"{name}: {priorities.get(name, 0)}"
        for name in ("critical", "high", "medium", "low")
        if priorities.get(name)
    ]
    console.print(f"[webqa.dim]Priority — {'  '.join(parts)}[/webqa.dim]")

    destructive = [t for t in plan.tests if t.destructive]
    credentialed = [t for t in plan.tests if t.requires_credentials]
    if destructive:
        console.print(
            f"[webqa.warn]{len(destructive)} test(s) change server state[/webqa.warn] "
            "[webqa.dim](need security.allow_destructive_actions)[/webqa.dim]"
        )
    if credentialed:
        console.print(
            f"[webqa.dim]{len(credentialed)} test(s) need test-account credentials[/webqa.dim]"
        )

    if plan.notes:
        console.print()
        console.print("[webqa.title]Notes[/webqa.title]")
        for note in plan.notes:
            console.print(f"  [webqa.dim]•[/webqa.dim] {note}")


def _print_tests(plan: TestPlan, with_steps: bool) -> None:
    console.print()
    for category in CATEGORY_ORDER:
        tests = plan.by_category(category)
        if not tests:
            continue
        console.print(f"[webqa.title]{category.value.replace('_', ' ').title()}[/webqa.title]")
        for test in tests:
            flags = []
            if test.destructive:
                flags.append("[webqa.warn]destructive[/webqa.warn]")
            if test.requires_credentials:
                flags.append("[webqa.dim]needs credentials[/webqa.dim]")
            if test.generated_by == "ai":
                flags.append("[webqa.ai]ai[/webqa.ai]")
            suffix = f"  {' '.join(flags)}" if flags else ""
            console.print(
                f"  [bold]{test.id}[/bold] {test.name} "
                f"[webqa.dim]({test.priority.value})[/webqa.dim]{suffix}"
            )
            if test.rationale:
                console.print(f"      [webqa.dim]why: {test.rationale}[/webqa.dim]")
            if with_steps:
                for index, step in enumerate(test.steps, start=1):
                    console.print(f"      [webqa.dim]{index}.[/webqa.dim] {step.describe()}")
                for expectation in test.expected:
                    marker = "~" if expectation.soft else "="
                    console.print(
                        f"      [webqa.dim]{marker}[/webqa.dim] expect {expectation.describe()}"
                    )
            console.print()


def _display(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)
