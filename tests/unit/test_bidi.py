"""Translating BiDi events into records, without a browser."""

from __future__ import annotations

from webqa.browser.bidi import BiDiObserver, error_message, format_stack, resource_type
from webqa.browser.console import ConsoleRecorder
from webqa.browser.network import NetworkRecorder
from webqa.util.redaction import REDACTED


def make_observer() -> BiDiObserver:
    return BiDiObserver(NetworkRecorder(["hunter2"]), ConsoleRecorder(["hunter2"]))


def event(request_id: str = "1", url: str = "http://localhost/api/x", **extra) -> dict:
    request = {
        "request": request_id,
        "method": "GET",
        "url": url,
        "headers": [],
        "initiatorType": "fetch",
    }
    return {"request": request, "redirectCount": 0, **extra}


RESPONSE = {"response": {"status": 200, "statusText": "OK", "headers": []}}


def test_a_response_reported_before_its_request_is_not_lost() -> None:
    """Chrome does this for fast responses."""
    observer = make_observer()
    observer.handle("network.responseStarted", event(**RESPONSE))
    assert observer.network.records == []
    observer.handle("network.beforeRequestSent", event())
    observer.handle("network.responseCompleted", event(**RESPONSE))

    assert [r.status for r in observer.network.records] == [200]
    assert observer.wait_until_quiet(timeout=0.5, quiet=0)


def test_an_unanswered_request_keeps_the_page_busy() -> None:
    observer = make_observer()
    observer.handle("network.beforeRequestSent", event())
    assert not observer.wait_until_quiet(timeout=0.1, quiet=0)
    assert observer.network.records[0].describe().endswith("no response")


def test_a_failed_request_is_recorded_as_failed() -> None:
    observer = make_observer()
    observer.handle("network.beforeRequestSent", event())
    observer.handle("network.fetchError", event(errorText="net::ERR_INTERNET_DISCONNECTED"))
    record = observer.network.records[0]
    assert record.failed
    assert record.failure_text == "net::ERR_INTERNET_DISCONNECTED"


def test_requests_the_application_did_not_make_are_ignored() -> None:
    observer = make_observer()
    observer.handle("network.beforeRequestSent", event(url="http://localhost/favicon.ico"))
    observer.handle("network.beforeRequestSent", event(initiator={"type": "preflight"}))
    assert observer.network.records == []


def test_bodies_that_arrive_later_are_still_redacted() -> None:
    observer = make_observer()
    observer.handle("network.beforeRequestSent", event())
    exchange = next(iter(observer._exchanges.values()))
    observer.network.attach_body(exchange, "response", '{"password": "hunter2", "id": 7}')
    body = observer.network.records[0].response_body
    assert "hunter2" not in body
    assert REDACTED in body
    assert "7" in body


def test_an_uncaught_error_keeps_its_source_location() -> None:
    observer = make_observer()
    frame = {"url": "http://localhost/a.js", "functionName": "go", "lineNumber": 4, "columnNumber": 2}
    observer.handle(
        "log.entryAdded",
        {"type": "javascript", "text": "TypeError: boom", "stackTrace": {"callFrames": [frame]}},
    )
    entry = observer.console.entries[0]
    assert (entry.level, entry.text) == ("pageerror", "boom")
    # BiDi counts from zero; people and source maps count from one.
    assert entry.location == "http://localhost/a.js:5:3"


def test_helpers() -> None:
    assert error_message("Note: not an error") == "Note: not an error"
    assert format_stack("x", []) == "x"
    assert resource_type({"request": {"goog:resourceType": "XHR"}}) == "xhr"
    assert resource_type({"request": {"initiatorType": "xmlhttprequest"}}) == "xhr"
    assert resource_type({"request": {"destination": "style"}}) == "stylesheet"


def test_a_browser_complaint_is_not_reported_as_a_crash() -> None:
    """Firefox files a CORS refusal as a JavaScript error, with no stack."""
    observer = make_observer()
    observer.handle(
        "log.entryAdded",
        {"type": "javascript", "level": "error", "text": "Cross-Origin Request Blocked: no"},
    )
    assert observer.console.entries[0].level == "error"
