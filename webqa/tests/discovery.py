"""Finding an app's pages and its login form in the browser.

Source analysis knows the routes of the frameworks it can read. Every web app,
whatever it was written in, has links and a login form a person can recognise.
This module works from those, so an app needs no supported framework, and no
source at all, to be tested.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit

from webqa.browser.bidi import changes_data
from webqa.tests.models import ActionType, SelectorHint, TestStep

#: Pages of one kind (`/posts/a`, `/posts/b`, ...) opened under one parent.
MAX_SIBLINGS = 50

#: Where login forms usually live, tried when nothing on the page leads to one.
LOGIN_PATHS = (
    "/login", "/signin", "/sign-in", "/auth/login", "/accounts/login/", "/user/login",
    "/users/sign_in", "/admin/login", "/admin", "/login.php", "/#/login",
)

SIGN_IN = re.compile(r"\b(log|sign)[\s_-]?in\b", re.IGNORECASE)
SIGN_UP = re.compile(
    r"regist|sign[\s_-]?up|create[\s_-]?(an[\s_-]?)?account|forgot|reset", re.IGNORECASE
)
_SIGN_OUT = re.compile(r"(log|sign)[\s_-]?(out|off)\b", re.IGNORECASE)
#: Files rather than pages. Server-side page extensions are not in the list.
_FILE = re.compile(
    r"\.(pdf|zip|gz|tar|rar|7z|png|jpe?g|gif|svg|webp|ico|mp[34]|avi|mov|webm|wav|css|js|json|"
    r"xml|rss|atom|txt|csv|docx?|xlsx?|pptx?|exe|dmg|apk|woff2?|ttf)$",
    re.IGNORECASE,
)
#: A segment naming one record rather than a section: an id, or a long slug.
_RECORD = re.compile(
    r"^(\d+|[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{24}|[\w%.]+(-[\w%.]+){2,}|\S*\d{3,}\S*|\S{28,})$",
    re.IGNORECASE,
)


def route_of(url: str) -> str:
    """The page an address shows, counting ``#/`` routes as pages."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/") or "/"
    if re.match(r"!?/", parts.fragment):
        path += "#" + (parts.fragment.split("?")[0].rstrip("/") or "/")
    return path


def in_hash(address: str, hash_routing: bool) -> str:
    """``/login`` as an app that routes after the ``#`` wants it: ``/#/login``."""
    if hash_routing and address.startswith("/") and "#" not in address:
        return f"/#{address}"
    return address


def address_of(url: str) -> str:
    """What to open to get back to the page: its route and its query."""
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    if re.match(r"!?/", parts.fragment):
        path += f"#{parts.fragment}"
    return path


def is_page(url: str) -> bool:
    """Whether opening *url* shows a page and does nothing else."""
    path = urlsplit(url).path
    return not (_FILE.search(path) or _SIGN_OUT.search(url) or changes_data("GET", url))


