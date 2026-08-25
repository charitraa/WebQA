"""Logging configured to write into ``.webqa/`` and redact secrets."""

from __future__ import annotations

import logging
from pathlib import Path

from rich.logging import RichHandler

from webqa.util.console import console

LOGGER_NAME = "webqa"


class RedactingFilter(logging.Filter):
    """Scrub credential-shaped text from every log record."""

    def __init__(self, extra_values: list[str] | None = None) -> None:
        super().__init__()
        self.extra_values = extra_values or []

    def filter(self, record: logging.LogRecord) -> bool:
        from webqa.util.redaction import redact_text

        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg, self.extra_values)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_text(v, self.extra_values) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            else:
                record.args = tuple(
                    redact_text(a, self.extra_values) if isinstance(a, str) else a
                    for a in record.args
                )
        return True


def get_logger(name: str | None = None) -> logging.Logger:
    return logging.getLogger(LOGGER_NAME if name is None else f"{LOGGER_NAME}.{name}")


def configure_logging(
    verbose: bool = False,
    log_file: Path | None = None,
    extra_secret_values: list[str] | None = None,
) -> logging.Logger:
    """Configure the ``webqa`` logger. Safe to call more than once."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    redactor = RedactingFilter(extra_secret_values)

    handler: logging.Handler = RichHandler(
        console=console,
        show_time=False,
        show_path=verbose,
        rich_tracebacks=True,
        markup=False,
    )
    handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
    handler.addFilter(redactor)
    logger.addHandler(handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-8s %(name)s %(message)s")
        )
        file_handler.addFilter(redactor)
        logger.addHandler(file_handler)

    return logger
