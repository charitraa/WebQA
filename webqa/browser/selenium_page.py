"""A Selenium-driven page with the interface the rest of WebQA uses.

Actions, selector resolution, snapshots and screenshots were written against a
small part of Playwright's page API. This implements that part on a Selenium
WebDriver, so both engines share one planner, one action vocabulary and one
set of verdicts.

Clicks and keystrokes are always native WebDriver input. There is no fallback
to clicking from JavaScript: a button a user could not press must not pass.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from webqa.browser.bidi import BiDiObserver

#: Helpers shared by the scripts below. Open shadow roots are searched too.
_JS_LIB = r"""
const all = (selector, root = document) => {
    const out = [];
    const walk = (node) => {
        for (const el of node.querySelectorAll('*')) {
            if (el.matches(selector)) out.push(el);
            if (el.shadowRoot) walk(el.shadowRoot);
        }
    };
    walk(root);
    return out;
};
const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const visible = (el) => {
    const box = el.getBoundingClientRect();
    if (!box.width || !box.height) return false;
    return getComputedStyle(el).visibility === 'visible';
};
"""

_BY_ROLE = _JS_LIB + r"""
const [selector, role] = arguments;
return all(selector).filter((el) => {
    const explicit = el.getAttribute('role');
    if (explicit && explicit.trim().split(/\s+/)[0] !== role) return false;
    return visible(el) && !el.closest('[aria-hidden="true"]');
});
"""

_BY_LABEL = _JS_LIB + r"""
const wanted = norm(arguments[0]);
return all('*').filter((el) => {
    const by = el.getAttribute('aria-labelledby');
    const names = by
        ? [by.split(/\s+/)
            .map((id) => el.getRootNode().getElementById(id)?.textContent || '').join(' ')]
        : [...(el.labels || [])].map((label) => label.textContent);
    if (el.hasAttribute('aria-label')) names.push(el.getAttribute('aria-label'));
    return names.some((name) => norm(name).includes(wanted));
});
"""

_BY_PLACEHOLDER = _JS_LIB + r"""
const wanted = norm(arguments[0]);
return all('[placeholder]').filter((el) => norm(el.getAttribute('placeholder')).includes(wanted));
"""

#: The innermost elements containing the text, not every ancestor of them.
_BY_TEXT = _JS_LIB + r"""
const wanted = norm(arguments[0]);
const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'HEAD', 'TITLE', 'META', 'LINK']);
const text = (el) => {
    if (skip.has(el.tagName)) return '';
    if (el.tagName === 'INPUT' && ['submit', 'button'].includes(el.type)) return norm(el.value);
    return norm(el.textContent);
};
return all('*').filter((el) =>
    !el.closest('head') && text(el).includes(wanted)
    && ![...el.children].some((child) => text(child).includes(wanted)));
