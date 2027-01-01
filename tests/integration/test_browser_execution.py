"""Real browser execution: navigation, actions, observation and assertions.

These tests launch Chromium against a locally served fixture app. They are the
only place WebQA's claim that "a test passes only when a browser verified it"
can actually be checked.
"""

from __future__ import annotations

import pytest

from webqa.browser.actions import ActionContext, ActionExecutor
from webqa.browser.dom import snapshot
from webqa.browser.manager import create_manager
from webqa.tests.assertions import Observation, evaluate
from webqa.tests.data import TestDataProvider
from webqa.tests.models import (
    ActionType,
    Expectation,
    SelectorHint,
    TestStep,
)
from webqa.tests.models import (
    ExpectationKind as K,
)
from webqa.util.redaction import REDACTED

pytestmark = pytest.mark.integration


@pytest.fixture
def session(engine_config, fixture_app):
    """A live browser plus an executor pointed at the fixture app."""
    data = TestDataProvider(seed=99, credentials={"email": "test@example.com", "password": "pw-correct"})
    with create_manager(engine_config, data.secret_values()) as manager:
        executor = ActionExecutor(
            manager,
            ActionContext(base_url=fixture_app, resolve_value=data.resolve),
        )
        yield manager, executor


def run(executor, action, **kwargs):
    return executor.execute(TestStep(action=action, **kwargs))


# -- launch ---------------------------------------------------------------


def test_browser_actually_launches(session) -> None:
    manager, _ = session
    assert manager.launch_info is not None
    expected = {
        ("playwright", "chromium"): "chromium",
        ("selenium", "chromium"): "chrome (selenium)",
        ("selenium", "firefox"): "firefox (selenium)",
    }
    browser = manager.config.browser
    assert manager.launch_info.browser_name == expected[browser.engine, browser.browser]
    assert manager.launch_info.version


# -- navigation and actions ----------------------------------------------


def test_navigate_and_snapshot(session) -> None:
    manager, executor = session
    outcome = run(executor, ActionType.NAVIGATE, target="/")
    assert outcome.ok

    page = snapshot(manager.page)
    assert page.title == "Fixture App"
    assert page.path == "/"
    roles = {e.role for e in page.elements}
    assert "button" in roles and "textbox" in roles
    assert "Fixture App" in page.visible_text
    # The snapshot must stay compact, not a DOM dump.
    assert len(page.describe()) < 4_000


