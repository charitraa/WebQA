"""The browser tool layer.

Each :class:`~webqa.tests.models.ActionType` maps to exactly one method here.
This is the complete set of things WebQA can do to a browser -- a plan chooses
*which* action to run, never how, and there is no action that executes code.

Every action returns an :class:`ActionOutcome` recording what actually
happened, including which selector strategy worked. Nothing is assumed to have
succeeded.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from webqa.browser.dom import PageSnapshot, SelectorResolver, snapshot
from webqa.browser.manager import BrowserManager
from webqa.browser.screenshots import Screenshot, capture, enabled
from webqa.tests.models import ActionType, TestStep
from webqa.util.logging import get_logger
from webqa.util.paths import safe_slug

log = get_logger("browser.actions")

SCROLL_PIXELS = 600

#: Time allowed for a framework to commit a state or route change.
COMMIT_MS = 300


class ActionError(RuntimeError):
    """An action could not be performed."""


#: Said of a button that cannot be pressed, such as "Save" on an empty form.
DISABLED = "the button is disabled"
#: How long a button may stay disabled while the page is still loading.
ENABLE_SECONDS = 5.0


@dataclass
class ActionOutcome:
    """The observed result of one action."""

    action: str
    ok: bool
    detail: str = ""
    #: Which selector strategy located the element, when one was needed.
    selector_strategy: str | None = None
    error: str | None = None
    duration_ms: float = 0.0
    #: Data returned by an inspect_* action.
    data: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ok": self.ok,
            "detail": self.detail,
            "selector_strategy": self.selector_strategy,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


@dataclass
class ActionContext:
    """Everything an action needs beyond the browser itself."""

    base_url: str
    #: Resolves ``{{placeholders}}`` immediately before use, never at plan time.
    resolve_value: Any = None
    #: Signs in using configured credentials; supplied by the executor.
    login: Any = None
    #: Uses every control on a page; supplied by the executor.
    explore: Any = None
    #: The app keeps its routes after a ``#``.
    hash_routing: bool = False
    upload_root: Path | None = None
    failed_selectors: list[dict] = field(default_factory=list)
    #: Where an explicit `screenshot` step writes. Without one, the action
    #: reports that nothing was captured rather than inventing a location.
    screenshot_dir: Path | None = None
    screenshot_policy: str = "retain-on-failure"


class ActionExecutor:
    """Performs test steps against a live page."""

    def __init__(self, manager: BrowserManager, context: ActionContext) -> None:
        self.manager = manager
        self.context = context
        self.resolver = SelectorResolver(manager.page)
        self._screenshots_taken = 0

    @property
    def page(self):
        return self.manager.page

    # -- dispatch ----------------------------------------------------------

    def execute(self, step: TestStep) -> ActionOutcome:
        """Run one step. Unknown actions are refused, never improvised."""
        handler = self._handlers().get(step.action)
        if handler is None:
            return ActionOutcome(
                action=step.action.value,
                ok=False,
                error=f"action '{step.action.value}' has no implementation",
            )

        started = time.monotonic()
        try:
            outcome = handler(step)
        except ActionError as exc:
            outcome = ActionOutcome(action=step.action.value, ok=False, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - a step failure is data, not a crash
            outcome = ActionOutcome(
                action=step.action.value, ok=False, error=_clean_error(exc)
            )
        outcome.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return outcome

    def _handlers(self) -> dict[ActionType, Any]:
        return {
            ActionType.NAVIGATE: self._navigate,
            ActionType.CLICK: self._click,
            ActionType.FILL: self._fill,
            ActionType.SELECT: self._select,
            ActionType.CHECK: lambda step: self._toggle(step, checked=True),
            ActionType.UNCHECK: lambda step: self._toggle(step, checked=False),
            ActionType.UPLOAD: self._upload,
            ActionType.PRESS: self._press,
            ActionType.HOVER: self._hover,
            ActionType.SCROLL: self._scroll,
            ActionType.WAIT: self._wait,
            ActionType.SCREENSHOT: self._screenshot,
            ActionType.INSPECT_DOM: self._inspect_dom,
            ActionType.INSPECT_NETWORK: self._inspect_network,
            ActionType.INSPECT_CONSOLE: self._inspect_console,
            ActionType.GET_CURRENT_URL: self._get_current_url,
            ActionType.LOGIN_AS: self._login_as,
            ActionType.CLEAR_SESSION: self._clear_session,
            ActionType.SET_NETWORK: self._set_network,
            ActionType.EXPLORE: self._explore,
        }

    # -- navigation --------------------------------------------------------

    def _navigate(self, step: TestStep) -> ActionOutcome:
        target = self._value(step.target) or "/"
        if self.context.hash_routing and target.startswith("/") and "#" not in target:
            target = f"/#{target}"
        url = target if target.startswith(("http://", "https://")) else urljoin(
            self.context.base_url.rstrip("/") + "/", target.lstrip("/")
        )
        response = self.page.goto(url, wait_until="domcontentloaded")
        if "#" in url:
            # Changing only the part after # does not load the page again.
            response = self.page.reload(wait_until="domcontentloaded") or response
        status = response.status if response is not None else None
        # A single-page app renders after load, so give it a moment to settle.
        self._settle()
        return ActionOutcome(
            action="navigate",
            ok=True,
            detail=f"opened {target}" + (f" (HTTP {status})" if status else ""),
        )

    def settle(self, timeout_ms: int = 3_000, commit_ms: int = COMMIT_MS) -> None:
        """Let the page finish reacting to the last action.

        Network quiet alone is not enough for a single-page app: a fetch can
        resolve, then React updates state and changes the route on a later
        tick. The short fixed pause afterwards covers that commit.

        The budget is deliberately bounded. Waiting for a slow request to
        finish would mask exactly the stuck-loading-state defects WebQA exists
        to catch.
        """
        try:
            self.page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except Exception:  # noqa: BLE001 - polling apps never reach idle
            log.debug("page did not reach network idle within %dms", timeout_ms)
        try:
            self.page.wait_for_timeout(commit_ms)
        except Exception:  # noqa: BLE001
            pass

    #: Backwards-compatible alias used inside this module.
    _settle = settle

    # -- element actions ---------------------------------------------------

    def _locate(self, step: TestStep, prefer_role: str | None = None):
        target = self._value(step.target)
        resolved, attempts = self.resolver.resolve(
            target, step.selector, prefer_role=prefer_role
        )
        if resolved is None:
            tried = ", ".join(f"{a.strategy}={a.detail}" for a in attempts) or "no strategies"
            self.context.failed_selectors.append(
                {"target": target, "action": step.action.value, "tried": tried}
            )
            raise ActionError(f"could not find {target!r} (tried: {tried})")
        return resolved

    def _click(self, step: TestStep) -> ActionOutcome:
        resolved = self._locate(step, prefer_role="button")
        deadline = time.monotonic() + ENABLE_SECONDS
        while not resolved.locator.is_enabled():
            if time.monotonic() > deadline:
                return ActionOutcome(
                    action="click", ok=False, error=DISABLED,
                    selector_strategy=resolved.describe(),
                )
            self.page.wait_for_timeout(200)
        resolved.locator.click(timeout=self.manager.config.testing.timeout)
        self._settle(timeout_ms=2_000)
        return ActionOutcome(
            action="click",
            ok=True,
            detail=f"clicked {self._value(step.target)!r}",
            selector_strategy=resolved.describe(),
        )

    def _fill(self, step: TestStep) -> ActionOutcome:
        resolved = self._locate(step, prefer_role="textbox")
        value = self._value(step.value) or ""
        resolved.locator.fill(value)
        # The value is never echoed: it may be a resolved credential.
        return ActionOutcome(
            action="fill",
            ok=True,
            detail=f"filled {self._value(step.target)!r} ({len(value)} chars)",
            selector_strategy=resolved.describe(),
        )

    def _select(self, step: TestStep) -> ActionOutcome:
        resolved = self._locate(step, prefer_role="combobox")
        value = self._value(step.value) or ""
        try:
            resolved.locator.select_option(label=value)
        except Exception:  # noqa: BLE001 - fall back to matching by value
            resolved.locator.select_option(value=value)
        return ActionOutcome(
            action="select",
            ok=True,
            detail=f"selected {value!r}",
            selector_strategy=resolved.describe(),
        )

    def _toggle(self, step: TestStep, checked: bool) -> ActionOutcome:
        resolved = self._locate(step, prefer_role="checkbox")
        if checked:
            resolved.locator.check()
        else:
            resolved.locator.uncheck()
        return ActionOutcome(
            action="check" if checked else "uncheck",
            ok=True,
            detail=f"{'checked' if checked else 'unchecked'} {self._value(step.target)!r}",
            selector_strategy=resolved.describe(),
        )

    def _upload(self, step: TestStep) -> ActionOutcome:
        resolved = self._locate(step)
        raw = self._value(step.value) or ""
        path = Path(raw)
        if not path.is_absolute() and self.context.upload_root:
            path = self.context.upload_root / raw
        if not path.is_file():
            raise ActionError(f"upload file does not exist: {path}")
        resolved.locator.set_input_files(str(path))
        return ActionOutcome(
            action="upload",
            ok=True,
            detail=f"uploaded {path.name}",
            selector_strategy=resolved.describe(),
        )

    def _press(self, step: TestStep) -> ActionOutcome:
        key = self._value(step.value) or "Enter"
        if step.target:
            resolved = self._locate(step)
            resolved.locator.press(key)
            strategy = resolved.describe()
        else:
            self.page.keyboard.press(key)
            strategy = None
        self._settle(timeout_ms=2_000)
        return ActionOutcome(
            action="press", ok=True, detail=f"pressed {key}", selector_strategy=strategy
        )

    def _hover(self, step: TestStep) -> ActionOutcome:
        resolved = self._locate(step)
        resolved.locator.hover()
        return ActionOutcome(
            action="hover",
            ok=True,
            detail=f"hovered {self._value(step.target)!r}",
            selector_strategy=resolved.describe(),
        )

    def _scroll(self, step: TestStep) -> ActionOutcome:
        direction = (self._value(step.value) or "down").lower()
        delta = SCROLL_PIXELS if direction != "up" else -SCROLL_PIXELS
        self.page.mouse.wheel(0, delta)
        return ActionOutcome(action="scroll", ok=True, detail=f"scrolled {direction}")

    # -- waiting and observation ------------------------------------------

    def _wait(self, step: TestStep) -> ActionOutcome:
        timeout = step.timeout_ms or 1_000
        self.page.wait_for_timeout(timeout)
        return ActionOutcome(action="wait", ok=True, detail=f"waited {timeout}ms")

    def _screenshot(self, step: TestStep) -> ActionOutcome:
        """Capture the page now, because the plan asked for it.

        A requested screenshot is always kept -- `retain-on-failure` governs
        the automatic end-of-test capture, not one a test explicitly wanted.
        """
        if not enabled(self.context.screenshot_policy):
            return ActionOutcome(
                action="screenshot",
                ok=True,
                detail="not captured (browser.screenshot is off)",
            )
        if self.context.screenshot_dir is None:
            return ActionOutcome(
                action="screenshot",
                ok=False,
                error="no screenshot directory is configured for this run",
            )

        self._screenshots_taken += 1
        label = safe_slug(self._value(step.target) or step.description or "step", 40)
        path = self.context.screenshot_dir / f"{self._screenshots_taken:02d}-{label}.png"
        shot: Screenshot | None = capture(
            self.page,
            path,
            full_page=self.manager.config.browser.full_page_screenshots,
            timeout_ms=self.manager.config.testing.timeout,
        )
        if shot is None:
            return ActionOutcome(
                action="screenshot",
                ok=False,
                error="the browser did not produce a screenshot",
            )
        return ActionOutcome(
            action="screenshot",
            ok=True,
            detail=f"captured {shot.name} ({shot.size_bytes // 1024} KB)",
            data=shot,
        )

    def _inspect_dom(self, step: TestStep) -> ActionOutcome:
        page_snapshot: PageSnapshot = snapshot(self.page)
        return ActionOutcome(
            action="inspect_dom",
            ok=True,
            detail=f"{len(page_snapshot.elements)} interactive element(s)",
            data=page_snapshot,
        )

    def _inspect_network(self, step: TestStep) -> ActionOutcome:
        records = self.manager.network.records
        return ActionOutcome(
            action="inspect_network",
            ok=True,
            detail=f"{len(records)} request(s) recorded",
            data=[r.describe() for r in records[-15:]],
        )

    def _inspect_console(self, step: TestStep) -> ActionOutcome:
        entries = self.manager.console.entries
        errors = [e for e in entries if e.is_error]
        return ActionOutcome(
            action="inspect_console",
            ok=True,
            detail=f"{len(entries)} message(s), {len(errors)} error(s)",
            data=[e.describe() for e in entries[-15:]],
        )

    def _get_current_url(self, step: TestStep) -> ActionOutcome:
        url = self.page.url
        return ActionOutcome(action="get_current_url", ok=True, detail=url, data=url)

    # -- session and network state ----------------------------------------

    def _login_as(self, step: TestStep) -> ActionOutcome:
        account = self._value(step.target) or "test_user"
        if self.context.login is None:
            raise ActionError("no login procedure is available for this run")
        detail = self.context.login(account)
        return ActionOutcome(action="login_as", ok=True, detail=detail)

    def _clear_session(self, step: TestStep) -> ActionOutcome:
        self.manager.reset_state()
        return ActionOutcome(action="clear_session", ok=True, detail="cookies and storage cleared")

    def _set_network(self, step: TestStep) -> ActionOutcome:
        state = (self._value(step.value) or "online").lower()
        self.manager.set_offline(state == "offline")
        return ActionOutcome(action="set_network", ok=True, detail=f"network {state}")

    def _explore(self, step: TestStep) -> ActionOutcome:
        if self.context.explore is None:
            raise ActionError("pages cannot be explored in this run")
        detail = self.context.explore(self._value(step.target) or "/")
        return ActionOutcome(action="explore", ok=True, detail=detail)

    # -- helpers -----------------------------------------------------------

    def _value(self, raw: str | None) -> str | None:
        if raw is None:
            return None
        if self.context.resolve_value is None:
            return raw
        return self.context.resolve_value(raw)


def _clean_error(exc: Exception) -> str:
    """Playwright errors carry long call logs; keep the useful first lines."""
    text = str(exc).strip()
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return exc.__class__.__name__
    head = lines[0]
    for line in lines[1:4]:
        if "waiting for" in line.lower() or "timeout" in line.lower():
            head = f"{head} — {line.strip()}"
            break
    return head[:300]