"""

_BY_CSS = _JS_LIB + "return all(arguments[0]);"

_IS_VISIBLE = _JS_LIB + "return arguments[0].isConnected && visible(arguments[0]);"

#: Used where typing is not how a value is entered, such as a date picker.
#: The prototype's setter is called so React notices the change.
_SET_VALUE = r"""
const [el, value] = arguments;
const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement : HTMLInputElement;
Object.getOwnPropertyDescriptor(proto.prototype, 'value').set.call(el, value);
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
"""

#: Input types whose role is something other than `textbox`.
_NOT_TEXTBOX = (
    "hidden", "submit", "button", "reset", "image", "file", "checkbox", "radio",
    "range", "number", "search", "color",
)

ROLE_SELECTORS = {
    "textbox": "input"
    + "".join(f":not([type={kind}])" for kind in _NOT_TEXTBOX)
    + ":not([list]), textarea, [role~=textbox], [contenteditable=true]",
    "searchbox": "input[type=search], [role~=searchbox]",
    "spinbutton": "input[type=number], [role~=spinbutton]",
    "slider": "input[type=range], [role~=slider]",
    "combobox": "select:not([multiple]), input[list], [role~=combobox]",
    "listbox": "select[multiple], [role~=listbox]",
    "checkbox": "input[type=checkbox], [role~=checkbox]",
    "radio": "input[type=radio], [role~=radio]",
    "button": "button, summary, input[type=button], input[type=submit], "
    "input[type=reset], input[type=image], input[type=file], [role~=button]",
    "link": "a[href], area[href], [role~=link]",
    "heading": "h1, h2, h3, h4, h5, h6, [role~=heading]",
    "img": "img, [role~=img]",
    "dialog": "dialog, [role~=dialog]",
}

#: Types with a picker, or whose typed format depends on the OS locale.
SET_DIRECTLY = frozenset(
    {"date", "time", "datetime-local", "month", "week", "color", "range"}
)

RETRY_SECONDS = 0.1


class SeleniumActionError(RuntimeError):
    """An element never became ready for the action within the timeout."""


class SeleniumPage:
    """One browser tab."""

    def __init__(
        self, driver, observer: BiDiObserver, context: str, timeout_ms: int, slow_mo: int = 0
    ) -> None:
        self.driver = driver
        self.observer = observer
        self.context = context
        self.timeout_ms = timeout_ms
        self.slow_mo = slow_mo
        self.keyboard = SimpleNamespace(press=self._press_key)
        self.mouse = SimpleNamespace(wheel=self._wheel)

    # -- state -------------------------------------------------------------

    @property
    def url(self) -> str:
        return self.driver.current_url

    def title(self) -> str:
        return self.driver.title

    def content(self) -> str:
        return self.driver.page_source

    def evaluate(self, function: str, argument: Any = None) -> Any:
        return self.driver.execute_script(f"return ({function})(arguments[0])", argument)

    # -- navigation and waiting --------------------------------------------

    def goto(self, url: str, wait_until: str | None = None) -> SimpleNamespace | None:
        """Open *url*. The driver's "eager" strategy returns at DOMContentLoaded."""
        self.pause()
        self.observer.begin_navigation()
        self.driver.get(url)
        status = self.observer.document_status()
        return None if status is None else SimpleNamespace(status=status)

    def wait_for_load_state(self, state: str, timeout: float) -> None:
        if not self.observer.wait_until_quiet(timeout / 1000):
            raise TimeoutError(f"the page was still busy after {timeout:.0f}ms")

    def wait_for_timeout(self, timeout: float) -> None:
        time.sleep(timeout / 1000)

    def pause(self) -> None:
        """Honour ``browser.slow_mo``, so a person can follow along."""
        if self.slow_mo:
            time.sleep(self.slow_mo / 1000)

    # -- finding elements --------------------------------------------------

    def _script_locator(self, script: str, *args: Any) -> SeleniumLocator:
        return SeleniumLocator(self, lambda: self.driver.execute_script(script, *args) or [])

    def get_by_role(
        self, role: str, name: str | None = None, exact: bool = False
    ) -> SeleniumLocator:
        selector = ROLE_SELECTORS.get(role, f'[role~="{role}"]')

        def find() -> list:
            found = self.driver.execute_script(_BY_ROLE, selector, role) or []
            if name is None:
                return found
            # The browser computes the accessible name; WebQA does not guess it.
            return [el for el in found if _name_matches(el.accessible_name, name, exact)]

        return SeleniumLocator(self, find)

    def get_by_label(self, text: str, exact: bool = False) -> SeleniumLocator:
        return self._script_locator(_BY_LABEL, text)

    def get_by_placeholder(self, text: str, exact: bool = False) -> SeleniumLocator:
        return self._script_locator(_BY_PLACEHOLDER, text)

    def get_by_text(self, text: str, exact: bool = False) -> SeleniumLocator:
        return self._script_locator(_BY_TEXT, text)

    def locator(self, selector: str) -> SeleniumLocator:
        if selector.startswith("xpath="):
            xpath = selector.removeprefix("xpath=")
            return SeleniumLocator(self, lambda: self.driver.find_elements("xpath", xpath))
        return self._script_locator(_BY_CSS, selector)

    # -- page-level input --------------------------------------------------

    def _press_key(self, key: str) -> None:
        from selenium.webdriver import ActionChains

        self.pause()
        *modifiers, last = key_sequence(key)
        chain = ActionChains(self.driver)
        for modifier in modifiers:
            chain.key_down(modifier)
        chain.send_keys(last)
        for modifier in reversed(modifiers):
            chain.key_up(modifier)
        chain.perform()

    def _wheel(self, delta_x: int, delta_y: int) -> None:
        from selenium.webdriver import ActionChains

        self.pause()
        ActionChains(self.driver).scroll_by_amount(delta_x, delta_y).perform()

    # -- screenshots -------------------------------------------------------

    def screenshot(self, path: str, full_page: bool = True, timeout: float = 10_000) -> None:
        connection = self.observer.connection
        if connection is None:
            raise RuntimeError("the browser is not connected")
        result = connection.call(
            "browsingContext.captureScreenshot",
            {"context": self.context, "origin": "document" if full_page else "viewport"},
            timeout=timeout / 1000,
        )
        with open(path, "wb") as handle:
            handle.write(base64.b64decode(result["data"]))


