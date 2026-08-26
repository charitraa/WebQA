"""WebQA command-line entry point."""

from __future__ import annotations

import typer

from webqa import __version__
from webqa.util.console import console, err_console
from webqa.util.logging import configure_logging

app = typer.Typer(
    name="webqa",
    help="AI-powered autonomous web application testing.",
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"webqa {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show debug logging.", is_eager=True
    ),
    version: bool = typer.Option(
        False,
        "--version",
        help="Show the WebQA version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """AI-powered autonomous web application testing."""
    configure_logging(verbose=verbose)


def _register_commands() -> None:
    """Register every implemented command.

    Commands for phases that are not built yet are registered from
    ``webqa.cli.commands.pending`` and say so explicitly when run, rather than
    pretending to work.
    """
    from webqa.cli.commands import (
        bugs,
        fix,
        history,
        init,
        pending,
        plan,
        regression,
        report,
        scan,
        status,
        test,
    )

    init.register(app)
    scan.register(app)
    plan.register(app)
    test.register(app)
    regression.register(app)
    bugs.register(app)
    fix.register(app)
    report.register(app)
    history.register(app)
    status.register(app)
    pending.register(app)


_register_commands()


def run() -> None:
    """Console-script entry point with friendly top-level error handling."""
    try:
        app()
    except KeyboardInterrupt:
        err_console.print("\n[webqa.warn]Interrupted.[/webqa.warn]")
        raise SystemExit(130) from None


if __name__ == "__main__":
    run()
