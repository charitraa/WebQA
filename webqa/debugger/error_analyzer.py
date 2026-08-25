"""Turning a failed result into signals.

This stage is mechanical. It reads a :class:`~webqa.tests.results.TestResult`
and states what went wrong in structured form -- a 500 on this request, an
element that was not there, a request that never left the browser. It draws no
conclusions; :mod:`webqa.debugger.root_cause` does that.

Signals come from three places, all of them observations:

* expectations that failed, with the subject the expectation named;
* steps that could not be performed;
* console errors and failing requests that were recorded during the test, even
  when no expectation asked about them -- a crash on the page is evidence
  whether or not the test was looking for one.
"""

from __future__ import annotations

from webqa.browser.network import paths_match
from webqa.debugger.models import FailureSignal, SignalKind
from webqa.tests.models import ExpectationKind
from webqa.util.logging import get_logger

log = get_logger("debugger.error_analyzer")

#: Which signal each expectation kind produces when it fails.
_EXPECTATION_SIGNALS: dict[str, SignalKind] = {
    ExpectationKind.URL_MATCHES.value: SignalKind.WRONG_LOCATION,
    ExpectationKind.URL_NOT_MATCHES.value: SignalKind.WRONG_LOCATION,
    ExpectationKind.TEXT_VISIBLE.value: SignalKind.TEXT_MISSING,
    ExpectationKind.TEXT_NOT_VISIBLE.value: SignalKind.TEXT_UNEXPECTED,
    ExpectationKind.ELEMENT_VISIBLE.value: SignalKind.ELEMENT_MISSING,
    ExpectationKind.ELEMENT_ABSENT.value: SignalKind.ELEMENT_UNEXPECTED,
    ExpectationKind.STORAGE_HAS.value: SignalKind.STORAGE_MISSING,
    ExpectationKind.STORAGE_LACKS.value: SignalKind.STORAGE_UNEXPECTED,
    ExpectationKind.RESPONSE_TIME_UNDER.value: SignalKind.SLOW_RESPONSE,
    ExpectationKind.NO_CONSOLE_ERRORS.value: SignalKind.CONSOLE_ERROR,
}

#: Most explanatory first. A page that threw explains a missing button better
#: than the missing button explains itself.
_PRIORITY = [
    SignalKind.UNCAUGHT_EXCEPTION,
    SignalKind.HTTP_ERROR,
    SignalKind.UNEXPECTED_SUCCESS,
    SignalKind.REQUEST_FAILED,
    SignalKind.REQUEST_MISSING,
    SignalKind.CONSOLE_ERROR,
    SignalKind.ELEMENT_NOT_FOUND,
    SignalKind.ELEMENT_MISSING,
    SignalKind.ELEMENT_UNEXPECTED,
    SignalKind.WRONG_LOCATION,
    SignalKind.TEXT_MISSING,
    SignalKind.TEXT_UNEXPECTED,
    SignalKind.STORAGE_MISSING,
    SignalKind.STORAGE_UNEXPECTED,
    SignalKind.SLOW_RESPONSE,
    SignalKind.STEP_FAILED,
    SignalKind.OTHER,
]


def analyse(result) -> list[FailureSignal]:
    """Every signal in *result*, most explanatory first."""
    signals: list[FailureSignal] = []
    signals += _from_steps(result)
    signals += _from_expectations(result)
    signals += _from_console(result)
    signals += _from_network(result)
    return _rank(_deduplicate(signals))


# -- sources of signals ---------------------------------------------------


def _from_steps(result) -> list[FailureSignal]:
    signals = []
    for step in result.failed_steps():
        error = step.error or "the step did not complete"
        missing = "could not find" in error
        signals.append(
            FailureSignal(
                kind=SignalKind.ELEMENT_NOT_FOUND if missing else SignalKind.STEP_FAILED,
                summary=(
                    f"step {step.index} ({step.action}) could not be performed"
                    if not missing
                    else f"the element for step {step.index} was not on the page"
                ),
                observed=error,
                expected=step.description or step.action,
                target=_step_target(step),
                step_index=step.index,
                origin="step",
            )
        )
    return signals


def _from_expectations(result) -> list[FailureSignal]:
    signals = []
    for expectation in result.failed_expectations():
        if expectation.kind in _NETWORK_KINDS:
            signal = _network_signal(result, expectation)
            signal.origin = "expectation"
            signal.expectation_kind = expectation.kind
            signals.append(signal)
            continue
        kind = _EXPECTATION_SIGNALS.get(expectation.kind, SignalKind.OTHER)
        if kind is SignalKind.CONSOLE_ERROR and _has_uncaught_exception(result):
            kind = SignalKind.UNCAUGHT_EXCEPTION
        signals.append(
            FailureSignal(
                kind=kind,
                summary=expectation.description,
                observed=expectation.observed,
                expected=expectation.expected,
                target=expectation.target,
                origin="expectation",
                expectation_kind=expectation.kind,
            )
        )
    return signals


def _from_console(result) -> list[FailureSignal]:
    """Console errors are evidence whether or not a test asked about them."""
    signals = []
    for entry in result.console_errors():
        signals.append(
            FailureSignal(
                kind=(
                    SignalKind.UNCAUGHT_EXCEPTION
                    if entry.level == "pageerror"
                    else SignalKind.CONSOLE_ERROR
                ),
                summary=f"the page logged {entry.level}: {entry.text[:120]}",
                observed=entry.text,
                frame=entry.location,
                stack=entry.stack,
            )
        )
    return signals


