"""``webqa report`` -- write the run up as Markdown, HTML or JSON."""

from __future__ import annotations

from pathlib import Path

import typer

from webqa.cli.context import require_config
from webqa.config.models import WebQAConfig
from webqa.reports import bugs as bug_reports
from webqa.reports import html as html_report
from webqa.reports import json as json_report
from webqa.reports import markdown as markdown_report
from webqa.reports.models import BugCollection
from webqa.tests.results import RunSummary
from webqa.tests.storage import last_run_path, load_run
from webqa.util.console import banner, console, ok

FORMATS = ("md", "html", "json")
EXTENSIONS = {"md": "md", "html": "html", "json": "json"}


def register(app: typer.Typer) -> None:
    app.command("report")(report_command)


def report_command(
    report_format: str = typer.Option(
        "all", "--format", "-f", help="md, html, json, or all."
    ),
    output: Path = typer.Option(
        None, "--output", "-o", help="Write here instead of .webqa/reports/."
    ),
    stdout: bool = typer.Option(
        False, "--stdout", help="Print the report instead of writing a file."
    ),
) -> None:
    """Generate a report from the most recent run."""
    config = require_config()
    collection = bug_reports.load(bug_reports.bugs_path(config))
    summary = load_run(last_run_path(config))

    if collection is None and summary is None:
        console.print(
            "[webqa.error]Nothing to report.[/webqa.error] "
            "Run [bold]webqa test[/bold] first."
        )
        raise typer.Exit(code=2)
    if collection is None:
        # A run with no failures records no bugs; the report is still valid.
        collection = BugCollection(
            run_id=summary.run_id if summary else "",
            target_url=summary.target_url if summary else "",
            project_name=config.project.name,
            tests_run=summary.total if summary else 0,
            tests_passed=summary.passed if summary else 0,
            tests_failed=summary.failed if summary else 0,
            tests_errored=summary.errored if summary else 0,
            tests_skipped=summary.skipped if summary else 0,
        )

    wanted = _formats(report_format)

    if stdout:
        if len(wanted) != 1:
            console.print(
                "[webqa.error]--stdout needs one format[/webqa.error], "
                "for example [bold]--format md[/bold]."
            )
            raise typer.Exit(code=2)
        console.print(_render(wanted[0], collection, summary, None, config), markup=False)
        return

    banner("Report")
    written: list[Path] = []
    for name in wanted:
        path = _destination(name, output, config, single=len(wanted) == 1)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            _render(name, collection, summary, path, config), encoding="utf-8"
        )
        written.append(path)

    for path in written:
        ok(f"Wrote {_display(path, config)}")
    if collection.bugs:
        counts = collection.counts()
        console.print()
        console.print(
            f"[webqa.dim]{len(collection.bugs)} bug(s) — "
            + "  ".join(f"{level}: {count}" for level, count in counts.items() if count)
            + "[/webqa.dim]"
        )


# -- helpers --------------------------------------------------------------


def _formats(value: str) -> list[str]:
    wanted = (value or "all").strip().lower()
    if wanted == "all":
        return list(FORMATS)
    if wanted in {"markdown"}:
        return ["md"]
    if wanted not in FORMATS:
        console.print(
            f"[webqa.error]Unknown format '{value}'.[/webqa.error] "
            f"Use one of: {', '.join(FORMATS)}, all."
        )
        raise typer.Exit(code=2)
    return [wanted]


def _render(
    name: str,
    collection: BugCollection,
    summary: RunSummary | None,
    path: Path | None,
    config: WebQAConfig,
) -> str:
    if name == "md":
        return markdown_report.render(collection, summary)
    if name == "json":
        return json_report.render(collection, summary)
    return html_report.render(
        collection, summary, output_path=path, project_root=config.project_root
    )


def _destination(
    name: str, output: Path | None, config: WebQAConfig, single: bool
) -> Path:
    extension = EXTENSIONS[name]
    if output is None:
        return config.reports_dir / f"report.{extension}"
    if output.is_dir() or output.suffix == "":
        return output / f"report.{extension}"
    # An explicit filename is honoured only when it is the only format asked
    # for; otherwise formats would overwrite each other.
    if single:
        return output
    return output.with_suffix(f".{extension}")


def _display(path: Path, config: WebQAConfig) -> str:
    try:
        return str(path.resolve().relative_to(config.project_root))
    except ValueError:
        return str(path)
