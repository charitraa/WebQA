"""Expectation evaluation against observations."""

from __future__ import annotations

from webqa.browser.console import ConsoleEntry
from webqa.browser.network import NetworkRecord
from webqa.tests.assertions import Observation, evaluate, evaluate_all
from webqa.tests.models import Expectation
from webqa.tests.models import ExpectationKind as K


def request(method="GET", path="/api/x", status=200, failed=False, duration=None) -> NetworkRecord:
    record = NetworkRecord(method=method, url=f"http://app{path}", path=path, status=status)
    record.failed = failed
    record.resource_type = "xhr"
    if duration is not None:
        record.started_at = 0.0
        record.finished_at = duration / 1000
    return record


def check(kind, target=None, value=None, soft=False, **observation_kwargs):
    return evaluate(
        Expectation(kind=kind, target=target, value=value, soft=soft),
        Observation(**observation_kwargs),
    )


# -- url ------------------------------------------------------------------


def test_url_matches_exact_and_prefix() -> None:
    assert check(K.URL_MATCHES, "/dashboard", path="/dashboard").passed
    assert check(K.URL_MATCHES, "/posts", path="/posts/5").passed
    assert not check(K.URL_MATCHES, "/dashboard", path="/login").passed


def test_url_matches_ignores_query_and_trailing_slash() -> None:
    assert check(K.URL_MATCHES, "/reset-password", path="/reset-password?token=abc").passed
    assert check(K.URL_MATCHES, "/dashboard/", path="/dashboard").passed


def test_url_not_matches_is_the_inverse() -> None:
    assert check(K.URL_NOT_MATCHES, "/login", path="/dashboard").passed
    assert not check(K.URL_NOT_MATCHES, "/login", path="/login").passed


# -- text -----------------------------------------------------------------


def test_text_visible_supports_regex_alternatives() -> None:
    result = check(K.TEXT_VISIBLE, "error|invalid", visible_text="Invalid email or password")
    assert result.passed
    assert not check(K.TEXT_VISIBLE, "welcome", visible_text="Invalid email").passed


def test_text_not_visible_reports_what_it_found() -> None:
    result = check(K.TEXT_NOT_VISIBLE, "loading", visible_text="Still Loading your data")
    assert not result.passed
    assert "Loading" in result.observed


def test_text_checks_are_case_insensitive() -> None:
    assert check(K.TEXT_VISIBLE, "NOT FOUND", visible_text="Page not found").passed


def test_invalid_regex_falls_back_to_substring() -> None:
    assert check(K.TEXT_VISIBLE, "cost (unclosed", visible_text="cost (unclosed").passed


# -- network --------------------------------------------------------------


def test_network_status_range_matches_class() -> None:
    observation = {"network": [request("POST", "/api/auth/login", 201)]}
    assert check(K.NETWORK_STATUS_RANGE, "POST /api/auth/login", "2xx", **observation).passed
    assert not check(K.NETWORK_STATUS_RANGE, "POST /api/auth/login", "4xx", **observation).passed


def test_network_status_failure_reports_the_real_status() -> None:
    result = check(
        K.NETWORK_STATUS_RANGE,
        "POST /api/auth/forgot-password",
        "2xx",
        network=[request("POST", "/api/auth/forgot-password", 500)],
    )
    assert not result.passed
    assert "500" in result.observed


def test_a_request_that_never_happened_fails_clearly() -> None:
    result = check(K.NETWORK_STATUS_RANGE, "DELETE /api/posts/:id", "2xx", network=[])
    assert not result.passed
    assert "no request matching" in result.observed


def test_path_parameters_are_wildcards() -> None:
    assert check(
        K.NETWORK_REQUEST_MADE,
        "DELETE /api/posts/:id",
        network=[request("DELETE", "/api/posts/7")],
    ).passed


def test_method_must_match() -> None:
    assert not check(
        K.NETWORK_REQUEST_MADE,
        "PUT /api/profile",
        network=[request("PATCH", "/api/profile")],
    ).passed