def _from_network(result) -> list[FailureSignal]:
    signals = []
    for record in result.failed_requests():
        if record.failed:
            signals.append(
                FailureSignal(
                    kind=SignalKind.REQUEST_FAILED,
                    summary=f"{record.method} {record.path} never completed",
                    observed=record.describe(),
                    method=record.method,
                    path=record.path,
                )
            )
        else:
            signals.append(
                FailureSignal(
                    kind=SignalKind.HTTP_ERROR,
                    summary=f"{record.method} {record.path} returned {record.status}",
                    observed=record.describe(),
                    method=record.method,
                    path=record.path,
                    status=record.status,
                )
            )
    return signals


# -- network expectations -------------------------------------------------

_NETWORK_KINDS = {
    ExpectationKind.NETWORK_STATUS.value,
    ExpectationKind.NETWORK_STATUS_RANGE.value,
    ExpectationKind.NETWORK_REQUEST_MADE.value,
    ExpectationKind.NO_FAILED_REQUESTS.value,
}


def _network_signal(result, expectation) -> FailureSignal:
    """Classify a failed network expectation against what was recorded.

    The same expectation fails for three different reasons -- the request was
    refused, the request was never sent, or it succeeded when it should not
    have -- and they have nothing to do with each other, so they are separated
    here rather than lumped together as "network failure".
    """
    method, path = _split_signature(expectation.target)
    matches = [
        record
        for record in result.network
        if (method == "ANY" or record.method.upper() == method)
        and (path is None or paths_match(record.path, path))
    ]

    if expectation.kind == ExpectationKind.NO_FAILED_REQUESTS.value:
        failing = result.failed_requests()
        first = failing[0] if failing else None
        return FailureSignal(
            kind=SignalKind.HTTP_ERROR if first else SignalKind.OTHER,
            summary=expectation.description,
            observed=expectation.observed,
            expected=expectation.expected,
            method=first.method if first else None,
            path=first.path if first else None,
            status=first.status if first else None,
        )

    if not matches:
        return FailureSignal(
            kind=SignalKind.REQUEST_MISSING,
            summary=f"{expectation.target or 'the expected request'} was never sent",
            observed=expectation.observed or "no matching request was recorded",
            expected=expectation.expected,
            method=None if method == "ANY" else method,
            path=path,
            target=expectation.target,
        )

    record = matches[-1]
    if record.failed:
        kind = SignalKind.REQUEST_FAILED
        summary = f"{record.method} {record.path} never completed"
    elif record.status is not None and record.status >= 400:
        kind = SignalKind.HTTP_ERROR
        summary = f"{record.method} {record.path} returned {record.status}"
    elif _wanted_rejection(expectation):
        # A 200 is the failure: the request should have been refused.
        kind = SignalKind.UNEXPECTED_SUCCESS
        summary = (
            f"{record.method} {record.path} returned {record.status} "
            f"where {expectation.value or 'a rejection'} was required"
        )
    else:
        kind = SignalKind.OTHER
        summary = expectation.description

    return FailureSignal(
        kind=kind,
        summary=summary,
        observed=expectation.observed or record.describe(),
        expected=expectation.expected,
        method=record.method,
        path=record.path,
        status=record.status,
        target=expectation.target,
    )


def _wanted_rejection(expectation) -> bool:
    """Whether the expectation asked for an error status."""
    wanted = (expectation.value or "").strip().lower()
    if not wanted:
        return False
    if wanted.endswith("xx"):
        return wanted[0] in {"4", "5"}
    return wanted.isdigit() and int(wanted) >= 400


def _split_signature(target: str | None) -> tuple[str, str | None]:
    if not target:
        return "ANY", None
    parts = target.strip().split(None, 1)
    if len(parts) == 2 and parts[0].isalpha() and parts[0].isupper():
        return parts[0].upper(), parts[1]
    return "ANY", target.strip()


# -- shaping --------------------------------------------------------------


def _has_uncaught_exception(result) -> bool:
    return any(entry.level == "pageerror" for entry in result.console)


def _step_target(step) -> str | None:
    """Recover the element a step was after, from its own description."""
    error = step.error or ""
    if "could not find" in error:
        quoted = error.split("could not find", 1)[1].strip()
        if quoted.startswith(("'", '"')):
            closing = quoted.find(quoted[0], 1)
            if closing > 0:
                return quoted[1:closing]
    return None


def _deduplicate(signals: list[FailureSignal]) -> list[FailureSignal]:
    """Collapse signals describing the same observation."""
    seen: set[tuple] = set()
    unique: list[FailureSignal] = []
    for signal in signals:
        key = (
            signal.kind,
            signal.method,
            signal.path,
            signal.status,
            signal.target,
            signal.frame,
            signal.observed[:120],
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(signal)
    return unique


#: A step that could not run is why nothing after it happened, so it outranks
#: everything. Then the expectations that decided the verdict. Anything merely
#: recorded during the test comes last: it is evidence, not the reason.
_ORIGIN_RANK = {"step": 0, "expectation": 1, "recorded": 2}


def _rank(signals: list[FailureSignal]) -> list[FailureSignal]:
    return sorted(
        signals,
        key=lambda s: (_ORIGIN_RANK.get(s.origin, 2), _PRIORITY.index(s.kind)),
    )