def test_fill_and_click_drive_a_real_form(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    assert run(executor, ActionType.FILL, target="Email", value="test@example.com").ok
    assert run(executor, ActionType.FILL, target="Password", value="pw-correct").ok
    assert run(executor, ActionType.CLICK, target="Sign in").ok
    executor.settle(timeout_ms=2_000)

    assert "signed in" in manager.page.locator("#status").inner_text()
    # The key is evidence that a session was stored; its value is a credential
    # and is redacted at capture, so it can never reach a result or a report.
    stored = manager.read_storage()["localStorage"]
    assert "authToken" in stored
    assert stored["authToken"] == REDACTED


def test_a_missing_element_fails_with_what_was_tried(session) -> None:
    _, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    outcome = run(executor, ActionType.CLICK, target="Nonexistent Button")
    assert not outcome.ok
    assert "could not find" in outcome.error
    assert "tried:" in outcome.error
    assert executor.context.failed_selectors


def test_selector_strategy_is_recorded(session) -> None:
    _, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    outcome = executor.execute(
        TestStep(
            action=ActionType.FILL,
            target="Email",
            value="x@example.com",
            selector=SelectorHint(role="textbox", name="Email", label="Email"),
        )
    )
    assert outcome.ok
    assert "role+name" in outcome.selector_strategy


def test_filled_values_are_never_echoed(session) -> None:
    """A fill detail may describe a credential, so it reports length only."""
    _, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    outcome = run(executor, ActionType.FILL, target="Password", value="super-secret-pw")
    assert "super-secret-pw" not in outcome.detail


def test_clear_session_removes_storage(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    manager.page.evaluate("() => localStorage.setItem('authToken', 'x')")
    assert run(executor, ActionType.CLEAR_SESSION).ok
    assert manager.read_storage()["localStorage"] == {}


def test_inspect_actions_return_real_data(session) -> None:
    _, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    dom = run(executor, ActionType.INSPECT_DOM)
    assert dom.ok and dom.data.elements

    url = run(executor, ActionType.GET_CURRENT_URL)
    assert url.ok and url.data.endswith("/")

    network = run(executor, ActionType.INSPECT_NETWORK)
    assert network.ok


# -- network capture ------------------------------------------------------


def test_api_requests_are_captured_with_status(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.CLICK, target="Fetch OK")
    executor.settle(timeout_ms=2_000)

    records = [r for r in manager.network.records if r.path == "/api/ok"]
    assert records, "the fetch should have been recorded"
    assert records[0].status == 200
    assert records[0].duration_ms is not None


def test_server_errors_are_captured(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.CLICK, target="Fetch Bad")
    executor.settle(timeout_ms=2_000)

    record = next(r for r in manager.network.records if r.path == "/api/bad")
    assert record.status == 500
    assert not record.ok


def test_request_payloads_are_redacted_in_capture(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.FILL, target="Email", value="test@example.com")
    run(executor, ActionType.FILL, target="Password", value="pw-correct")
    run(executor, ActionType.CLICK, target="Sign in")
    executor.settle(timeout_ms=2_000)

    record = next(r for r in manager.network.records if r.path == "/api/login")
    assert record.request_body is not None
    assert "pw-correct" not in record.request_body
    assert "test@example.com" in record.request_body


def test_offline_mode_makes_requests_fail(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    assert run(executor, ActionType.SET_NETWORK, value="offline").ok
    run(executor, ActionType.CLICK, target="Fetch OK")
    executor.settle(timeout_ms=2_000)

    record = next(r for r in manager.network.records if r.path == "/api/ok")
    assert record.failed

    assert run(executor, ActionType.SET_NETWORK, value="online").ok


# -- console capture ------------------------------------------------------


def test_uncaught_errors_are_captured_with_a_location(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.CLICK, target="Break")
    manager.page.wait_for_timeout(300)

    errors = manager.console.errors()
    assert errors, "the thrown TypeError should have been captured"
    assert "Cannot read properties of undefined" in errors[0].text
    assert errors[0].level == "pageerror"


# -- assertions against a real page --------------------------------------


def observe(manager) -> Observation:
    page = snapshot(manager.page)
    return Observation(
        url=page.url,
        path=page.path,
        title=page.title,
        visible_text=page.visible_text,
        network=list(manager.network.records),
        console=list(manager.console.entries),
        storage=manager.read_storage(),
        element_names=[e.name for e in page.elements if e.name],
    )


def test_expectations_hold_against_a_real_successful_flow(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.FILL, target="Email", value="test@example.com")
    run(executor, ActionType.FILL, target="Password", value="pw-correct")
    run(executor, ActionType.CLICK, target="Sign in")
    executor.settle(timeout_ms=2_000)
    observation = observe(manager)

    assert evaluate(
        Expectation(kind=K.NETWORK_STATUS_RANGE, target="POST /api/login", value="2xx"),
        observation,
    ).passed
    assert evaluate(Expectation(kind=K.STORAGE_HAS, target="authToken"), observation).passed
    assert evaluate(Expectation(kind=K.TEXT_VISIBLE, target="signed in"), observation).passed
    assert evaluate(Expectation(kind=K.NO_CONSOLE_ERRORS), observation).passed


def test_expectations_fail_against_a_real_rejected_login(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    run(executor, ActionType.FILL, target="Email", value="test@example.com")
    run(executor, ActionType.FILL, target="Password", value="wrong-password")
    run(executor, ActionType.CLICK, target="Sign in")
    executor.settle(timeout_ms=2_000)
    observation = observe(manager)

    success = evaluate(
        Expectation(kind=K.NETWORK_STATUS_RANGE, target="POST /api/login", value="2xx"),
        observation,
    )
    assert not success.passed
    assert "401" in success.observed

    assert evaluate(
        Expectation(kind=K.NETWORK_STATUS, target="POST /api/login", value="401"), observation
    ).passed
    assert evaluate(
        Expectation(kind=K.TEXT_VISIBLE, target="invalid|error"), observation
    ).passed
    assert evaluate(Expectation(kind=K.STORAGE_LACKS, target="authToken"), observation).passed


def test_unknown_route_renders_a_not_found_page(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/definitely-not-a-route")
    observation = observe(manager)
    assert evaluate(
        Expectation(kind=K.TEXT_VISIBLE, target="not found|404"), observation
    ).passed


def test_response_time_budget_catches_a_slow_endpoint(session) -> None:
    manager, executor = session
    run(executor, ActionType.NAVIGATE, target="/")
    manager.page.evaluate("() => fetch('/api/slow')")
    executor.settle(timeout_ms=4_000)
    observation = observe(manager)

    result = evaluate(
        Expectation(kind=K.RESPONSE_TIME_UNDER, target="GET /api/slow", value="500"),
        observation,
    )
    assert not result.passed
    assert "budget" in result.observed
