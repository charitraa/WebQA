"""The Selenium engine: WebQA in the Chrome or Firefox already installed.

Playwright runs its own browser builds. This engine drives the browser people
actually use, through that browser's WebDriver. Selenium Manager fetches the
matching driver the first time, so there is nothing else to install.
"""

from __future__ import annotations

import os
from pathlib import Path

from webqa.browser.bidi import BiDiError, BiDiObserver, ChromeGuard, is_favicon
from webqa.browser.console import ConsoleEntry, ConsoleRecorder
from webqa.browser.manager import (
    BrowserManager,
    BrowserUnavailable,
    LaunchInfo,
    WriteGuard,
)
from webqa.browser.selenium_page import SeleniumPage
from webqa.util.logging import get_logger
from webqa.util.redaction import redact_text

log = get_logger("browser.selenium")


class _ChromeConsole(ConsoleRecorder):
    """Adds what Chrome itself logs, such as "Failed to load resource".

    BiDi carries only what the page logged and threw. Chrome reports its own
    messages through the driver's log, which has to be polled.
    """

    def __init__(self, secret_values: list[str] | None, driver) -> None:
        super().__init__(secret_values)
        self._driver = driver

    def poll(self) -> None:
        try:
            messages = self._driver.get_log("browser")
        except Exception as exc:  # noqa: BLE001 - extra evidence, never fatal
            log.debug("could not read Chrome's log: %s", exc)
            return
        for message in messages:
            # These two sources already arrived over BiDi, except that BiDi
            # leaves out Chrome's own explanation of a CORS refusal.
            if (
                message.get("source") in {"console-api", "javascript"}
                and "blocked by CORS policy" not in message["message"]
            ):
                continue
            if message.get("level") != "SEVERE":
                continue
            url, separator, text = message["message"].partition(" - ")
            if is_favicon(url):
                continue
            self.entries.append(
                ConsoleEntry(
                    level="error",
                    text=redact_text(text if separator else url, self.secret_values),
                    location=redact_text(url, self.secret_values) if separator else None,
                )
            )

    def clear(self) -> None:
        self.poll()  # drain, so an earlier test's messages are not ours
        super().clear()


class _SeleniumPage(SeleniumPage):
    """Collects Chrome's own log whenever WebQA stops to let the page settle."""

    console: ConsoleRecorder | None = None

    def wait_for_timeout(self, timeout: float) -> None:
        super().wait_for_timeout(timeout)
        if isinstance(self.console, _ChromeConsole):
            self.console.poll()


class _Cookies:
    """The cookie operations WebQA needs, across every domain."""

    def __init__(self, observer: BiDiObserver) -> None:
        self._observer = observer

    def _call(self, method: str) -> dict:
        if self._observer.connection is None:
            raise BiDiError("the browser is not connected")
        return self._observer.connection.call(method, {})

    def cookies(self) -> list[dict]:
        return self._call("storage.getCookies").get("cookies") or []

    def clear_cookies(self) -> None:
        self._call("storage.deleteCookies")


