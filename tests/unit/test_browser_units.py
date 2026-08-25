"""Browser-layer units that need no live browser."""

from __future__ import annotations

import json

from webqa.browser.console import ConsoleRecorder, _first_source_frame, _is_noise
from webqa.browser.network import (
    MINOR_RESOURCE_TYPES,
    NetworkRecord,
    NetworkRecorder,
    find_matching,
    paths_match,
)
from webqa.util.redaction import REDACTED

# -- fakes ----------------------------------------------------------------


class FakeRequest:
    def __init__(self, method="GET", url="http://app/api/x", resource_type="xhr",
                 headers=None, post_data=None):
        self.method = method
        self.url = url
        self.resource_type = resource_type
        self.headers = headers or {}
        self.post_data = post_data
        self.failure = "net::ERR_INTERNET_DISCONNECTED"


class FakeResponse:
    def __init__(self, request, status=200, headers=None, body=""):
        self.request = request
        self.status = status
        self.status_text = "OK"
        self.headers = headers or {}
        self.url = request.url
        self._body = body

    def text(self):
        return self._body


class FakeConsoleMessage:
    def __init__(self, type_="log", text="", location=None):
        self.type = type_
        self.text = text
        self.location = location or {}


class FakeError:
    def __init__(self, message, stack=None):
        self.message = message
        self.stack = stack


# -- path matching --------------------------------------------------------


def test_path_matching_handles_params_and_prefixes() -> None:
    assert paths_match("/api/posts/5", "/api/posts/:id")
    assert paths_match("/api/posts", "/posts")  # proxied under a prefix
    assert not paths_match("/api/posts", "/api/users")
    assert not paths_match("/api/posts", "/api/posts/:id")


def test_find_matching_respects_method() -> None:
    records = [
        NetworkRecord(method="PUT", url="u", path="/api/profile"),
        NetworkRecord(method="PATCH", url="u", path="/api/profile"),
    ]
    assert len(find_matching(records, "PUT", "/api/profile")) == 1
    assert len(find_matching(records, "ANY", "/api/profile")) == 2


# -- network recording ----------------------------------------------------


def test_api_requests_are_recorded() -> None:
    recorder = NetworkRecorder()
    request = FakeRequest("POST", "http://app/api/auth/login")
    recorder._on_request(request)
    recorder._on_response(FakeResponse(request, 201, body='{"ok":true}'))

    assert len(recorder.records) == 1
    record = recorder.records[0]
    assert record.signature == "POST /api/auth/login"
    assert record.status == 201
    assert record.ok
    # Bodies are re-serialised by redaction, so compare parsed values.
    assert json.loads(record.response_body) == {"ok": True}


def test_successful_asset_requests_are_not_recorded() -> None:
    """A dev server serves hundreds of modules; a working one is not evidence."""
    recorder = NetworkRecorder()
    for resource_type in MINOR_RESOURCE_TYPES:
        request = FakeRequest("GET", f"http://app/x.{resource_type}", resource_type)
        recorder._on_request(request)
        recorder._on_response(FakeResponse(request, 200))
    assert recorder.records == []


def test_failing_asset_requests_are_recorded() -> None:
    recorder = NetworkRecorder()
    request = FakeRequest("GET", "http://app/missing.js", "script")
    recorder._on_request(request)
    recorder._on_response(FakeResponse(request, 404))
    assert [r.path for r in recorder.records] == ["/missing.js"]


def test_transport_failures_are_recorded() -> None:
    recorder = NetworkRecorder()
    request = FakeRequest("POST", "http://app/api/posts")
    recorder._on_request(request)
    recorder._on_request_failed(request)

    record = recorder.records[0]
    assert record.failed
    assert not record.ok
    assert "ERR_INTERNET_DISCONNECTED" in record.failure_text


def test_credentials_are_stripped_at_capture() -> None:
    recorder = NetworkRecorder(secret_values=["hunter2"])
    request = FakeRequest(
        "POST",
        "http://app/api/auth/login?token=abc123secret",
        headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig"},
        post_data='{"email":"a@b.com","password":"hunter2"}',
    )
    recorder._on_request(request)
    record = recorder.records[0]

    assert record.request_headers["Authorization"] == REDACTED
    assert "hunter2" not in record.request_body
    assert "a@b.com" in record.request_body
    assert "abc123secret" not in record.url


def test_response_bodies_are_capped() -> None:
    recorder = NetworkRecorder()
    request = FakeRequest("GET", "http://app/api/big")
    recorder._on_request(request)
    recorder._on_response(FakeResponse(request, 200, body="x" * 50_000))
    assert "truncated" in recorder.records[0].response_body


def test_markers_scope_records_to_a_step() -> None:
    recorder = NetworkRecorder()
    first = FakeRequest("GET", "http://app/api/one")
    recorder._on_request(first)
    marker = recorder.mark()
    second = FakeRequest("GET", "http://app/api/two")
    recorder._on_request(second)
    assert [r.path for r in recorder.since(marker)] == ["/api/two"]


def test_a_broken_request_object_does_not_break_the_run() -> None:
    recorder = NetworkRecorder()
    recorder._on_request(object())
    assert recorder.records == []


# -- console recording ----------------------------------------------------


def test_console_errors_and_page_errors_are_captured() -> None:
    recorder = ConsoleRecorder()
    recorder._on_console(FakeConsoleMessage("error", "boom"))
    recorder._on_page_error(
        FakeError(
            "TypeError: undefined",
            "TypeError: undefined\n    at Dashboard (http://app/src/pages/Dashboard.tsx:42:9)",
        )
    )
    assert len(recorder.errors()) == 2
    page_error = recorder.entries[1]
    assert page_error.level == "pageerror"
    assert page_error.location.endswith("Dashboard.tsx:42:9")


def test_dev_server_noise_is_filtered() -> None:
    recorder = ConsoleRecorder()
    for text in ("[vite] connected.", "Download the React DevTools", "[HMR] update"):
        recorder._on_console(FakeConsoleMessage("log", text))
        assert _is_noise(text)
    assert recorder.entries == []


def test_console_messages_are_redacted() -> None:
    recorder = ConsoleRecorder(secret_values=["hunter2"])
    recorder._on_console(FakeConsoleMessage("error", "login failed for hunter2"))
    assert "hunter2" not in recorder.entries[0].text


def test_stack_frames_skip_library_code() -> None:
    stack = (
        "Error: x\n"
        "    at foo (http://app/node_modules/react-dom/index.js:1:1)\n"
        "    at bar (http://app/src/pages/Posts.tsx:42:9)"
    )
    assert _first_source_frame(stack).endswith("src/pages/Posts.tsx:42:9")
    assert _first_source_frame(None) is None
