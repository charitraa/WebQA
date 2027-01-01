"""A tiny self-contained web app for integration tests.

Serving a real page over real HTTP is the only way to exercise navigation,
network capture and console capture honestly. The fixture app is deliberately
small and includes one route that fails, one that logs a console error, and one
slow endpoint.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from webqa.config.models import WebQAConfig

INDEX_HTML = """<!doctype html>
<html><head><title>Fixture App</title></head>
<body>
  <h1 id="heading">Fixture App</h1>
  <p id="status">ready</p>
  <form id="login">
    <label for="email">Email</label>
    <input id="email" name="email" type="email" />
    <label for="password">Password</label>
    <input id="password" name="password" type="password" />
    <button type="submit">Sign in</button>
  </form>
  <button id="boom" type="button">Break</button>
  <button id="ok-call" type="button">Fetch OK</button>
  <button id="bad-call" type="button">Fetch Bad</button>
  <a href="/other">Other page</a>
  <script>
    if (location.pathname === '/dashboard' && localStorage.authToken)
      document.getElementById('password').remove();
    document.getElementById('login').addEventListener('submit', async (e) => {
      e.preventDefault();
      const body = JSON.stringify({
        email: document.getElementById('email').value,
        password: document.getElementById('password').value,
      });
      const res = await fetch('/api/login', {method: 'POST', headers: {'Content-Type': 'application/json'}, body});
      if (res.ok) {
        localStorage.setItem('authToken', 'fixture-token');
        document.getElementById('status').textContent = 'signed in';
        history.pushState({}, '', '/dashboard');
      } else {
        document.getElementById('status').textContent = 'Invalid credentials';
      }
    });
    document.getElementById('boom').addEventListener('click', () => {
      throw new TypeError("Cannot read properties of undefined (reading 'theme')");
    });
    document.getElementById('ok-call').addEventListener('click', () => fetch('/api/ok'));
    document.getElementById('bad-call').addEventListener('click', () => fetch('/api/bad'));
  </script>
</body></html>
"""

OTHER_HTML = """<!doctype html>
<html><head><title>Other</title></head>
<body><h1>Other page</h1><p>secondary</p></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep pytest output clean
        return

    def _send(self, status: int, body: str, content_type: str = "text/html") -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in {"/", "/dashboard", "/login"}:
            self._send(200, INDEX_HTML)
        elif path == "/slow-guard":
            self._send(200, "<p>Checking</p><script>setTimeout(() => location = '/login', 4000)</script>")
        elif path == "/other":
            self._send(200, OTHER_HTML)
        elif path == "/api/ok":
            self._send(200, json.dumps({"ok": True}), "application/json")
        elif path == "/api/bad":
            self._send(500, json.dumps({"detail": "boom"}), "application/json")
        elif path == "/api/slow":
            import time

            time.sleep(1.2)
            self._send(200, json.dumps({"ok": True}), "application/json")
        else:
            self._send(404, "<h1>Page not found</h1>")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        if self.path == "/api/login":
            if payload.get("password") == "pw-crash":
                self._send(500, json.dumps({"detail": "boom"}), "application/json")
            elif payload.get("email") == "test@example.com" and payload.get("password") == "pw-correct":
                self._send(200, json.dumps({"token": "t"}), "application/json")
            else:
                self._send(401, json.dumps({"detail": "Invalid credentials"}), "application/json")
        else:
            self._send(404, json.dumps({"detail": "not found"}), "application/json")


@pytest.fixture(scope="session")
def fixture_app() -> str:
    """Serve the fixture app on a free port for the whole session."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def browser_config(tmp_path: Path) -> WebQAConfig:
    config = WebQAConfig(project_root=tmp_path)
    config.browser.headless = True
    config.testing.timeout = 10_000
    config.browser.trace = "off"
    for directory in config.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    return config


@pytest.fixture
def playwright_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.skip("playwright is not installed")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            browser.close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"chromium is not available: {exc}")
    return True


@pytest.fixture(scope="session")
def launchable():
    """Whether an engine can start here, checked once per engine."""
    from webqa.browser.manager import BrowserUnavailable, create_manager

    known: dict[tuple[str, str], str | None] = {}

    def check(config: WebQAConfig) -> str | None:
        key = (config.browser.engine, config.browser.browser)
        if key not in known:
            try:
                with create_manager(config):
                    known[key] = None
            except BrowserUnavailable as exc:
                known[key] = str(exc)
        return known[key]

    return check


@pytest.fixture(params=["playwright-chromium", "selenium-chromium", "selenium-firefox"])
def engine_config(request, browser_config, launchable) -> WebQAConfig:
    """The same test, run on every engine: their verdicts must agree."""
    engine, browser = request.param.split("-")
    browser_config.browser.engine = engine
    browser_config.browser.browser = browser
    problem = launchable(browser_config)
    if problem:
        pytest.skip(problem)
    return browser_config