def pattern_of(address: str) -> str:
    """The same text for every page of one kind: ``/posts/7`` and ``/posts/8``."""
    parts = urlsplit(address)

    def plain(path: str) -> str:
        return "/".join(":id" if _RECORD.match(s) else s for s in path.split("/")).rstrip("/")

    out = plain(parts.path) or "/"
    if parts.query:
        # `?page=about` picks a page; `?page=2` and `?q=anything` do not.
        query = sorted(
            (k, "#" if not v or re.search(r"[\d\s%+]", v) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        )
        out += "?" + urlencode(query, safe="#")
    if re.match(r"!?/", parts.fragment):
        out += "#" + (plain(parts.fragment.split("?")[0]) or "/")
    return out


@dataclass
class PageBook:
    """The pages found so far, one for each kind, in the order they appeared."""

    limit: int = 40
    #: Route patterns from the source, such as ``/profile/:username``.
    kinds: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    #: Kinds of page not opened because the limit was reached.
    left_out: int = 0
    taken: int = 0
    _known: set[str] = field(default_factory=set)
    _siblings: Counter = field(default_factory=Counter)
    #: Layouts seen under each parent, and parents whose pages look the same.
    _layouts: dict[str, set[str]] = field(default_factory=dict)
    _collections: set[str] = field(default_factory=set)

    def cover(self, pattern: str) -> None:
        """Leave out pages that a planned test already opens."""
        self._known.add(pattern_of(re.sub(r"/:\w+", "/0", pattern)))

    def add(self, address: str) -> bool:
        if not is_page(address):
            return False
        pattern = self._kind_of(address)
        if pattern in self._known or _parent(address) in self._collections:
            return False
        self._known.add(pattern)
        route = pattern.split("?")[0]
        family = route if "?" in pattern else route.rsplit("/", 1)[0]
        self._siblings[family] += 1
        # A page reached with many different queries is one page with filters.
        if self._siblings[family] > (6 if "?" in pattern else MAX_SIBLINGS):
            return False
        if self.taken + len(self.waiting) >= self.limit:
            self.left_out += 1
            return False
        self.waiting.append(address)
        return True

    def _kind_of(self, address: str) -> str:
        route = route_of(address)
        if route not in self.kinds:
            for kind in self.kinds:
                if ":" in kind and re.fullmatch(re.sub(r":\w+", "[^/]+", kind), route):
                    return kind
        return pattern_of(address)

    def learn(self, address: str, layout: str) -> None:
        """Two pages side by side with the same controls show records of one kind."""
        parent = _parent(address)
        if "?" not in address and re.search(r"button|input", layout):
            # `/?tab=all` is this page again, if it has the same controls.
            self._layouts.setdefault(f"{route_of(address)}?", set()).add(layout)
        if not parent:
            return  # pages at the top level are the sections of the app
        layouts = self._layouts.setdefault(parent, set())
        if layout in layouts:
            self._collections.add(parent)
            self.waiting = [a for a in self.waiting if _parent(a) != parent]
        layouts.add(layout)

    def take(self) -> str | None:
        if not self.waiting:
            return None
        self.taken += 1
        return self.waiting.pop(0)


def _parent(address: str) -> str:
    """``/profile`` for ``/profile/asha``; empty for a page at the top level."""
    route = route_of(address)
    if "?" in address:
        return f"{route}?"
    head = route.rsplit("/", 1)[0]
    return "" if head in {"", "/#", "/#!"} else head


_FIND_LOGIN = r"""
() => {
    const shown = (el) => {
        const box = el.getBoundingClientRect();
        return box.width > 1 && box.height > 1 && getComputedStyle(el).visibility === 'visible';
    };
    const passwords = [...document.querySelectorAll('input[type=password]')].filter(shown);
    if (passwords.length !== 1) return null;
    const password = passwords[0];
    const users = (root) => [...root.querySelectorAll('input')].filter((el) => shown(el)
        && ['text', 'email', 'tel', 'number'].includes(el.type) && !el.readOnly);
    let scope = password.form;
    for (let n = password.parentElement; !scope && n; n = n.parentElement)
        if (users(n).length || n === document.body) scope = n;
    if (users(scope).length !== 1) return null;
    const css = (el) => {
        const only = (s) => document.querySelectorAll(s).length === 1;
        const tag = el.tagName.toLowerCase();
        if (el.id && only('#' + CSS.escape(el.id))) return '#' + CSS.escape(el.id);
        const name = el.getAttribute('name');
        if (name && only(`${tag}[name=${JSON.stringify(name)}]`))
            return `${tag}[name=${JSON.stringify(name)}]`;
        const path = [];
        for (let n = el; n && n !== document.documentElement; n = n.parentElement)
            path.unshift(`${n.tagName.toLowerCase()}:nth-child(${
                [...n.parentElement.children].indexOf(n) + 1})`);
        return 'html > ' + path.join(' > ');
    };
    const text = (el) => (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
    const buttons = [...scope.querySelectorAll('button, input[type=submit], [role=button]')]
        .filter(shown);
    const submit = buttons.find((el) => /\b(log|sign)[\s-]?in\b/i.test(text(el))
            && !/\b(with|using)\b/i.test(text(el)))
        || buttons.find((el) => el.type === 'submit') || buttons[buttons.length - 1];
    return {user: css(users(scope)[0]), password: css(password),
            submit: submit ? css(submit) : null, label: submit ? text(submit) : ''};
}
"""


def find_login(page) -> list[TestStep] | None:
    """Steps that sign in with the form on screen, or ``None`` if there is none."""
    form = page.evaluate(_FIND_LOGIN)
    address = address_of(page.url)
    if form is None or SIGN_UP.search(form["label"]):
        return None
    if SIGN_UP.search(route_of(page.url)) and not SIGN_IN.search(form["label"]):
        return None
    steps = [
        TestStep(action=ActionType.NAVIGATE, target=address, description=f"Open {address}"),
        TestStep(action=ActionType.FILL, target="email or username", value="{{test_email}}",
                 selector=SelectorHint(css=form["user"]), description="Enter the login"),
        TestStep(action=ActionType.FILL, target="password", value="{{test_password}}",
                 selector=SelectorHint(css=form["password"]), description="Enter the password"),
    ]
    if form["submit"]:
        steps.append(TestStep(
            action=ActionType.CLICK, target=form["label"] or "the sign-in button",
            selector=SelectorHint(css=form["submit"]), description="Sign in",
        ))
    else:
        steps.append(TestStep(
            action=ActionType.PRESS, target="password", value="Enter",
            selector=SelectorHint(css=form["password"]), description="Sign in",
        ))
    return steps
