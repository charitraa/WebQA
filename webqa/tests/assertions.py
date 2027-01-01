"""Expectation evaluation.

Assertions are checked deterministically against observations captured from the
browser. No model judges whether a test passed. Every result records what was
actually observed, so a failure explains itself.
"""

from __future__ import annotations

import re

from webqa.browser.network import find_matching
from webqa.browser.observer import Observation
from webqa.tests.models import Expectation, ExpectationKind
from webqa.tests.results import ExpectationResult, Verdict

#: Console levels that count as an application error.
ERROR_LEVELS = {"error", "pageerror"}

#: Re-exported: an observation is produced by the browser layer and judged
#: here, so it is importable from either side of that boundary.
__all__ = ["Observation", "evaluate", "evaluate_all"]


def evaluate(expectation: Expectation, observation: Observation) -> ExpectationResult:
    """Check one expectation. Unknown kinds fail loudly rather than passing."""
    checker = _CHECKERS.get(expectation.kind)
    if checker is None:
        return ExpectationResult(
            kind=expectation.kind.value,
            description=expectation.describe(),
            passed=False,
            soft=expectation.soft,
            observed=f"no checker implemented for '{expectation.kind.value}'",
            expected=expectation.describe(),
            target=expectation.target,
            value=expectation.value,
        )
    passed, observed = checker(expectation, observation)
    return ExpectationResult(
        kind=expectation.kind.value,
        description=expectation.describe(),
        passed=passed,
        soft=expectation.soft,
        observed=observed,
        expected=_expected_text(expectation),
        target=expectation.target,
        value=expectation.value,
    )


def evaluate_all(
    expectations: list[Expectation], observation: Observation
) -> list[ExpectationResult]:
    return [evaluate(e, observation) for e in expectations]


# -- individual checks ----------------------------------------------------


def _check_url_matches(expectation, observation) -> tuple[bool, str]:
    target = expectation.target or ""
    return _url_contains(target, observation), f"url is {observation.path or observation.url}"


def _check_url_not_matches(expectation, observation) -> tuple[bool, str]:
    target = expectation.target or ""
    matched = _url_contains(target, observation)
    return not matched, f"url is {observation.path or observation.url}"


def _url_contains(target: str, observation: Observation) -> bool:
    """A path matches when it is the current path or a prefix segment of it."""
    if not target:
        return False
    path = observation.path or observation.url
    if not path:
        return False
    normalised = path.split("?", 1)[0].rstrip("/") or "/"
    wanted = target.split("?", 1)[0].rstrip("/") or "/"
    if normalised == wanted:
        return True
    if wanted != "/" and normalised.startswith(wanted + "/"):
        return True
    try:
        return bool(re.search(wanted, path, re.IGNORECASE))
    except re.error:
        return False


def _check_text_visible(expectation, observation) -> tuple[bool, str]:
    found = _text_present(expectation.target or "", observation)
    return found, "found in visible text" if found else "not present in visible text"


def _check_text_not_visible(expectation, observation) -> tuple[bool, str]:
    found = _text_present(expectation.target or "", observation)
    if not found:
        return True, "not present in visible text"
    return False, f"found: {_first_match(expectation.target or '', observation)!r}"


def _text_present(pattern: str, observation: Observation) -> bool:
    haystack = observation.visible_text or ""
    if not pattern or not haystack:
        return False
    try:
        return bool(re.search(pattern, haystack, re.IGNORECASE))
    except re.error:
        return pattern.lower() in haystack.lower()


def _first_match(pattern: str, observation: Observation) -> str:
    try:
        match = re.search(pattern, observation.visible_text or "", re.IGNORECASE)
    except re.error:
        return pattern
    if match is None:
        return pattern
    start = max(match.start() - 30, 0)
    return (observation.visible_text or "")[start : match.end() + 30].replace("\n", " ")


def _check_element_visible(expectation, observation) -> tuple[bool, str]:
    target = (expectation.target or "").lower()
    names = [n.lower() for n in observation.element_names]
    found = any(target in name for name in names if name)
    if found:
        return True, f"element named like {expectation.target!r} is present"
    # An element may render as plain text rather than an interactive control.
    if _text_present(re.escape(expectation.target or ""), observation):
        return True, "present in visible text"
    return False, f"no element or text matching {expectation.target!r}"


def _check_element_absent(expectation, observation) -> tuple[bool, str]:
    visible, detail = _check_element_visible(expectation, observation)
    return not visible, detail if visible else f"{expectation.target!r} is absent"


def _check_network_status(expectation, observation) -> tuple[bool, str]:
    method, path = _split_signature(expectation.target)
    matches = find_matching(observation.network, method, path)
    if not matches:
        return False, f"no request matching {method} {path} was made"
    wanted = (expectation.value or "").strip()
    statuses = [m.status for m in matches]
    for record in matches:
        if record.status is not None and str(record.status) == wanted:
            return True, record.describe()
    return False, f"observed {statuses}, expected {wanted}"


def _check_network_status_range(expectation, observation) -> tuple[bool, str]:
    method, path = _split_signature(expectation.target)
    matches = find_matching(observation.network, method, path)
    if not matches:
        return False, f"no request matching {method} {path} was made"
    wanted = (expectation.value or "2xx").strip().lower()
    for record in matches:
        if record.failed:
            continue
        if record.status is not None and _in_range(record.status, wanted):
            return True, record.describe()
    return False, "; ".join(r.describe() for r in matches[:3])


