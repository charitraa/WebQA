"""Using every control on a page, the way a thorough tester would.

Source analysis plans tests for the flows it can trace. This covers the rest:
it opens a page, presses each button, opens each dialog and menu, fills in and
submits each form, tries each filter, and judges every one of them by what the
browser observed.

Pressing everything is only acceptable if it cannot do harm, so a guard sits
in the browser's network layer:

* By default no request that could change data leaves the browser. Pressing
  "Delete" then shows that the button sends ``DELETE /staff/7/`` without
  deleting anyone.
* When changes are allowed, WebQA creates records carrying its own marker and
  edits or deletes only those. Requests that send messages or act on many
  records at once are always held back.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from webqa.browser import controls as page_controls
from webqa.browser.console import ConsoleEntry
from webqa.browser.controls import Control, Screen
from webqa.browser.network import NetworkRecord
from webqa.browser.screenshots import capture
from webqa.tests.data import TestDataProvider, value_for_field
from webqa.tests.discovery import address_of, route_of
from webqa.tests.results import Interaction, Verdict
from webqa.util.logging import get_logger
from webqa.util.paths import safe_slug

log = get_logger("explorer")

CLICK_TIMEOUT_MS = 4_000

#: How long to wait for a control to come back after a reload.
APPEAR_SECONDS = 3.0

#: Different labels tried among controls that are otherwise alike. Twelve
#: covers any real menu or tab bar; a list of hundreds is one feature repeated.
MAX_ALIKE = 12

#: Options tried in each dropdown on a page.
MAX_OPTIONS = 4

_SUBMIT = re.compile(
    r"^(save|create|add|submit|send|update|upload|publish|post|reply|apply|confirm|continue|"
    r"next|register|sign ?up|import|change|schedule|assign|done|ok)\b",
    re.IGNORECASE,
)
_CREATE = re.compile(r"\b(add|create|new|upload|compose|register)\b|^\+|plus icon", re.IGNORECASE)
_CLOSE = re.compile(r"^(close|cancel|back|dismiss|no|x|×|x icon|discard)\b|^×$", re.IGNORECASE)
_LOGOUT = re.compile(r"log[\s_-]?out|sign[\s_-]?out", re.IGNORECASE)
_DESTROY = re.compile(
    r"delete|remove|trash|destroy|archive|deactivate|revoke|cancel|reject|unpublish", re.IGNORECASE
)
#: Reaches a person or a bank account, which a test record does not undo.
_OUTWARD = re.compile(
    r"\b(send|reply|e-?mail|mail|invite|notify|sms|broadcast|pay|payment|checkout|purchase|"
    r"refund|transfer)\b",
    re.IGNORECASE,
)
#: Acts on many records at once, whoever owns them.
_BULK = re.compile(r"\b(all|bulk|clear|reset|purge|flush|initialize|old|import|restore)\b", re.I)
_RENEWS_SESSION = re.compile(r"/(refresh|token)(/|$)|refresh[-_]?token", re.IGNORECASE)
_ID_SEGMENT = re.compile(r"/(\d+|[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24})(/|$)", re.IGNORECASE)
#: Thrown when WebQA leaves a page that is still loading. A file that is really
#: missing shows up as a failed request instead.
_INTERRUPTED = re.compile(r"dynamically imported module|AbortError|operation was aborted", re.I)
_CANCELLED = re.compile(r"aborted|cancell?ed", re.IGNORECASE)


class NothingToChoose(RuntimeError):
    """A dropdown with no options, usually because no records exist yet."""


@dataclass(frozen=True)
class Target:
    """How to recognise a control again after the page was reloaded."""

    signature: tuple[str, str, str, str]
    owned: bool


@dataclass
class Node:
    """A control waiting to be used, and the clicks that make it appear."""

    control: Control
    target: Target
    path: tuple[Target, ...]
    order: int
    retried: bool = False
    #: It did nothing once, and is being given a second chance.
    idle: bool = False


@dataclass
class Finding:
    """A broken interaction with the evidence needed to explain it."""

    interaction: Interaction
    network: list[NetworkRecord]
    console: list[ConsoleEntry]


@dataclass
class ExplorerSettings:
    base_url: str
    path: str
    #: Unique to this run; anything containing it was made by WebQA.
    marker: str
    allow_changes: bool = False
    #: Hosts whose data may be changed at all.
    local_hosts: frozenset[str] = frozenset()
    #: Hosts the app cannot work without. Others are trackers, fonts and the like.
    own_hosts: frozenset[str] = frozenset()
    login_path: str | None = None
    budget_seconds: float = 240.0
    screenshot_dir: Path | None = None
    #: Leave a page this one redirects to for a test of its own.
    stop_at_redirect: bool = False


@dataclass
class Exploration:
    interactions: list[Interaction] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    #: Kinds of control left out because they repeat ones already tried.
    repeats: int = 0
    notes: list[str] = field(default_factory=list)
    #: Addresses of every page of this app that was seen or linked to.
    links: list[str] = field(default_factory=list)
    #: Addresses already reported as broken, which need no test of their own.
    dead: list[str] = field(default_factory=list)
    #: The same for two pages that show two records of one kind.
    layout: str = ""

    def describe(self) -> str:
        counts = Counter(i.verdict for i in self.interactions)
        parts = [f"{counts[v]} {v.label}" for v in Verdict if counts[v]]
        return f"used {len(self.interactions)} control(s): {', '.join(parts) or 'none found'}"


class PageExplorer:
    """Works through one page until every control has been used."""

    def __init__(
        self,
        manager,
        settings: ExplorerSettings,
        data: TestDataProvider,
        settle: Callable[[], None],
        sign_in: Callable[[], None] | None = None,
        shared_seen: set | None = None,
        on_interaction: Callable[[Interaction], None] = lambda _i: None,
    ) -> None:
        self.manager = manager
        self.page = manager.page
        self.settings = settings
        self.data = data
        self.settle = settle
        self.sign_in = sign_in
        #: Navigation and header controls used on an earlier page.
        self.shared_seen = shared_seen if shared_seen is not None else set()
        self.on_interaction = on_interaction

        self.result = Exploration()
        self._pending: list[Node] = []
        self._known: set[Target] = set()
        self._alike: Counter = Counter()
        self._reported: set[tuple] = set()
        self._current: Node | None = None
        self._opening = False
        self._path = settings.path
        self._dirty = True
        self._created = 0
        #: A form was saved, so a record with our marker should now exist.
        self._saved = False
        self._ids: set[str] = set()
        self._ids_read = 0
        self._throttle_waits = 0
        self._shots = 0
        #: The page shows one record, and WebQA created it.
        self._page_ours = False

    # -- the loop ----------------------------------------------------------

    def run(self) -> Exploration:
        deadline = time.monotonic() + self.settings.budget_seconds
        self.manager.set_write_guard(self._may_send)
        self.manager.set_action_timeout(CLICK_TIMEOUT_MS)
        try:
            screen = self._open(judge=True)
            if screen is None:
                return self.result
            self._discover(screen, parent=None)
            while self._pending:
                if time.monotonic() > deadline:
                    self._give_up_on_the_rest()
                    break
                node = self._next()
                self._pending.remove(node)
                self._use(node)
            self._check_leftovers()
        finally:
            self._current = None
            self.manager.set_write_guard(None)
            self.manager.set_action_timeout()
        return self.result

    def _next(self) -> Node:
        """The cheapest useful control: one on screen, before one to get back to."""
        on_screen = set() if self._dirty else {
            self._target(c, None) for c in page_controls.scan(self.page).controls
        }
        # A dialog's controls inherit ownership, which a fresh look cannot see.
        signatures = {t.signature for t in on_screen}

        def key(node: Node) -> tuple:
            return (
                self._rank(node) >= 20,
                node.target.signature not in signatures,
                self._rank(node),
                node.order,
            )

        return min(self._pending, key=key)

    def _rank(self, node: Node) -> int:
        """Order matters: create before edit, edit before delete, leave last."""
        control = node.control
        if _LOGOUT.search(control.label):
            return 30
        if self.settings.allow_changes and not control.layer and _DESTROY.search(control.label):
            return 20
        if control.layer and _CLOSE.search(control.label):
            return 12
        if control.is_field and (control.layer or control.in_form):
            return 11  # filled in by the submit button that comes first
        if self._submits(control):
            return 10
        if control.tag == "a" and control.href:
            return 9
        if not control.layer and _CREATE.search(control.label):
            return 1
        return 5

    def _give_up_on_the_rest(self) -> None:
        for node in self._pending:
            self._record(node.control, Verdict.NOT_TESTED, "ran out of time on this page")
        self._pending.clear()

    # -- getting to a control ----------------------------------------------

    def _open(self, judge: bool = False) -> Screen | None:
        """Load the page afresh, signing in again if the session has ended."""
        url = self.settings.base_url.rstrip("/") + self.settings.path
        for attempt in range(2):
            mark, console_mark = self.manager.network.mark(), self.manager.console.mark()
            # What a page sends by itself on loading, any visitor sends.
            self._opening = True
            self.manager.set_action_timeout()  # a page may take longer than a click
            try:
                self.page.goto(url, wait_until="domcontentloaded")
                if "#" in url:
                    # Changing only the part after # does not load the page again.
                    self.page.reload(wait_until="domcontentloaded")
                self.settle()
            finally:
                self._opening = False
                self.manager.set_action_timeout(CLICK_TIMEOUT_MS)
            page_controls.install(self.page)
            if not self._signed_out() or self.sign_in is None or attempt:
                break
            # Signing in has to reach the server, whatever else is held back.
            self._opening = True
            try:
                self.sign_in()
            finally:
                self._opening = False

        self._dirty = False
        screen = page_controls.scan(self.page)
        self._path = screen.path
        self._collect_links(screen)
        if judge:
            self._page_ours = self.settings.marker.lower() in screen.subject.lower()
        records = self.manager.network.since(mark)
        console = self.manager.console.since(console_mark)
        if judge:
            page = Control(id=0, label=self.settings.path, tag="page")
            wanted = route_of(self.settings.path)
            moved = self.settings.stop_at_redirect and screen.path != wanted
            verdict, detail, bad = self._judge(page, records, console, [], True, screen, screen)
            if verdict is Verdict.WORKS:
                if screen.missing and wanted != "/":
                    verdict, detail = Verdict.BROKEN, "a link leads here, but it does not exist"
                elif moved:
                    detail = f"redirects to {screen.path}"
            self._record(page, verdict, detail, records, console, bad, action="opened")
            if moved or screen.missing:
                return None
            self.result.layout = self._layout(screen)
        return None if screen.crashed else screen

    def _signed_out(self) -> bool:
        login = self.settings.login_path
        return (
            bool(login)
            and route_of(login) != route_of(self.settings.path)
            and route_of(self.page.url) == route_of(login)
        )

    def _layout(self, screen: Screen) -> str:
        """The page's own controls, without the words that are data."""
        data = set(re.findall(r"\w{3,}", route_of(self.page.url).lower()))
        parts = set()
        for c in screen.controls:
            if not c.shared:
                # A link's text is usually a record; a button's says what it does.
                words = "" if c.tag == "a" else " ".join(
                    w for w in re.findall(r"[a-z]+", c.label.lower()) if w not in data
                )
                parts.add(f"{c.tag}.{c.type}.{words}")
        return "|".join(sorted(parts))

    def _collect_links(self, screen: Screen) -> None:
        """Remember the app's other pages, for tests of their own."""
        seen = [self.page.url, *(c.href for c in screen.controls if c.href and not c.external)]
        for url in seen:
            if url.startswith("http"):
                address = address_of(url)
                if address not in self.result.links:
                    self.result.links.append(address)

    def _reach(self, node: Node) -> Control | None:
        """Bring *node*'s control on screen, replaying clicks if necessary."""
        if not self._dirty:
            found = self._find(page_controls.scan(self.page), node.target, bool(node.path))
            if found is not None:
                return found
        if self._open() is None:
            return None
        for step in node.path:
            control = self._await(step, True)
            if control is None:
                return None
            self._current = None
            try:
                self._press(control)
            except Exception as exc:  # noqa: BLE001 - reported as unreachable
                log.debug("could not replay %s: %s", control.describe(), exc)
                return None
            self.settle()
        return self._await(node.target, bool(node.path))

    def _await(self, target: Target, in_path: bool) -> Control | None:
        """Find a control, allowing for a page that is still loading its data."""
        deadline = time.monotonic() + APPEAR_SECONDS
        while True:
            screen = page_controls.scan(self.page)
            found = self._find(screen, target, in_path)
            if found is not None:
                return found
            if time.monotonic() > deadline:
                return self._find_restyled(screen, target)
            self.page.wait_for_timeout(250)

    def _find(self, screen: Screen, target: Target, in_path: bool) -> Control | None:
        for control in screen.controls:
            if self._signature(control) != target.signature:
                continue
            # Inside a dialog, ownership comes from how it was opened.
            if control.layer and in_path:
                return control
            if self._is_ours(control) == target.owned:
                return control
        return None

    def _find_restyled(self, screen: Screen, target: Target) -> Control | None:
        """The same button drawn another way, as on a list that is no longer empty."""
        layer, kind, label, _shape = target.signature
        alike = [
            c for c in screen.controls
            if self._signature(c)[:3] == (layer, kind, label) and self._is_ours(c) == target.owned
        ]
        # With several to choose from, guessing could press the wrong one.
        return alike[0] if label and len(alike) == 1 else None

    # -- finding controls --------------------------------------------------

    def _discover(self, screen: Screen, parent: Node | None) -> int:
        """Queue every control not seen before. Returns how many there were."""
        added = 0
        for control in screen.controls:
            target = self._target(control, parent)
            if target in self._known:
                continue
            if control.shared:
                if target.signature in self.shared_seen:
                    continue
                self.shared_seen.add(target.signature)
            self._known.add(target)
            if self._already_covered(control, target):
                continue
            layer, kind, _label, shape = target.signature
            alike = (layer, kind, shape, target.owned)
            self._alike[alike] += 1
            limit = 3 if control.role == "option" else MAX_ALIKE
            if self._alike[alike] > limit:
                self.result.repeats += 1
                continue
            self._pending.append(
                Node(control, target, self._path_from(parent), order=len(self._known))
            )
            added += 1
        return added

    def _already_covered(self, control: Control, target: Target) -> bool:
        """Skip what was learnt from the same control on another record.

        Opening our own record repeats the whole dialog. Only the parts that
        save or delete are worth repeating, because there they really do it.
        """
        twin = Target(target.signature, not target.owned)
        if twin not in self._known:
            return False
        if not target.owned:
            return True
        return bool(control.layer) and not (
            self._submits(control) or _DESTROY.search(control.label)
        )

    @staticmethod
    def _path_from(parent: Node | None) -> tuple[Target, ...]:
        return () if parent is None else (*parent.path, parent.target)

    def _target(self, control: Control, parent: Node | None) -> Target:
        inherited = bool(parent and control.layer and parent.target.owned)
        return Target(self._signature(control), inherited or self._is_ours(control))

    def _is_ours(self, control: Control) -> bool:
        """Belongs to a record WebQA created in this run."""
        marker = self.settings.marker.lower()
        if marker in control.item.lower() or marker in control.label.lower():
            return True
        return self._page_ours and not control.item and not control.shared

    def _signature(self, control: Control) -> tuple[str, str, str, str]:
        """The same control on a reload, and the same button in every row."""
        label = control.label
        # Buttons and menu entries in a list are different actions, not records.
        action = control.shared or control.tag == "button" or control.role in {"button", "tab"}
        if len(label) > 50 or (
            control.item and not action and len(label) > 0.8 * len(control.item)
        ):
            label = ""  # the row itself is the control; its text is data
        kind = control.role or control.type or control.tag
        return (_plain(control.layer, self.settings.marker), kind,
                _plain(label, self.settings.marker), control.shape)

    # -- using one control -------------------------------------------------

    def _use(self, node: Node) -> None:
        control = self._reach(node)
        if control is None:
            self._dirty = True
            deleted = any(t.owned for t in (*node.path, node.target))
            self._record(
                node.control,
                Verdict.NOT_TESTED,
                "its test record was no longer on the page"
                if deleted
                else "it was gone when WebQA went back to it",
            )
            return
        # A form that loaded the page again also removed what was installed.
        page_controls.install(self.page)
        before = page_controls.scan(self.page)
        # Scanning renumbers the controls, so look this one up again.
        control = self._find(before, node.target, bool(node.path)) or control
        digest = page_controls.digest(self.page)
        page_controls.take_calls(self.page)
        mark, console_mark = self.manager.network.mark(), self.manager.console.mark()
        self._current = node

        action = "clicked"
        try:
            if control.is_field and not control.is_toggle:
                action = self._try_field(control)
            elif self._submits(control):
                action = f"filled in {self._fill_form(before, control)} field(s) and submitted"
                fresh = self._find(
                    page_controls.scan(self.page), node.target, bool(node.path)
                )
                self._press(fresh or control)
            else:
                self._press(control)
        except NothingToChoose as exc:
            self._record(control, Verdict.NOT_TESTED, str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - the page's state is the result
            self._dirty = True
            self._record(control, Verdict.NOT_TESTED, f"could not be used: {_first_line(exc)}")
            return
        self.settle()

        records = self.manager.network.since(mark)
        if self._throttled(records) and not node.retried:
            node.retried = True
            self._pending.append(node)
            self._dirty = True
            return
        console = self.manager.console.since(console_mark)
        left = route_of(self.page.url)
        try:
            calls = page_controls.take_calls(self.page)
            after = page_controls.scan(self.page)
            changed = page_controls.digest(self.page) != digest
        except Exception:  # noqa: BLE001 - a full page load is under way
            self.settle()
            calls, changed = [], True
            page_controls.install(self.page)
            after = page_controls.scan(self.page)

        self._collect_links(after)
        session_ended = self._signed_out() and not _LOGOUT.search(control.label)
        if session_ended and not node.retried:
            node.retried = True
            self._pending.append(node)
            self._dirty = True
            return

        if after.crashed and not any(r.blocked for r in records):
            # Between two screens there is a moment with neither.
            self.page.wait_for_timeout(2_000)
            after = page_controls.scan(self.page)
        verdict, detail, bad = self._judge(
            control, records, console, calls, changed, before, after
        )
        if control.is_field and verdict is Verdict.WORKS and not records:
            detail = action
        if verdict is Verdict.NO_EFFECT and not node.idle and not control.layer:
            # "Grid" does nothing while the grid is showing. Ask again once
            # the other controls have been used and the page looks different.
            node.idle, node.order = True, node.order + 10_000
            self._pending.append(node)
            return
        self._record(control, verdict, detail, records, console, bad, action=action)

        if verdict is Verdict.BROKEN and left != self._path:
            self.result.dead.append(address_of(self.page.url))
        # `?page=about` is another page under the same path.
        followed = control.tag == "a" and any(r.resource_type == "document" for r in records)
        if left != self._path or after.crashed or followed:
            self._dirty = True  # other pages have their own test
            return
        if (
            node.control.layer
            and verdict is Verdict.WORKS
            and any(r.method == "POST" and r.ok for r in records)
        ):
            self._saved = True
        wrote = any(r.method not in {"GET", "HEAD", "OPTIONS"} for r in records)
        # After a save the page is simply the page again, with one more record.
        self._discover(after, parent=node if after.layer or not wrote else None)

    def _press(self, control: Control) -> None:
        locator = self.page.locator(control.selector)
        try:
            locator.click(timeout=CLICK_TIMEOUT_MS)
        except Exception as exc:
            # "Skip to content" links sit off-screen, for the keyboard only.
            if control.tag != "a" or "intercepts pointer" in str(exc):
                raise
            locator.press("Enter")

    def _try_field(self, control: Control) -> str:
        """Use a search box, filter or other field that stands on its own."""
        locator = self.page.locator(control.selector)
        if control.tag == "select":
            if len(control.options) < 2:
                raise NothingToChoose("there is nothing in it to choose yet")
            others = [o for o in control.options if o != control.value][:MAX_OPTIONS]
            # "Please select" is often an option that cannot be chosen again.
            first = [control.value] if control.value in control.options else []
            for option in [*others, *first]:
                # Filtering can redraw the page, this dropdown included.
                here = self._find(page_controls.scan(self.page), self._current.target, True)
                if here is None:
                    raise RuntimeError("the dropdown disappeared after choosing an option")
                self.page.locator(here.selector).select_option(value=option)
                self.settle()
            return f"tried {len(others)} option(s)"
        if control.type == "file":
            locator.set_input_files(self._upload_for(control))
            return "chose a file"
        if control.type == "range":
            locator.press("ArrowRight")
            return "moved"
        if control.readonly:
            locator.click(timeout=CLICK_TIMEOUT_MS)
            return "clicked"
        shown = self.page.evaluate("() => document.body.innerText")
        locator.fill(self._value_for(control))
        self.settle()
        reacted = self.page.evaluate("() => document.body.innerText") != shown
        self._note_progress()
        locator.fill(control.value)
        return "typed; the page reacted" if reacted else "typed; nothing else reacted"

    def _note_progress(self) -> None:
        """Keep controls that only exist while something is typed."""
        node = self._current
        if node is not None:
            self._discover(page_controls.scan(self.page), parent=node)

    # -- forms -------------------------------------------------------------

    def _submits(self, control: Control) -> bool:
        if control.is_field or control.tag == "a":
            return False
        if control.in_form and control.tag in {"button", "input"}:
            return control.type in {"", "submit"}
        return bool(control.layer and _SUBMIT.search(control.label))

    def _fill_form(self, screen: Screen, submit: Control) -> int:
        """Fill every empty field around *submit*. Returns how many it set."""
        fields = [
            c for c in screen.controls
            if (c.is_field or c.is_toggle)
            and not (c.role == "combobox" and c.tag != "input")
            and (c.form == submit.form if submit.in_form else True)
            and not c.readonly
        ]
        filled = 0
        edited = False
        ticked: set[str] = {c.name or c.shape for c in fields if c.is_toggle and c.checked}
        for c in fields:
            locator = self.page.locator(c.selector)
            try:
                if c.is_toggle:
                    group = c.name or c.shape
                    if group in ticked and not (c.required and not c.checked):
                        continue
                    ticked.add(group)
                    locator.click(timeout=CLICK_TIMEOUT_MS)
                elif c.tag == "select":
                    choices = [o for o in c.options if o]
                    if c.value and c.value != c.options[0]:
                        continue
                    if not choices:
                        continue
                    locator.select_option(value=choices[0])
                elif c.type == "file":
                    locator.set_input_files(self._upload_for(c))
                elif c.value and c.value not in {"0", "1"}:
                    # An edit form arrives filled in; change one thing in it.
                    if edited or c.type not in {"", "text"} or c.tag != "input":
                        continue
                    edited = True
                    locator.fill(f"{c.value} edited")
                else:
                    locator.fill(self._value_for(c))
                filled += 1
            except Exception as exc:  # noqa: BLE001 - the submit's result tells
                log.debug("could not fill %s: %s", c.describe(), exc)
                continue
            self._mark_done(c, "filled in")
        return filled + self._pick_in_dropdowns(submit)

    def _pick_in_dropdowns(self, submit: Control) -> int:
        """Choose the first option in each custom dropdown still empty."""
        tried: set[tuple] = set()
        picked = 0
        while True:
            # Opening one redraws the page, so look again each time.
            waiting = [
                c for c in page_controls.scan(self.page).controls
                if c.role == "combobox" and c.tag != "input"
                and (c.form == submit.form if submit.in_form else True)
                and re.search(r"^(select|choose|pick)\b|^$", c.label, re.IGNORECASE)
                and self._signature(c) not in tried
            ]
            if not waiting:
                return picked
            tried.add(self._signature(waiting[0]))
            try:
                self._press(waiting[0])
                self.page.wait_for_timeout(200)
                options = [
                    c for c in page_controls.scan(self.page).controls if c.role == "option"
                ]
                if options:
                    self._press(options[0])
                    picked += 1
                    self._mark_done(waiting[0], "chose an option")
                else:
                    self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(200)
            except Exception as exc:  # noqa: BLE001 - the submit's result tells
                log.debug("could not use %s: %s", waiting[0].describe(), exc)

    def _mark_done(self, control: Control, detail: str) -> None:
        """A field used as part of its form does not need a turn of its own."""
        signature = self._signature(control)
        for node in [n for n in self._pending if n.target.signature == signature]:
            self._pending.remove(node)
            self._record(control, Verdict.WORKS, detail, action="filled")

    def _value_for(self, control: Control) -> str:
        kind = "textarea" if control.tag == "textarea" else control.type or "text"
        hint = f"{control.label} {control.name} {control.placeholder}".lower()
        today = date.today()
        if kind in {"date", "datetime-local"}:
            days = -9000 if re.search(r"birth|dob", hint) else 2 if "end" in hint else 1
            day = (today + timedelta(days=days)).isoformat()
            return day if kind == "date" else f"{day}T10:30"
        if kind == "time":
            return "11:30" if "end" in hint else "10:30"
        if kind == "week":
            return f"{today:%G-W%V}"
        if kind == "month":
            return today.isoformat()[:7]
        if kind == "color":
            return "#336699"
        if kind == "number":
            low = float(control.min or 1)
            high = float(control.max or max(low, 5))
            return f"{min(max(low, 2), high):g}"
        if "youtu" in hint:
            return "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        if control.placeholder.startswith(("http://", "https://")):
            return "https://example.com/webqa"

        self._created += 1
        suffix = chr(ord("A") + self._created % 26) + chr(ord("A") + self._created // 26 % 26)
        name = f"WebQA {self.settings.marker} {suffix}"
        if kind == "textarea":
            return f"{name}: a test entry written by WebQA."
        template = value_for_field(control.name, kind, control.label, control.placeholder)
        if "email" in template:
            return f"webqa.{self.settings.marker}.{suffix.lower()}@example.com"
        if any(word in template for word in ("name", "text", "string")):
            return name
        return self.data.resolve(template) or name

    def _upload_for(self, control: Control) -> str:
        accepts = f"{control.accept} {control.label}".lower()
        if re.search(r"pdf|doc|text|csv|\.xls", accepts) and "image" not in accepts:
            return str(self.data.pdf_fixture() if "pdf" in accepts else self.data.text_fixture())
        return str(self.data.image_fixture())

    # -- what may leave the browser ----------------------------------------

    def _may_send(self, method: str, url: str, body: str | None) -> bool:
        """Decide on one request that could change data. See the module notes."""
        if self._opening:
            return True
        parts = urlsplit(url)
        if _RENEWS_SESSION.search(parts.path) or _LOGOUT.search(parts.path):
            return True
        if parts.path.rstrip("/").endswith("graphql") and body and '"mutation' not in body:
            return "mutation" not in body
        node = self._current
        if (
            not self.settings.allow_changes
            or node is None
            or (parts.hostname or "") not in self.settings.local_hosts
        ):
            return False
        words = re.sub(r"[/_-]+", " ", parts.path) + f" {node.control.label}"
        if _OUTWARD.search(words) or _BULK.search(words):
            return False
        # The id in the address says whose record this is, whatever the page
        # around the button looked like.
        ids = {m.group(1).lower() for m in _ID_SEGMENT.finditer(parts.path)}
        ours = self._our_ids()
        if ids and ours:
            return bool(ids & ours)
        if node.target.owned:
            return True
        return (
            method == "POST"
            and not _DESTROY.search(words)
            and not _ID_SEGMENT.search(parts.path)
        )

    def _our_ids(self) -> set[str]:
        """Ids of records WebQA made, learnt from what the server returned."""
        records = self.manager.network.records
        for record in records[self._ids_read :]:
            body = record.response_body
            if body and self.settings.marker in body.lower():
                try:
                    self._ids |= _ids_marked(json.loads(body), self.settings.marker)
                except ValueError:
                    log.debug("could not read ids from %s", record.path)
        # The last answers may still be arriving, so read them again next time.
        self._ids_read = max(0, len(records) - 20)
        return self._ids

    def _throttled(self, records: list[NetworkRecord]) -> bool:
        """Wait out a rate limit, rather than reporting it once per button."""
        limited = [r for r in records if r.status == 429]
        if not limited or self._throttle_waits >= 2:
            return False
        self._throttle_waits += 1
        wait = limited[-1].response_headers.get("retry-after", "")
        seconds = min(int(wait), 60) if wait.isdigit() else 30
        self.result.notes.append(f"waited {seconds}s because the server limits request rates")
        self.page.wait_for_timeout(seconds * 1000)
        return True

    # -- judging -----------------------------------------------------------

    def _judge(
        self,
        control: Control,
        records: list[NetworkRecord],
        console: list[ConsoleEntry],
        calls: list[dict],
        changed: bool,
        before: Screen,
        after: Screen,
    ) -> tuple[Verdict, str, list[NetworkRecord]]:
        """What happened, and the requests to blame when it went wrong."""
        # Loading a page is only news when it failed, was held back, or sent a form.
        api = [
            r
            for r in records
            if r.is_api
            or (r.resource_type == "document" and (r.blocked or not r.ok or r.method != "GET"))
            or self._missing_asset(r)
        ]
        broken: list[NetworkRecord] = []
        refused: list[NetworkRecord] = []
        for record in api:
            outcome = self._request_outcome(record)
            if outcome == "broken":
                broken.append(record)
            elif outcome == "refused":
                refused.append(record)
        held = [r for r in api if r.blocked]

        if broken:
            return Verdict.BROKEN, "; ".join(_say(r) for r in broken[:3]), broken
        # A request WebQA held back is a network error to the app, so what it
        # throws in response says nothing about the app.
        errors = [] if held else [
            e
            for e in console
            if e.level == "pageerror"
            and not _INTERRUPTED.search(e.text)
            and self._first_time(("error", e.text))
        ]
        if errors:
            return Verdict.BROKEN, f"the page threw: {errors[0].text[:200]}", []
        if refused:
            return Verdict.REFUSED, "; ".join(_say(r) for r in refused[:2]), []
        if after.crashed and not held:
            return Verdict.BROKEN, "the page went blank", []
        if held:
            names = list(dict.fromkeys(r.signature for r in held))
            return Verdict.HELD_BACK, f"sends {', '.join(names[:3])}", []
        if after.path != before.path and after.missing and not before.missing:
            return Verdict.BROKEN, f"leads to {after.path}, which does not exist", []
        if after.path != before.path:
            return Verdict.WORKS, f"goes to {after.path}", []

        sent = list(dict.fromkeys(r.describe() for r in api if not r.failed))
        if sent:
            return Verdict.WORKS, ", ".join(sent[:3]), []
        if calls:
            asked = calls[0]
            return Verdict.WORKS, f"{asked['kind']}: {asked['text']}".rstrip(": "), []
        if self._submits(control) and after.layer == before.layer:
            empty = [
                c.label for c in after.controls if c.tag == "select" and len(c.options) < 2
            ]
            why = (
                f"{', '.join(empty)} has nothing to choose yet"
                if empty
                else "it may need a value WebQA did not know to give"
            )
            return Verdict.REFUSED, f"the form sent nothing; {why}", []
        if after.layer and after.layer != before.layer:
            return Verdict.WORKS, f'opens "{after.layer}"', []
        if changed or control.current:
            return Verdict.WORKS, "the page changed" if changed else "already selected", []
        if control.is_field:
            return Verdict.WORKS, "accepts input", []
        if control.href and route_of(control.href) == before.path:
            return Verdict.WORKS, "links to this page", []
        return Verdict.NO_EFFECT, "nothing happened", []

    def _request_outcome(self, record: NetworkRecord) -> str:
        if record.blocked or record.ok:
            return "fine"
        if record.failed:
            if _CANCELLED.search(record.failure_text or ""):
                return "fine"
            host = urlsplit(record.url).hostname or ""
            if self.settings.own_hosts and host not in self.settings.own_hosts:
                note = f"{host} could not be reached, which may not be the app's fault"
                if note not in self.result.notes:
                    self.result.notes.append(note)
                return "fine"
        elif record.status is None:
            return "fine"  # still running; slow is not broken
        reads = record.method in {"GET", "HEAD"}
        leaving = self._current is not None and _LOGOUT.search(self._current.control.label)
        if record.status == 401 and reads and (self.sign_in is None or leaving):
            return "fine"  # the page asks who is signed in, and nobody is
        key = (record.method, _ID_SEGMENT.sub("/:id/", record.path), record.status)
        # A failing request the page repeats is one problem, not one per button.
        if reads and not self._first_time(key):
            return "fine"
        if record.failed:
            return "broken"
        if record.status in {401, 403, 429}:
            return "refused"
        if record.status >= 500 or record.status in {404, 405} or reads:
            return "broken"
        return "refused"  # the server did not like the made-up values

    def _missing_asset(self, record: NetworkRecord) -> bool:
        """An image, script or stylesheet of the app's own that is not there."""
        if record.resource_type not in {"image", "script", "stylesheet"}:
            return False
        if (record.status or 0) < 400:
            return False
        host = urlsplit(record.url).hostname or ""
        key = ("asset", record.path)
        if (self.settings.own_hosts and host not in self.settings.own_hosts) or (
            key in self.shared_seen  # a logo missing everywhere is one problem
        ):
            return False
        self.shared_seen.add(key)
        return True

    def _first_time(self, key: tuple) -> bool:
        if key in self._reported:
            return False
        self._reported.add(key)
        return True

    # -- recording ---------------------------------------------------------

    def _record(
        self,
        control: Control,
        verdict: Verdict,
        detail: str,
        records: list[NetworkRecord] | None = None,
        console: list[ConsoleEntry] | None = None,
        bad: list[NetworkRecord] | None = None,
        action: str = "",
    ) -> None:
        interaction = Interaction(
            page=self.settings.path,
            control=control.describe() if control.tag != "page" else f"page {control.label}",
            action=action,
            verdict=verdict,
            detail=detail,
            requests=[r.describe() for r in records or [] if r.is_api],
        )
        if verdict is Verdict.BROKEN:
            interaction.screenshot = self._shoot(control)
            self.result.findings.append(
                Finding(interaction, network=bad or [], console=console or [])
            )
        self.result.interactions.append(interaction)
        self.on_interaction(interaction)

    def _shoot(self, control: Control) -> str | None:
        folder = self.settings.screenshot_dir
        if folder is None:
            return None
        self._shots += 1
        path = folder / f"broken-{self._shots:02d}-{safe_slug(control.label or 'control', 40)}.png"
        shot = capture(self.page, path, full_page=False)
        return str(path) if shot is not None else None

    def _check_leftovers(self) -> None:
        """Say so when a record WebQA created is still there."""
        if not self.settings.allow_changes or not self._created:
            return
        if self._open() is None:
            return
        text = self.page.evaluate("() => document.body.innerText") or ""
        if self.settings.marker.lower() in text.lower():
            self.result.notes.append(
                f'test records named "WebQA {self.settings.marker}" are still on '
                f"{self.settings.path}"
            )
        elif self._saved and not self._our_ids() and not any(t.owned for t in self._known):
            self.result.notes.append(
                f'saved "WebQA {self.settings.marker}", but it never appeared on '
                f"{self.settings.path}, so it was not edited or deleted"
            )


# -- helpers --------------------------------------------------------------


def _plain(text: str, marker: str) -> str:
    """Text with the parts that differ between records taken out."""
    text = re.sub(re.escape(marker) + r"( [A-Z]{2})?", "*", text, flags=re.IGNORECASE)
    return re.sub(r"\d+", "#", text).strip().lower()


def _ids_marked(value: object, marker: str) -> set[str]:
    """Ids of the objects in a response whose own fields contain *marker*."""
    found: set[str] = set()
    if isinstance(value, list):
        for item in value:
            found |= _ids_marked(item, marker)
    elif isinstance(value, dict):
        own = [v for v in value.values() if isinstance(v, str)]
        if any(marker in text.lower() for text in own):
            found |= {
                str(value[key]).lower() for key in ("id", "_id", "uuid", "pk") if value.get(key)
            }
        for item in value.values():
            found |= _ids_marked(item, marker)
    return found


def _say(record: NetworkRecord) -> str:
    """A request and, when the server explained itself, what it said."""
    reason = _reason(record.response_body)
    return f"{record.describe()}{f' ({reason})' if reason else ''}"


def _reason(body: str | None) -> str:
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except ValueError:
        return ""
    if isinstance(parsed, dict):
        for key in ("errors", "message", "detail", "error"):
            if parsed.get(key):
                parsed = parsed[key]
                break
    text = parsed if isinstance(parsed, str) else json.dumps(parsed, ensure_ascii=False)
    return text[:160]


def _first_line(exc: Exception) -> str:
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    covered = next((line for line in lines if "intercepts pointer events" in line), None)
    if covered:
        return "another element covers it"
    return (lines[0] if lines else exc.__class__.__name__)[:160]
