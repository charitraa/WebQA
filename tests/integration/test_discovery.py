"""Testing an app WebQA knows nothing about: no source, plain HTML pages."""

from __future__ import annotations

import html
import http.server
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from webqa.analyzer.models import ProjectAnalysis
from webqa.tests.executor import TestExecutor
from webqa.tests.generator import TestGenerator
from webqa.tests.results import Outcome

PAGE = "<!doctype html><title>Shop</title><nav><a href='/'>Home</a> {nav}</nav><main>{main}</main>"
FORM = (
    "<h1>{title}</h1><form method=post {action}><input name=name value='{value}' required>"
    "<button>Save</button></form>"
)


class Shop(http.server.BaseHTTPRequestHandler):
    """Server-rendered, with a cookie login and deletion through a plain link."""

    def log_message(self, *_args) -> None: ...

    def _page(self, main: str, status: int = 200) -> None:
        signed_in = "sid=ok" in (self.headers.get("Cookie") or "")
        nav = (
            "<a href='/items'>Items</a> <a href='/logout'>Log out</a>"
            if signed_in else "<a href='/members/enter'>Sign in</a>"
        )
        body = PAGE.format(nav=nav, main=main).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _go(self, where: str, cookie: str | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path, items = urlsplit(self.path).path, self.server.items
        signed_in = "sid=ok" in (self.headers.get("Cookie") or "")
        if path == "/":
            return self._page("<h1>Shop</h1><p>Error codes: 404, 500</p><ul>"
                "<li><button onclick='this.append(1)'>One</button></li>"
                "<li><button onclick='this.append(2)'>Two</button></li></ul><img src='/logo.png'><a href='/broken'>Offers</a>")
        if path == "/logo.png":
            return self.send_error(404)
        if path == "/broken":
            return self._page("<h1>Server error</h1>", 500)
        if path == "/members/enter":
            return self._page(
                "<form method=post><input name=who><input name=secret type=password>"
                "<button>Enter</button></form>"
            )
        if path == "/logout":
            return self._go("/", "sid=; Path=/; Max-Age=0")
        if not signed_in:
            return self._go("/members/enter")
        if path == "/items":
            rows = "".join(
                f"<tr><td>{html.escape(name)}</td><td><a href='/items/{key}/edit'>Edit</a> "
                f"<a href='/items/{key}/delete'>Delete</a></td></tr>"
                for key, name in items.items()
            )
            return self._page(f"<a href='/items/new'>New item</a><table>{rows}</table>")
        if path == "/items/new":
            return self._page(FORM.format(title="New", action="", value=""))
        key = int(path.split("/")[2])
        if path.endswith("/delete"):
            self.server.writes.append(("delete", items.pop(key, None)))
            return self._go("/items")
        return self._page(FORM.format(title="Edit", action="", value=html.escape(items[key])))

    def do_POST(self) -> None:
        data = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path == "/members/enter":
            if data.get("who") == ["test@example.com"] and data.get("secret") == ["password123"]:
                return self._go("/items", "sid=ok; Path=/")
            return self._page("Wrong login", 401)
        items, name = self.server.items, data["name"][0]
        if self.path == "/items/new":
            self.server.writes.append(("create", name))
            items[max(items) + 1] = name
        else:
            key = int(self.path.split("/")[2])
            self.server.writes.append(("edit", items[key]))
            items[key] = name
        return self._go("/items")


@pytest.fixture
def shop(engine_config, monkeypatch):
    account = engine_config.auth.test_user
    account.email_env, account.password_env = "WEBQA_TEST_EMAIL", "WEBQA_TEST_PASSWORD"
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "test@example.com")
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "password123")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    server.items, server.writes = {1: "Lamp", 2: "Chair"}, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def _run(engine_config, shop, changes: bool, page: str | None = None, **options):
    engine_config.security.save_test_records = changes
    plan = TestGenerator(ProjectAnalysis()).generate()
    executor = TestExecutor(
        engine_config, base_url=f"http://127.0.0.1:{shop.server_address[1]}", seed=5, **options
    )
    summary = executor.run([], plan=plan, discover=page is None, page=page)
    return {r.name.removeprefix("Every button and action on "): r for r in summary.results}


def test_an_unknown_app_is_found_and_nothing_is_changed(engine_config, shop) -> None:
    results = _run(engine_config, shop, changes=False)

    assert results["Login"].outcome is Outcome.PASSED
    assert {"/", "/items", "/items/new", "/items/1/edit"} <= set(results)
    # The delete link is held back, and so are both forms.
    assert shop.writes == []
    assert shop.items == {1: "Lamp", 2: "Chair"}
    said = [f"{i.control} {i.detail}" for r in results.values() for i in r.interactions]
    assert any("GET /items/1/delete" in line for line in said)
    assert any("POST /items/new" in line for line in said)
    assert results["/"].outcome is Outcome.FAILED
    assert "/broken" not in results  # reported once, where the link is
    assert {'button "One" the page changed', 'button "Two" the page changed'} <= set(said)
    assert any("/logo.png -> 404" in line for line in said)
    assert any("500" in f.name + str(f.expectations) for f in results["/"].findings)


def test_only_its_own_records_are_changed(engine_config, shop) -> None:
    _run(engine_config, shop, changes=True)

    assert any(kind == "create" for kind, _ in shop.writes)
    assert all("WebQA" in name for _, name in shop.writes)
    assert shop.items[1] == "Lamp" and shop.items[2] == "Chair"


def test_one_page_can_be_tested_alone(engine_config, shop) -> None:
    results = _run(engine_config, shop, changes=False, page="/items")
    assert set(results) == {"Login", "/items"}
    assert results["/items"].outcome is Outcome.PASSED


def test_the_login_is_asked_for_when_it_is_missing(engine_config, shop, monkeypatch) -> None:
    monkeypatch.delenv("WEBQA_TEST_EMAIL")
    monkeypatch.delenv("WEBQA_TEST_PASSWORD")
    asked = []

    def ask(where: str) -> bool:
        asked.append(where)
        monkeypatch.setenv("WEBQA_TEST_EMAIL", "test@example.com")
        monkeypatch.setenv("WEBQA_TEST_PASSWORD", "password123")
        return True

    results = _run(engine_config, shop, changes=False, ask_login=ask)
    assert asked == ["/members/enter"]
    assert results["Login"].outcome is Outcome.PASSED
    assert "/items" in results
    # Typed in half-way through, and still never written down.
    assert "password123" not in "".join(r.model_dump_json() for r in results.values())
