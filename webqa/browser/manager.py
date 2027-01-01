"""Browser lifecycle.

Owns the Playwright process, browser, context and page, and wires the network
and console recorders to them. Used as a context manager so a crashed run never
leaves a browser behind.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from webqa.browser import storage as browser_storage
from webqa.browser.console import ConsoleRecorder
from webqa.browser.network import NetworkRecorder
from webqa.config.models import WebQAConfig
from webqa.util.logging import get_logger

log = get_logger("browser.manager")


class BrowserUnavailable(RuntimeError):
    """Playwright or its browser binaries are not installed."""


@dataclass
class LaunchInfo:
    """What actually launched, for reporting rather than assuming."""

    browser_name: str
    version: str
    headless: bool


def create_manager(
    config: WebQAConfig,
    secret_values: list[str] | None = None,
    trace_dir: Path | None = None,
) -> BrowserManager:
    """The manager for the configured ``browser.engine``."""
    if config.browser.engine == "selenium":
        from webqa.browser.selenium_manager import SeleniumManager

        return SeleniumManager(config, secret_values, trace_dir)
    return BrowserManager(config, secret_values, trace_dir)


class BrowserManager:
    """Launches a real browser and exposes one page plus its recorders."""

    def __init__(
        self,
        config: WebQAConfig,
        secret_values: list[str] | None = None,
        trace_dir: Path | None = None,
    ) -> None:
        self.config = config
        self.secret_values = secret_values or []
        self.trace_dir = trace_dir
        self._playwright = None
        self._browser = None
        self.context = None
        self.page = None
        self.network = NetworkRecorder(self.secret_values)
        self.console = ConsoleRecorder(self.secret_values)
        self.launch_info: LaunchInfo | None = None
        self._tracing = False
        self._chunk_open = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> BrowserManager:
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def start(self) -> LaunchInfo:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover - depends on install
            raise BrowserUnavailable(
                "Playwright is not installed. Run: pip install playwright"
            ) from exc

        browser_config = self.config.browser
        self._playwright = sync_playwright().start()

        launcher = getattr(self._playwright, browser_config.browser, None)
        if launcher is None:
            self.stop()
            raise BrowserUnavailable(f"Unknown browser '{browser_config.browser}'")

        try:
            self._browser = launcher.launch(
                headless=browser_config.headless,
                slow_mo=browser_config.slow_mo or 0,
            )
        except Exception as exc:  # noqa: BLE001
            self.stop()
            raise BrowserUnavailable(
                f"Could not launch {browser_config.browser}: {exc}\n"
                f"Install the browser with: playwright install {browser_config.browser}"
            ) from exc

        self.context = self._browser.new_context(
            viewport={
                "width": browser_config.viewport_width,
                "height": browser_config.viewport_height,
            },
            ignore_https_errors=True,
        )
        self.context.set_default_timeout(self.config.testing.timeout)

        if browser_config.trace != "off" and self.trace_dir is not None:
            try:
                self.context.tracing.start(screenshots=True, snapshots=True, sources=False)
                self._tracing = True
            except Exception as exc:  # noqa: BLE001 - tracing is best-effort
                log.debug("could not start tracing: %s", exc)

        self.network.attach(self.context)
        self.page = self.context.new_page()
        self.console.attach(self.page)

        self.launch_info = LaunchInfo(
            browser_name=browser_config.browser,
            version=getattr(self._browser, "version", "unknown"),
            headless=browser_config.headless,
        )
        log.debug("launched %s %s", self.launch_info.browser_name, self.launch_info.version)
        return self.launch_info

    def stop(self) -> None:
        for closer in (
            lambda: self.context.close() if self.context else None,
            lambda: self._browser.close() if self._browser else None,
            lambda: self._playwright.stop() if self._playwright else None,
        ):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - teardown must not raise
                log.debug("error during browser teardown: %s", exc)
        self.context = None
        self._browser = None
        self._playwright = None
        self.page = None

    # -- per-test helpers --------------------------------------------------

    def start_test_trace(self, title: str) -> bool:
        """Begin a trace chunk for one test.

        One recording covers the whole run, but each test gets its own chunk so
        a trace can be saved -- or discarded -- per test rather than producing
        a single archive covering everything.
        """
        if not self._tracing or self.context is None:
            return False
        try:
            self.context.tracing.start_chunk(title=title)
        except Exception as exc:  # noqa: BLE001 - tracing is best-effort
            log.debug("could not start a trace chunk: %s", exc)
            return False
        self._chunk_open = True
        return True

    def stop_test_trace(self, path: Path | None) -> Path | None:
        """End the current chunk, writing it to *path* or discarding it.

        Returns the path only when a trace file really exists there, so a
        result never points at a trace that was not written.
        """
        if not self._chunk_open or self.context is None:
            return None
        self._chunk_open = False
        try:
            if path is None:
                self.context.tracing.stop_chunk()
                return None
            path.parent.mkdir(parents=True, exist_ok=True)
            self.context.tracing.stop_chunk(path=str(path))
        except Exception as exc:  # noqa: BLE001
            log.debug("could not save trace chunk: %s", exc)
            return None
        if path.is_file() and path.stat().st_size > 0:
            return path
        return None

    def reset_state(self) -> None:
        """Clear cookies and web storage, returning to a signed-out browser."""
        if self.context is None:
            return
        try:
            self.context.clear_cookies()
        except Exception as exc:  # noqa: BLE001
            log.debug("could not clear cookies: %s", exc)
        if self.page is None:
            return
        try:
            self.page.evaluate(
                "() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }"
            )
        except Exception as exc:  # noqa: BLE001 - about:blank has no storage
            log.debug("could not clear web storage: %s", exc)

    def set_offline(self, offline: bool) -> None:
        if self.context is None:
            return
        self.context.set_offline(offline)

    def read_storage(self) -> dict[str, dict[str, str]]:
        """Read localStorage and sessionStorage.

        Values are redacted at capture time by :mod:`webqa.browser.storage`;
        expectations assert on key presence, never on a stored value.
        """
        state = browser_storage.read(self.page, self.context, self.secret_values)
        return state.as_mapping()