class SeleniumLocator:
    """Elements matching a query, looked up again whenever they are needed.

    A framework can replace a node between finding it and using it, so an
    action re-runs the query on each attempt instead of holding a stale handle.
    """

    def __init__(self, page: SeleniumPage, find: Callable[[], list], index: int = 0) -> None:
        self.page = page
        self._find = find
        self._index = index
        self._known: Any = None

    def count(self) -> int:
        return len(self._find())

    def nth(self, index: int) -> SeleniumLocator:
        return SeleniumLocator(self.page, self._find, index)

    # -- reading -----------------------------------------------------------

    def _element(self, fresh: bool = False):
        if self._known is None or fresh:
            found = self._find()
            if self._index >= len(found):
                raise SeleniumActionError("the element is no longer on the page")
            self._known = found[self._index]
        return self._known

    def is_visible(self) -> bool:
        return bool(self.page.driver.execute_script(_IS_VISIBLE, self._element()))

    def is_enabled(self) -> bool:
        return self._element().is_enabled()

    def get_attribute(self, name: str) -> str | None:
        return self._element().get_dom_attribute(name)

    def inner_text(self, timeout: float | None = None) -> str:
        return self.page.driver.execute_script(
            "return arguments[0].innerText", self._element()
        ) or ""

    # -- acting ------------------------------------------------------------

    def click(self, timeout: float | None = None) -> None:
        self._act(lambda element: element.click(), timeout)

    def fill(self, value: str) -> None:
        self._act(lambda element: self._type(element, value), editable=True)

    def press(self, key: str) -> None:
        self._act(lambda element: element.send_keys("".join(key_sequence(key))))

    def check(self) -> None:
        self._act(lambda element: self._set_checked(element, True))

    def uncheck(self) -> None:
        self._act(lambda element: self._set_checked(element, False))

    def hover(self) -> None:
        from selenium.webdriver import ActionChains

        def move(element) -> None:
            _centre(self.page.driver, element)
            ActionChains(self.page.driver).move_to_element(element).perform()

        self._act(move)

    def select_option(self, label: str | None = None, value: str | None = None) -> None:
        from selenium.webdriver.support.ui import Select

        def choose(element) -> None:
            if label is not None:
                Select(element).select_by_visible_text(label)
            else:
                Select(element).select_by_value(value or "")

        self._act(choose)

    def set_input_files(self, path: str) -> None:
        self.page.pause()
        self._element(fresh=True).send_keys(path)

    def _act(
        self,
        action: Callable[[Any], None],
        timeout: float | None = None,
        editable: bool = False,
    ) -> None:
        """Run *action* once the element is ready, retrying until the timeout.

        Only "not ready yet" is retried. A covered element stays an error if it
        is still covered at the deadline, because a user could not reach it.
        """
        from selenium.common.exceptions import (
            ElementClickInterceptedException,
            ElementNotInteractableException,
            StaleElementReferenceException,
        )

        self.page.pause()
        deadline = time.monotonic() + (timeout or self.page.timeout_ms) / 1000
        while True:
            try:
                element = self._element(fresh=True)
                if not self.is_visible():
                    raise SeleniumActionError("the element is not visible")
                if not element.is_enabled():
                    raise SeleniumActionError("the element is disabled")
                if editable and element.get_dom_attribute("readonly") is not None:
                    raise SeleniumActionError("the field is read-only")
                action(element)
                return
            except (
                SeleniumActionError,
                ElementNotInteractableException,
                StaleElementReferenceException,
            ) as exc:
                problem: Exception = exc
            except ElementClickInterceptedException as exc:
                problem = exc
                _centre(self.page.driver, element)
            if time.monotonic() >= deadline:
                message = getattr(problem, "msg", None) or str(problem)
                raise SeleniumActionError(message.splitlines()[0]) from problem
            time.sleep(RETRY_SECONDS)

    def _type(self, element, value: str) -> None:
        from selenium.webdriver.common.keys import Keys

        kind = (element.get_dom_attribute("type") or "").lower()
        driver = self.page.driver
        # ChromeDriver cannot type characters outside the basic plane (emoji).
        if kind in SET_DIRECTLY or any(ord(char) > 0xFFFF for char in value):
            driver.execute_script(_SET_VALUE, element, value)
            return
        if element.get_property("value") or element.text:
            # `clear()` bypasses the keyboard, and React can miss it.
            is_mac = "mac" in str(driver.capabilities.get("platformName", "")).lower()
            element.send_keys((Keys.COMMAND if is_mac else Keys.CONTROL) + "a")
            element.send_keys(Keys.BACKSPACE)
        if value:
            element.send_keys(value)

    def _set_checked(self, element, wanted: bool) -> None:
        if element.is_selected() == wanted:
            return
        element.click()
        if element.is_selected() != wanted:
            raise SeleniumActionError("clicking did not change the checkbox")