class SeleniumManager(BrowserManager):
    """Same contract as :class:`BrowserManager`, driven through WebDriver.

    There is no trace recording: that is a Playwright feature, and a run
    reports no trace rather than an empty one.
    """

    def __init__(
        self,
        config,
        secret_values: list[str] | None = None,
        trace_dir: Path | None = None,
    ) -> None:
        super().__init__(config, secret_values, trace_dir)
        self._driver = None
        self._observer: BiDiObserver | None = None
        self._offline = False
        self._chrome_guard: ChromeGuard | None = None

    def start(self) -> LaunchInfo:
        try:
            import selenium  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on install
            raise BrowserUnavailable(
                "Selenium is not installed. Run: pip install selenium"
            ) from exc

        browser = self.config.browser
        # Selenium Manager reports usage statistics unless told not to.
        os.environ.setdefault("SE_AVOID_STATS", "true")
        try:
            self._driver = self._launch()
        except BrowserUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            reason = getattr(exc, "msg", None) or str(exc)
            raise BrowserUnavailable(
                f"Could not launch {browser.browser} with Selenium: {reason}\n"
                "Check that the browser is installed. The first run also needs "
                "internet access, to download the matching driver."
            ) from exc

        try:
            self._connect()
        except Exception as exc:  # noqa: BLE001
            self.stop()
            raise BrowserUnavailable(
                f"The browser started but cannot be observed over WebDriver BiDi: {exc}\n"
                "WebQA judges tests by network and console activity, so it will not "
                "run without it. Update the browser, or use --engine playwright."
            ) from exc

        capabilities = self._driver.capabilities
        self.launch_info = LaunchInfo(
            browser_name=f"{capabilities.get('browserName', browser.browser)} (selenium)",
            version=capabilities.get("browserVersion", "unknown"),
            headless=browser.headless,
        )
        return self.launch_info

    def _launch(self):
        from selenium import webdriver

        name = self.config.browser.browser
        headless = self.config.browser.headless
        if name == "chromium":
            options = webdriver.ChromeOptions()
            options.add_argument("--no-first-run")
            options.add_argument("--disable-search-engine-choice-screen")
            if headless:
                options.add_argument("--headless=new")
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                options.add_argument("--no-sandbox")  # Chrome refuses root otherwise
            # Without these, Chrome covers the page with "change your password"
            # as soon as a test signs in with a well-known one.
            options.add_experimental_option(
                "prefs",
                {
                    "credentials_enable_service": False,
                    "profile.password_manager_enabled": False,
                    "profile.password_manager_leak_detection": False,
                },
            )
            options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
            driver_class = webdriver.Chrome
        elif name == "firefox":
            options = webdriver.FirefoxOptions()
            if headless:
                options.add_argument("-headless")
            options.set_preference("signon.rememberSignons", False)
            driver_class = webdriver.Firefox
        else:
            raise BrowserUnavailable(
                f"The Selenium engine supports chromium and firefox, not {name}. "
                "Use --engine playwright for it."
            )

        options.page_load_strategy = "eager"
        options.accept_insecure_certs = True
        options.set_capability("webSocketUrl", True)
        # An unexpected alert() is dismissed, as it is under Playwright.
        options.unhandled_prompt_behavior = "dismiss"
        return driver_class(options=options)

    def _connect(self) -> None:
        driver, browser = self._driver, self.config.browser
        timeout_ms = self.config.testing.timeout
        driver.set_page_load_timeout(timeout_ms / 1000)
        driver.set_script_timeout(timeout_ms / 1000)

        if driver.capabilities.get("browserName", "").startswith("chrome"):
            self.console = _ChromeConsole(self.secret_values, driver)

        url = driver.capabilities.get("webSocketUrl")
        if not isinstance(url, str):
            raise BiDiError("this browser version does not offer BiDi")
        context = driver.current_window_handle
        self._observer = BiDiObserver(self.network, self.console)
        self._observer.start(url, context)
        self._observer.connection.call(
            "browsingContext.setViewport",
            {
                "context": context,
                "viewport": {
                    "width": browser.viewport_width,
                    "height": browser.viewport_height,
                },
            },
        )
        self.page = _SeleniumPage(
            driver, self._observer, context, timeout_ms, slow_mo=browser.slow_mo
        )
        self.page.console = self.console
        self.context = _Cookies(self._observer)
        address = (driver.capabilities.get("goog:chromeOptions") or {}).get("debuggerAddress")
        if address:
            self._chrome_guard = ChromeGuard(address, context, self._observer)

    def stop(self) -> None:
        for closer in (
            lambda: self._chrome_guard.set(None) if self._chrome_guard else None,
            lambda: self._observer.stop() if self._observer else None,
            lambda: self._driver.quit() if self._driver else None,
        ):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - teardown must not raise
                log.debug("error during browser teardown: %s", exc)
        self._observer = None
        self._driver = None
        self._chrome_guard = None
        self.context = None
        self.page = None

    def set_write_guard(self, guard: WriteGuard | None) -> None:
        if self._chrome_guard is not None:
            self._chrome_guard.set(guard)
        elif self._observer is not None:
            self._observer.set_guard(guard)
        self._write_guard = guard

    def set_action_timeout(self, timeout_ms: int | None = None) -> None:
        if self.page is not None:
            self.page.timeout_ms = timeout_ms or self.config.testing.timeout

    def _write_cookies(self, cookies: list[dict]) -> None:
        for cookie in cookies:
            # `size` is reported but not accepted back.
            kept = {
                key: cookie[key]
                for key in ("name", "value", "domain", "path", "httpOnly", "secure",
                            "sameSite", "expiry")
                if cookie.get(key) is not None
            }
            if kept.get("sameSite") == "none" and not kept.get("secure"):
                # How Chrome reports a cookie that set none, and then refuses.
                del kept["sameSite"]
            self._observer.connection.call("storage.setCookie", {"cookie": kept})

    def set_offline(self, offline: bool) -> None:
        if self._observer is None or offline == self._offline:
            return
        self._observer.connection.call(
            "emulation.setNetworkConditions",
            {
                "networkConditions": {"type": "offline"} if offline else None,
                "contexts": [self.page.context],
            },
        )
        self._offline = offline
