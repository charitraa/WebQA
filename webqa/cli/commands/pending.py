"""Commands whose implementation phase has not landed yet.

Each one exits non-zero and prints ``NOT IMPLEMENTED`` with the phase that will
deliver it. WebQA never pretends a capability exists.
"""

from __future__ import annotations

import typer

from webqa.util.console import console, not_implemented

#: command name -> (summary, phase description)
PENDING: dict[str, tuple[str, str]] = {}


def register(app: typer.Typer) -> None:
    for name, (summary, phase) in PENDING.items():
        app.command(name, help=f"{summary} [dim](not implemented yet)[/dim]")(
            _make_stub(name, summary, phase)
        )


def _make_stub(name: str, summary: str, phase: str):
    def stub() -> None:
        not_implemented(f"`webqa {name}` -- {summary}")
        console.print(f"  [webqa.dim]Planned for: {phase}[/webqa.dim]")
        raise typer.Exit(code=3)

    stub.__name__ = f"{name}_command"
    stub.__doc__ = summary
    return stub