# -- helpers --------------------------------------------------------------


def _centre(driver, element) -> None:
    driver.execute_script(
        "arguments[0].scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'})",
        element,
    )


def _name_matches(actual: str | None, wanted: str, exact: bool) -> bool:
    actual = re.sub(r"\s+", " ", actual or "").strip()
    wanted = re.sub(r"\s+", " ", wanted).strip()
    return actual == wanted if exact else wanted.lower() in actual.lower()


def key_sequence(key: str) -> list[str]:
    """``Control+A`` -> the key codes WebDriver expects, modifiers first."""
    from selenium.webdriver.common.keys import Keys

    names = {
        "enter": Keys.ENTER,
        "escape": Keys.ESCAPE,
        "esc": Keys.ESCAPE,
        "tab": Keys.TAB,
        "space": Keys.SPACE,
        "backspace": Keys.BACKSPACE,
        "delete": Keys.DELETE,
        "insert": Keys.INSERT,
        "home": Keys.HOME,
        "end": Keys.END,
        "pageup": Keys.PAGE_UP,
        "pagedown": Keys.PAGE_DOWN,
        "arrowup": Keys.ARROW_UP,
        "arrowdown": Keys.ARROW_DOWN,
        "arrowleft": Keys.ARROW_LEFT,
        "arrowright": Keys.ARROW_RIGHT,
        "control": Keys.CONTROL,
        "shift": Keys.SHIFT,
        "alt": Keys.ALT,
        "meta": Keys.META,
        **{f"f{n}": getattr(Keys, f"F{n}") for n in range(1, 13)},
    }
    parts = [key] if len(key) == 1 else key.split("+")
    codes = []
    for part in parts:
        code = names.get(part.lower(), part)
        if len(code) != 1:
            raise ValueError(f"unknown key {part!r}")
        codes.append(code)
    if len(codes) > 1 and codes[-1].isalpha() and Keys.SHIFT not in codes:
        codes[-1] = codes[-1].lower()
    return codes