def _check_network_request_made(expectation, observation) -> tuple[bool, str]:
    method, path = _split_signature(expectation.target)
    matches = find_matching(observation.network, method, path)
    if matches:
        return True, matches[0].describe()
    return False, f"no request matching {method} {path} was made"


#: Chrome logs every 401 it receives. Asking "who am I?" while signed out is
#: meant to be answered that way, and requests have expectations of their own.
_ECHOED_401 = re.compile(r"^Failed to load resource: .*status of 401\b")


def _check_no_console_errors(expectation, observation) -> tuple[bool, str]:
    errors = [
        e
        for e in observation.console
        if e.level in ERROR_LEVELS and not _ECHOED_401.search(e.text)
    ]
    if not errors:
        return True, "no console errors"
    return False, "; ".join(e.text[:120] for e in errors[:3])


def _check_no_failed_requests(expectation, observation) -> tuple[bool, str]:
    failures = [
        r
        for r in observation.network
        if not r.blocked
        and (
            (r.failed and "ABORTED" not in (r.failure_text or ""))
            or (r.status is not None and r.status >= 400)
        )
    ]
    # Leaving a page cancels what it was still loading. That is not a failure.
    if not failures:
        return True, "no failed requests"
    return False, "; ".join(r.describe() for r in failures[:3])


def _check_controls_work(expectation, observation) -> tuple[bool, str]:
    used = [i for i in observation.interactions if i.verdict is not Verdict.NOT_TESTED]
    broken = [i for i in used if i.verdict is Verdict.BROKEN]
    if not used:
        return False, "no control on the page could be used"
    if not broken:
        return True, f"{len(used)} control(s) used, none broken"
    shown = "; ".join(f"{i.control}: {i.detail}" for i in broken[:5])
    return False, f"{len(broken)} of {len(used)} broken: {shown}"


def _check_storage_has(expectation, observation) -> tuple[bool, str]:
    key = expectation.target or ""
    keys = observation.storage_keys()
    if key in keys:
        return True, f"'{key}' is present"
    return False, f"storage keys are {sorted(keys) or 'empty'}"


def _check_storage_lacks(expectation, observation) -> tuple[bool, str]:
    key = expectation.target or ""
    keys = observation.storage_keys()
    if key not in keys:
        return True, f"'{key}' is absent"
    return False, f"'{key}' is present"


def _check_response_time_under(expectation, observation) -> tuple[bool, str]:
    try:
        budget = float(expectation.value or 0)
    except ValueError:
        return False, f"invalid budget {expectation.value!r}"

    target = expectation.target or "*"
    if target == "*":
        candidates = [r for r in observation.network if r.is_api]
    else:
        method, path = _split_signature(target)
        candidates = find_matching(observation.network, method, path)

    timed = [r for r in candidates if r.duration_ms is not None]
    if not timed:
        return True, "no timed requests to measure"
    slowest = max(timed, key=lambda r: r.duration_ms or 0)
    if (slowest.duration_ms or 0) <= budget:
        return True, f"slowest was {slowest.signature} at {slowest.duration_ms}ms"
    return False, f"{slowest.signature} took {slowest.duration_ms}ms (budget {budget:.0f}ms)"


_CHECKERS = {
    ExpectationKind.URL_MATCHES: _check_url_matches,
    ExpectationKind.URL_NOT_MATCHES: _check_url_not_matches,
    ExpectationKind.TEXT_VISIBLE: _check_text_visible,
    ExpectationKind.TEXT_NOT_VISIBLE: _check_text_not_visible,
    ExpectationKind.ELEMENT_VISIBLE: _check_element_visible,
    ExpectationKind.ELEMENT_ABSENT: _check_element_absent,
    ExpectationKind.NETWORK_STATUS: _check_network_status,
    ExpectationKind.NETWORK_STATUS_RANGE: _check_network_status_range,
    ExpectationKind.NETWORK_REQUEST_MADE: _check_network_request_made,
    ExpectationKind.NO_CONSOLE_ERRORS: _check_no_console_errors,
    ExpectationKind.NO_FAILED_REQUESTS: _check_no_failed_requests,
    ExpectationKind.CONTROLS_WORK: _check_controls_work,
    ExpectationKind.STORAGE_HAS: _check_storage_has,
    ExpectationKind.STORAGE_LACKS: _check_storage_lacks,
    ExpectationKind.RESPONSE_TIME_UNDER: _check_response_time_under,
}


def _split_signature(target: str | None) -> tuple[str, str]:
    """``POST /api/x`` -> ``("POST", "/api/x")``; a bare path means any method."""
    if not target:
        return "ANY", "/"
    parts = target.strip().split(None, 1)
    if len(parts) == 2 and parts[0].isalpha() and parts[0].isupper():
        return parts[0], parts[1]
    return "ANY", target.strip()


def _in_range(status: int, wanted: str) -> bool:
    if wanted.endswith("xx") and len(wanted) == 3 and wanted[0].isdigit():
        return status // 100 == int(wanted[0])
    if wanted.isdigit():
        return status == int(wanted)
    return False


def _expected_text(expectation: Expectation) -> str:
    parts = [expectation.kind.value]
    if expectation.target:
        parts.append(expectation.target)
    if expectation.value:
        parts.append(f"= {expectation.value}")
    return " ".join(parts)
