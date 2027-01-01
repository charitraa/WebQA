"""Using every control on a real page, and never touching anyone's data."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webqa.reports import bugs as bug_reports
from webqa.tests.executor import TestExecutor
from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    TestCase,
    TestCategory,
    TestStep,
)
from webqa.tests.results import Outcome, Verdict

pytestmark = pytest.mark.integration

PAGE = """<!doctype html><html><head><title>People</title></head><body>
<nav><a href="/people">People</a></nav>
<main>
  <h1>People</h1>
  <button id="dead">Notifications</button>
  <button id="report">Load report</button>
  <button id="crash">Show chart</button>
  <button id="export">Export</button>
  <input id="search" placeholder="Search people">
  <button id="add">Add person</button>
  <button id="help">Help</button>
  <button id="wipe">Delete all</button>
  <ul id="list"></ul>
</main>
<div id="modal" style="display:none;position:fixed;inset:0;background:#0008;z-index:5">
  <div style="background:#fff;padding:20px;margin:80px">
    <h2>Add person form</h2>
    <label>Full name</label><input id="name" type="text">
    <label for="mail">Email</label><input id="mail" type="email">
    <label for="team">Team</label>
    <select id="team"><option value="">Choose</option><option value="a">A</option></select>
    <button id="save">Save</button><button id="cancel">Cancel</button>
  </div>
</div>
<script>
  const $ = (id) => document.getElementById(id);
  const send = (method, url, body) => fetch(url, {method, body: body && JSON.stringify(body)});
  const draw = async () => {
    const people = await (await fetch('/api/people')).json();
    const wanted = $('search').value.toLowerCase();
    $('list').replaceChildren(...people.filter((p) => p.name.toLowerCase().includes(wanted))
      .map((p) => {
        const row = document.createElement('li');
        row.append(p.name + ' ');
        for (const [text, act] of [
          ['Edit', () => send('PUT', '/api/people/' + p.id, {name: p.name + ' edited'})],
          ['Email', () => send('POST', '/api/people/' + p.id + '/send-email')],
          ['Delete', () => confirm('Sure?') && send('DELETE', '/api/people/' + p.id)],
        ]) {
          const button = document.createElement('button');
          button.textContent = text;
          button.onclick = async () => { try { await act(); } catch (e) {} draw(); };
          row.append(button);
        }
        return row;
      }));
  };
  $('search').oninput = draw;
  $('report').onclick = () => fetch('/api/report');
  $('crash').onclick = () => { throw new TypeError('chart data is undefined'); };
  $('help').onclick = () => {
    history.pushState({}, '', '/help'); document.querySelector('h1').textContent = '404 Page not found';
  };
  $('export').onclick = () => {
    const a = document.createElement('a'); a.href = '/x.csv'; a.download = 'people.csv'; a.click();
  };
  $('wipe').onclick = () => confirm('Everything?') && send('DELETE', '/api/people/all');
  $('add').onclick = () => { $('modal').style.display = 'block'; };
  $('cancel').onclick = () => { $('modal').style.display = 'none'; };
  $('save').onclick = async () => {
    const body = {name: $('name').value, email: $('mail').value, team: $('team').value};
    if (!body.name || !body.email || !body.team) return;
    try { await send('POST', '/api/people', body); } catch (e) { return; }
    $('modal').style.display = 'none';
    draw();
  };
  draw();
</script></body></html>"""


@pytest.fixture
def people_app():
    """A page over a server that remembers every write it receives."""
    people = {1: "Asha", 2: "Bikram"}
    writes: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return

        def _reply(self, status: int, body: str, kind: str = "application/json") -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

        def _body(self) -> dict:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return json.loads(raw or b"{}")

        def do_GET(self) -> None:
            if self.path == "/people":
                self._reply(200, PAGE, "text/html")
            elif self.path == "/api/people":
                self._reply(200, json.dumps([{"id": i, "name": n} for i, n in people.items()]))
            elif self.path == "/api/report":
                self._reply(500, '{"message": "no such table: report"}')
            else:
                self._reply(404, "{}")

        def do_POST(self) -> None:
            body = self._body()
            writes.append(("POST", self.path))
            if self.path == "/api/people":
                people[max(people) + 1] = body["name"]
            self._reply(201, "{}")

        def do_PUT(self) -> None:
            body = self._body()
            writes.append(("PUT", self.path))
            people[int(self.path.rsplit("/", 1)[1])] = body["name"]
            self._reply(200, "{}")

        def do_DELETE(self) -> None:
            writes.append(("DELETE", self.path))
            people.pop(int(self.path.rsplit("/", 1)[1]), None)
            self._reply(204, "")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", people, writes
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def explore(engine_config, people_app):
    def run(allow_changes: bool):
        engine_config.security.save_test_records = allow_changes
        test = TestCase(
            id="TEST-001",
            name="Every button and action on /people",
            category=TestCategory.FUNCTIONAL,
            steps=[TestStep(action=ActionType.EXPLORE, target="/people")],
            expected=[Expectation(kind=ExpectationKind.CONTROLS_WORK)],
        )
        return TestExecutor(engine_config, people_app[0]).run([test])

    return run


def verdicts(summary) -> dict[str, Verdict]:
    return {i.control: i.verdict for i in summary.interactions()}


def test_by_default_everything_is_used_and_nothing_is_changed(explore, people_app) -> None:
    _, people, writes = people_app
    summary = explore(allow_changes=False)

    assert writes == []
    assert people == {1: "Asha", 2: "Bikram"}

    found = verdicts(summary)
    assert found['button "Notifications"'] is Verdict.NO_EFFECT
    assert found['button "Export"'] is Verdict.WORKS
    assert found['field "Search people"'] is Verdict.WORKS
    assert found['button "Load report"'] is Verdict.BROKEN
    assert found['button "Show chart"'] is Verdict.BROKEN
    assert found['button "Help"'] is Verdict.BROKEN
    for button in ("Edit", "Email", "Delete", "Delete all"):
        assert found[f'button "{button}"'] is Verdict.HELD_BACK, button
    # The dialog was opened, filled in and submitted, and only then held back.
    assert found['button "Save" in "Add person form"'] is Verdict.HELD_BACK
    assert found['button "Cancel" in "Add person form"'] is Verdict.WORKS


def test_each_broken_button_is_a_bug_of_its_own(explore) -> None:
    summary = explore(allow_changes=False)
    assert summary.results[0].outcome is Outcome.FAILED
    titles = [bug.title for bug in bug_reports.build(summary).bugs]
    assert len(titles) == 3
    assert any("leads to /help, which does not exist" in title for title in titles)
    assert any("/api/report" in title for title in titles)


def test_with_changes_allowed_only_its_own_records_are_touched(explore, people_app) -> None:
    _, people, writes = people_app
    explore(allow_changes=True)

    # It really created, edited and deleted a record...
    assert ("POST", "/api/people") in writes
    assert ("PUT", "/api/people/3") in writes
    assert ("DELETE", "/api/people/3") in writes
    # ...and left the ones that were there before exactly as they were.
    assert people == {1: "Asha", 2: "Bikram"}
    assert not [path for _, path in writes if path.endswith(("/1", "/2", "/all"))]
    # Nothing was sent to a person, not even about a test record.
    assert not [path for _, path in writes if "send-email" in path]