def test_exact_status_code() -> None:
    observation = {"network": [request("POST", "/api/auth/login", 401)]}
    assert check(K.NETWORK_STATUS, "POST /api/auth/login", "401", **observation).passed
    assert not check(K.NETWORK_STATUS, "POST /api/auth/login", "200", **observation).passed


def test_no_failed_requests_counts_4xx_and_transport_failures() -> None:
    assert check(K.NO_FAILED_REQUESTS, network=[request(status=200)]).passed
    assert not check(K.NO_FAILED_REQUESTS, network=[request(status=404)]).passed
    assert not check(K.NO_FAILED_REQUESTS, network=[request(failed=True, status=None)]).passed


def test_response_time_budget() -> None:
    fast = check(K.RESPONSE_TIME_UNDER, "*", "3000", network=[request(duration=100)])
    assert fast.passed
    slow = check(K.RESPONSE_TIME_UNDER, "*", "3000", network=[request(duration=6000)])
    assert not slow.passed
    assert "6000" in slow.observed


def test_response_time_with_nothing_to_measure_passes() -> None:
    assert check(K.RESPONSE_TIME_UNDER, "*", "3000", network=[]).passed


# -- console --------------------------------------------------------------


def test_console_errors_are_detected() -> None:
    assert check(K.NO_CONSOLE_ERRORS, console=[ConsoleEntry(level="log", text="hi")]).passed
    result = check(
        K.NO_CONSOLE_ERRORS,
        console=[ConsoleEntry(level="pageerror", text="TypeError: undefined")],
    )
    assert not result.passed
    assert "TypeError" in result.observed


# -- storage --------------------------------------------------------------


def test_storage_presence_and_absence() -> None:
    storage = {"localStorage": {"authToken": "x"}, "sessionStorage": {}}
    assert check(K.STORAGE_HAS, "authToken", storage=storage).passed
    assert not check(K.STORAGE_LACKS, "authToken", storage=storage).passed
    assert check(K.STORAGE_LACKS, "refreshToken", storage=storage).passed


# -- elements -------------------------------------------------------------


def test_element_visible_matches_accessible_names() -> None:
    assert check(K.ELEMENT_VISIBLE, "Sign in", element_names=["Sign in", "Email"]).passed
    assert check(K.ELEMENT_ABSENT, "Delete", element_names=["Sign in"]).passed


# -- general --------------------------------------------------------------


def test_soft_expectations_do_not_count_against_a_test() -> None:
    result = check(K.NO_CONSOLE_ERRORS, soft=True, console=[ConsoleEntry("error", "boom")])
    assert not result.passed
    assert not result.counts_against


def test_every_expectation_kind_has_a_checker() -> None:
    """A missing checker must fail loudly, never silently pass."""
    observation = Observation()
    for kind in K:
        result = evaluate(Expectation(kind=kind, target="x", value="1"), observation)
        assert "no checker implemented" not in result.observed, kind


def test_evaluate_all_preserves_order() -> None:
    results = evaluate_all(
        [
            Expectation(kind=K.URL_MATCHES, target="/a"),
            Expectation(kind=K.NO_CONSOLE_ERRORS),
        ],
        Observation(path="/a"),
    )
    assert [r.kind for r in results] == ["url_matches", "no_console_errors"]


def test_a_signed_out_401_is_not_a_console_error() -> None:
    """The status echo is ignored; a real error beside it is not."""
    echo = "Failed to load resource: the server responded with a status of {} ()"
    check = Expectation(kind=K.NO_CONSOLE_ERRORS)

    def passes(text: str) -> bool:
        entry = ConsoleEntry(level="error", text=text)
        return evaluate(check, Observation(console=[entry])).passed

    assert passes(echo.format(401))
    assert not passes(echo.format(500))
    assert not passes("TypeError: boom")
