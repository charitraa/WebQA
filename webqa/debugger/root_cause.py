"""From signals to causes.

Each rule here answers one question: given this observation, what in the
source explains it? A rule may only conclude what its evidence supports, so
every rule either returns a cause carrying the facts it used, or returns
nothing and lets the analysis report `unknown`.

The confidence ladder is applied consistently:

* **Confirmed** — the browser observed it *and* the source says the same
  thing. A stack frame named a file and the line at that file does what the
  error describes; a 405 was returned and the analysis shows the path
  implemented for a different method.
* **Likely** — an observation plus one inferential step, such as reading a
  handler's body with a text pattern rather than a parser.
* **Possible** — a lead consistent with what was seen, not established.
* **Unknown** — no rule reached a conclusion.

The dependency graph is what makes several of these possible: from a failed
request it walks back to the API client, the handler and the element that
should have triggered it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from webqa.analyzer.models import (
    ApiCall,
    ApiEndpoint,
    Confidence,
    InteractiveElement,
    ProjectAnalysis,
    SourceRef,
)
from webqa.browser.network import paths_match
from webqa.debugger.error_analyzer import analyse as analyse_signals
from webqa.debugger.models import FailureAnalysis, FailureSignal, RootCause, SignalKind
from webqa.debugger.source_mapper import SourceMapper
from webqa.tests.models import ExpectationKind
from webqa.util.logging import get_logger

log = get_logger("debugger.root_cause")

#: How many signals are explained. Beyond this the rest are noise from the
#: same underlying break.
MAX_CAUSES = 4

#: Lines of a backend handler read when looking for the fields it consumes.
HANDLER_REGION_LINES = 40


@dataclass
class Investigation:
    """Everything a rule may look at."""

    result: object
    signal: FailureSignal
    analysis: ProjectAnalysis | None
    mapper: SourceMapper
    #: The observation, when one is available: it carries request bodies,
    #: which the summarised result does not.
    observation: object | None = None

    @property
    def final_path(self) -> str:
        url = getattr(self.result, "final_url", "") or ""
        try:
            return urlsplit(url).path or ""
        except ValueError:
            return ""

    def record_for(self, method: str | None, path: str | None):
        """The recorded exchange a signal refers to, with its bodies."""
        records = list(getattr(self.observation, "network", []) or [])
        if not records or not path:
            return None
        matches = [
            record
            for record in records
            if (not method or record.method.upper() == method.upper())
            and paths_match(record.path, path)
        ]
        return matches[-1] if matches else None

    def exception_signal(self) -> FailureSignal | None:
        """An uncaught exception recorded during the same test, if any."""
        for entry in getattr(self.result, "console", []):
            if entry.level == "pageerror":
                return FailureSignal(
                    kind=SignalKind.UNCAUGHT_EXCEPTION,
                    summary=entry.text,
                    observed=entry.text,
                    frame=entry.location,
                    stack=entry.stack,
                )
        return None


class RootCauseAnalyzer:
    """Explains a failed test using its evidence and the project's source."""

    def __init__(
        self,
        project_root: Path,
        analysis: ProjectAnalysis | None = None,
        mapper: SourceMapper | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self.analysis = analysis
        self.mapper = mapper or SourceMapper(self.project_root, analysis)

    def analyse(self, result, observation=None) -> FailureAnalysis:
        """Investigate one result. Passing results are analysed as empty."""
        signals = analyse_signals(result)
        analysis = FailureAnalysis(
            test_id=getattr(result, "test_id", ""),
            signals=signals,
            analysis_available=self.analysis is not None,
        )
        if not signals:
            return analysis

        causes: list[RootCause] = []
        seen: set[tuple[str, str]] = set()
        for signal in signals[:MAX_CAUSES]:
            investigation = Investigation(
                result=result,
                signal=signal,
                analysis=self.analysis,
                mapper=self.mapper,
                observation=observation,
            )
            cause = self._explain(investigation)
            key = (cause.category, cause.summary)
            if key in seen:
                continue
            seen.add(key)
            causes.append(cause)

        analysis.causes = causes
        return analysis

    def _explain(self, investigation: Investigation) -> RootCause:
        for rule in _RULES:
            try:
                cause = rule(investigation)
            except Exception as exc:  # noqa: BLE001 - a broken rule is not a crash
                log.debug("rule %s failed: %s", getattr(rule, "__name__", rule), exc)
                continue
            if cause is not None:
                cause.signal_kind = investigation.signal.kind
                cause.signal_origin = investigation.signal.origin
                return cause
        return _unknown(investigation)


# -- rules ----------------------------------------------------------------


def _rule_uncaught_exception(inv: Investigation) -> RootCause | None:
    """An exception in the page: the browser names the file, we read the line."""
    signal = inv.signal
    if signal.kind is not SignalKind.UNCAUGHT_EXCEPTION:
        return None

    # An expectation-derived signal ("no console errors") knows that something
    # threw but not where. The recorded exception carries the stack, so the
    # location comes from there rather than being left unresolved.
    recorded = inv.exception_signal()
    stack = signal.stack or (recorded.stack if recorded else None)
    location = signal.frame or (recorded.frame if recorded else None)
    if recorded is not None and len(signal.observed) > len(recorded.observed):
        signal = signal.model_copy(update={"observed": recorded.observed})

    frame = inv.mapper.first_project_frame(stack)
    if frame is None and location:
        candidate = inv.mapper.map_frame(location)
        frame = candidate if candidate.is_project else None

    if frame is None:
        return RootCause(
            category="client_exception",
            summary=f"the page threw: {signal.observed[:120]}",
            confidence=Confidence.POSSIBLE,
            explanation=[
                f"Observed: an uncaught exception — {signal.observed[:200]}",
                "No frame in the stack resolved to a file in this project, so the "
                "responsible source could not be located.",
            ],
            evidence=[signal.observed[:300]],
        )

    location = f"{frame.file}:{frame.line}"
    explanation = [
        f"Observed: an uncaught exception — {signal.observed[:200]}",
        f"The browser placed it at {location}"
        + (" (via source map)" if frame.via_source_map else "."),
    ]
    if frame.line_text:
        explanation.append(f"That line reads: {frame.line_text}")
    if frame.symbol:
        explanation.append(f"It sits in {frame.symbol}.")

    return RootCause(
        category="client_exception",
        summary=f"{location} threw: {signal.observed[:100]}",
        confidence=Confidence.CONFIRMED,
        explanation=explanation,
        sources=[frame.to_source_ref()],
        evidence=[signal.observed[:300]],
    )


def _rule_method_not_implemented(inv: Investigation) -> RootCause | None:
    """A 405: the path exists, the verb does not."""
    signal = inv.signal
    if signal.kind is not SignalKind.HTTP_ERROR or signal.status != 405:
        return None
    if inv.analysis is None or not signal.path:
        return None

    same_path = _endpoints_for_path(inv.analysis, signal.path)
    if not same_path:
        return None

    implemented = sorted({endpoint.method.upper() for endpoint in same_path})
    if signal.method and signal.method.upper() in implemented:
        return None

    call = _api_call_for(inv.analysis, signal.method, signal.path)
    sources = [endpoint.source for endpoint in same_path]
    if call is not None:
        sources.insert(0, call.source)

    return RootCause(
        category="method_not_implemented",
        summary=(
            f"the server implements {', '.join(implemented)} for {signal.path}, "
            f"not {signal.method}"
        ),
        confidence=Confidence.CONFIRMED,
        explanation=[
            f"Observed: {signal.method} {signal.path} returned 405.",
            f"Source: {signal.path} is implemented for {', '.join(implemented)} "
            f"in {same_path[0].source.file}.",
            (
                f"The client sends {signal.method} from {call.source}."
                if call is not None
                else "No client call for this method was found in the analysis."
            ),
        ],
        sources=sources,
        evidence=[signal.observed],
    )


def _rule_missing_auth_check(inv: Investigation) -> RootCause | None:
    """A request that should have been refused was served."""
    signal = inv.signal
    if signal.kind is not SignalKind.UNEXPECTED_SUCCESS:
        return None

    endpoint = _endpoint_for(inv.analysis, signal.method, signal.path)
    observed = (
        f"Observed: {signal.method} {signal.path} returned {signal.status} "
        "for a browser with no session."
    )
    if endpoint is None:
        return RootCause(
            category="missing_auth_check",
            summary=f"{signal.method} {signal.path} served an unauthenticated request",
            confidence=Confidence.LIKELY,
            explanation=[
                observed,
                "The endpoint was not found in the analysis, so the handler could "
                "not be inspected.",
            ],
            evidence=[signal.observed],
        )

    guarded = _guarded_siblings(inv.analysis, endpoint)
    explanation = [
        observed,
        f"Source: the handler at {endpoint.source} records no authentication "
        "requirement.",
    ]
    if guarded:
        explanation.append(
            "Other endpoints in the same file are guarded — "
            + ", ".join(f"{e.method} {e.path} ({e.auth_evidence})" for e in guarded[:2])
            + "."
        )
    return RootCause(
        category="missing_auth_check",
        summary=f"{signal.method} {signal.path} has no authentication check",
        # The browser proved the endpoint answers without a session; the source
        # shows nothing enforcing one.
        confidence=Confidence.CONFIRMED,
        explanation=explanation,
        sources=[endpoint.source],
        evidence=[signal.observed],
    )


def _rule_unguarded_route(inv: Investigation) -> RootCause | None:
    """A page that should have refused the visitor rendered for them anyway."""
    signal = inv.signal
    if signal.kind is not SignalKind.WRONG_LOCATION or inv.analysis is None:
        return None
    # "should not be at this URL" is the authorization case; "should be at this
    # URL" means the app went somewhere unexpected, which is a different rule.
    if signal.expectation_kind != ExpectationKind.URL_NOT_MATCHES.value:
        return None

    path = inv.final_path
    forbidden = (signal.target or "").strip()
    if not path or not forbidden:
        return None
    if forbidden.strip("/") not in path.strip("/"):
        return None

    route = inv.analysis.route_by_path(path) or inv.analysis.route_by_path(forbidden)
    if route is None:
        return RootCause(
            category="unguarded_route",
            summary=f"{path} was served to a browser with no session",
            confidence=Confidence.LIKELY,
            explanation=[
                f"Observed: the browser reached {path} while signed out.",
                "No route matching it was found in the analysis, so the guard "
                "could not be inspected.",
            ],
            evidence=[signal.observed],
        )
    if route.is_protected:
        return RootCause(
            category="guard_ineffective",
            summary=f"the guard on {route.path} did not stop an anonymous visitor",
            confidence=Confidence.LIKELY,
            explanation=[
                f"Observed: the browser reached {path} while signed out.",
                f"Source: the route at {route.source} is declared protected "
                f"({route.protection_evidence or 'guard detected'}), so the guard "
                "ran and let the visit through.",
            ],
            sources=[route.source],
            evidence=[signal.observed],
        )

    return RootCause(
        category="unguarded_route",
        summary=f"{route.path} renders without a route guard",
        confidence=Confidence.CONFIRMED,
        explanation=[
            f"Observed: the browser reached {path} while signed out, and stayed.",
            f"Source: the route is declared at {route.source} with no guard — "
            "the analyzer found no wrapper component and no redirect for an "
            "unauthenticated session.",
        ],
        sources=[route.source],
        evidence=[signal.observed],
    )


def _rule_contract_mismatch(inv: Investigation) -> RootCause | None:
    """A rejected request whose body does not match what the handler reads."""
    signal = inv.signal
    if signal.kind is not SignalKind.HTTP_ERROR or not signal.path:
        return None
    if signal.status is None or signal.status < 400 or signal.status == 405:
        return None

    call = _api_call_for(inv.analysis, signal.method, signal.path)
    endpoint = _endpoint_for(inv.analysis, signal.method, signal.path)
    record = inv.record_for(signal.method, signal.path)

    sent = _fields_sent(record, call)
    read = _fields_read(inv.mapper, endpoint)
    sources = [
        ref
        for ref in (
            call.source if call is not None else None,
            endpoint.source if endpoint is not None else None,
        )
        if ref is not None
    ]

    if sent and read and not (sent & read):
        return RootCause(
            category="contract_mismatch",
            summary=(
                f"the request body does not match the handler: client sends "
                f"{_names(sent)}, the handler reads {_names(read)}"
            ),
            # The fields sent are observed; the fields read come from a text
            # scan of the handler, which is one inference short of proof.
            confidence=Confidence.LIKELY,
            explanation=[
                f"Observed: {signal.method} {signal.path} returned {signal.status}.",
                f"Observed: the request body carried {_names(sent)}.",
                f"Source: the handler at {endpoint.source} reads {_names(read)}.",
                "No field the client sends is one the handler reads.",
            ],
            sources=sources,
            evidence=[signal.observed, *_body_evidence(record)],
        )

    if endpoint is not None and signal.status >= 500:
        return RootCause(
            category="server_error",
            summary=f"the handler for {signal.path} failed on this request",
            confidence=Confidence.POSSIBLE,
            explanation=[
                f"Observed: {signal.method} {signal.path} returned {signal.status}.",
                f"Source: the handler is at {endpoint.source}.",
                (
                    f"Observed: the request body carried {_names(sent)}."
                    if sent
                    else "The request body was not recorded, so the input cannot be quoted."
                ),
                "What the handler did with it could not be determined from source.",
            ],
            sources=sources,
            evidence=[signal.observed, *_body_evidence(record)],
        )

    if signal.status < 500 and (call is not None or endpoint is not None):
        return RootCause(
            category="request_rejected",
            summary=f"{signal.path} rejected the request with {signal.status}",
            confidence=Confidence.POSSIBLE,
            explanation=[
                f"Observed: {signal.method} {signal.path} returned {signal.status}.",
                (
                    f"Observed: the response said {_response_snippet(record)}."
                    if _response_snippet(record)
                    else "The response body was not recorded."
                ),
                f"Source: the client call is at {call.source}." if call else "",
            ],
            sources=sources,
            evidence=[signal.observed, *_body_evidence(record)],
        )
    return None


def _rule_request_never_sent(inv: Investigation) -> RootCause | None:
    """The interaction happened but nothing left the browser."""
    signal = inv.signal
    if signal.kind is not SignalKind.REQUEST_MISSING:
        return None

    call = _api_call_for(inv.analysis, signal.method, signal.path)
    exception = inv.exception_signal()
    frame = inv.mapper.first_project_frame(exception.stack) if exception else None

    if call is None:
        return RootCause(
            category="missing_request",
            summary=f"{signal.target or 'the expected request'} was never sent",
            confidence=Confidence.POSSIBLE,
            explanation=[
                f"Observed: no {signal.target or 'matching'} request was recorded "
                "during the test.",
                "No client call matching it was found in the analysis, so the test's "
                "assumption that one exists is itself unverified.",
            ],
            evidence=[signal.observed],
        )

    handler = _handler_for_call(inv.analysis, call)
    explanation = [
        f"Observed: no {signal.target or 'matching'} request was recorded, "
        "although the step that should trigger it ran.",
        f"Source: the call is made from {call.source}"
        + (
            f", reached through {handler.label} in {handler.source.file}."
            if handler is not None and handler.source is not None
            else "."
        ),
    ]
    # The handler is where a developer looks first: the API client did not
    # misbehave, something before it did not reach the client at all.
    sources = [ref for ref in (_handler_ref(handler), call.source) if ref is not None]
    chain_files = {ref.file for ref in sources}

    if frame is not None and frame.file in chain_files:
        explanation.append(
            f"Observed: the page threw at {frame.file}:{frame.line} — "
            f"{exception.observed[:140]}"
        )
        if frame.line_text:
            explanation.append(f"That line reads: {frame.line_text}")
        explanation.append("The handler threw before the request could be sent.")
        sources.insert(0, frame.to_source_ref())
        chain_files.add(frame.file)
        confidence = Confidence.CONFIRMED
    elif exception is not None:
        explanation.append(
            f"Observed: the page threw during the test — {exception.observed[:140]}"
        )
        if frame is not None:
            explanation.append(
                f"That came from {frame.file}:{frame.line}"
                + (f" — {frame.line_text}" if frame.line_text else "")
                + ", which is not the file the call is made from, so the link "
                "between them is not established."
            )
            sources.insert(0, frame.to_source_ref())
        confidence = Confidence.LIKELY
    else:
        explanation.append(
            "Nothing was logged to the console, so the handler either was not "
            "invoked or returned before calling the API."
        )
        confidence = Confidence.LIKELY

    return RootCause(
        category="missing_request",
        summary=f"the handler did not reach {call.method} {call.url_template}",
        confidence=confidence,
        explanation=explanation,
        sources=sources,
        evidence=[signal.observed],
    )


def _rule_cascade_from_exception(inv: Investigation) -> RootCause | None:
    """A control is missing because the page that renders it crashed."""
    signal = inv.signal
    if signal.kind not in {SignalKind.ELEMENT_NOT_FOUND, SignalKind.ELEMENT_MISSING}:
        return None

    exception = inv.exception_signal()
    if exception is None:
        return None

    frame = inv.mapper.first_project_frame(exception.stack)
    explanation = [
        f"Observed: {signal.observed[:160]}",
        f"Observed: the page threw during the same test — {exception.observed[:140]}",
    ]
    sources = []
    if frame is not None:
        explanation.append(
            f"The exception came from {frame.file}:{frame.line}"
            + (f" — {frame.line_text}" if frame.line_text else "")
        )
        sources.append(frame.to_source_ref())
    explanation.append(
        "A component that throws during render unmounts what it contains, so the "
        "missing control is a consequence rather than a separate defect."
    )

    return RootCause(
        category="render_cascade",
        summary=(
            f"{signal.target or 'the element'} is missing because the page threw"
        ),
        # The two observations are certain; that one caused the other is the
        # most consistent reading, not a proven link.
        confidence=Confidence.LIKELY,
        explanation=explanation,
        sources=sources,
        evidence=[signal.observed, exception.observed[:200]],
    )


def _rule_element_absent_in_source(inv: Investigation) -> RootCause | None:
    """A control the test expected is nowhere in the source either."""
    signal = inv.signal
    if signal.kind not in {SignalKind.ELEMENT_NOT_FOUND, SignalKind.ELEMENT_MISSING}:
        return None
    if inv.analysis is None or not signal.target:
        return None

    wanted = signal.target.strip().lower()
    matches = [
        element
        for element in inv.analysis.elements
        if (element.label or "").strip().lower() == wanted
    ]
    if matches:
        element = matches[0]
        return RootCause(
            category="element_not_rendered",
            summary=f"'{signal.target}' exists in source but did not render",
            confidence=Confidence.POSSIBLE,
            explanation=[
                f"Observed: {signal.observed[:160]}",
                f"Source: a {element.kind} labelled '{element.label}' is declared at "
                f"{element.source}.",
                "Why it did not render could not be determined from the evidence "
                "collected — no exception and no failed request accounts for it.",
            ],
            sources=[element.source],
            evidence=[signal.observed],
        )

    return RootCause(
        category="element_missing",
        summary=f"no control labelled '{signal.target}' exists in the source",
        confidence=Confidence.LIKELY,
        explanation=[
            f"Observed: {signal.observed[:160]}",
            "Source: the analysis found no button or link with that label anywhere "
            "in the project.",
            "Either the feature is not implemented or the test's expectation of the "
            "label is wrong.",
        ],
        evidence=[signal.observed],
    )


def _rule_input_accepted(inv: Investigation) -> RootCause | None:
    """Invalid input was accepted: the app went somewhere it should not have."""
    signal = inv.signal
    if signal.kind is not SignalKind.WRONG_LOCATION or inv.analysis is None:
        return None

    if signal.expectation_kind != ExpectationKind.URL_MATCHES.value:
        return None
    # The test expected to stay put; the browser moved on, which means the
    # submission was accepted.
    expected_path = (signal.target or "").strip()
    if not expected_path.startswith("/") or expected_path == inv.final_path:
        return None
    form = _form_for_route(inv.analysis, expected_path)
    if form is None:
        return None

    call = None
    for call_id in form.api_call_ids:
        call = inv.analysis.api_call_by_id(call_id)
        if call is not None:
            break

    sources = [form.source]
    if call is not None:
        sources.append(call.source)

    return RootCause(
        category="validation_not_enforced",
        summary=f"the form at {expected_path} accepted input the test made invalid",
        confidence=Confidence.POSSIBLE,
        explanation=[
            f"Observed: the browser left {expected_path} for {inv.final_path or 'another page'}, "
            "so the submission was accepted.",
            f"Source: the form is declared at {form.source}"
            + (f" and submits through {form.submit_handler}()." if form.submit_handler else "."),
            (
                f"Source: it posts to {call.method} {call.url_template} with "
                f"{_names(set(call.body_fields))}."
                if call is not None and call.body_fields
                else "The fields it submits could not be determined."
            ),
            "Which validation is missing was not established: WebQA can see that the "
            "input was accepted, not which check should have rejected it.",
        ],
        sources=sources,
        evidence=[signal.observed],
    )


_CORS_RE = re.compile(r"cross-origin request blocked|blocked by cors policy", re.IGNORECASE)


def _rule_cors_refused(inv: Investigation) -> RootCause | None:
    """The browser withheld the backend's answers, so the app saw only failures.

    Not applied to authorization tests: a page shown to a stranger is a finding
    whether or not the API could be reached.
    """
    category = getattr(inv.result, "category", None)
    if getattr(category, "value", category) == "authorization":
        return None
    refused = next(
        (e for e in getattr(inv.result, "console", []) if _CORS_RE.search(e.text)), None
    )
    if refused is None:
        return None
    if inv.signal.kind is SignalKind.ELEMENT_NOT_FOUND:
        return None
    url = urlsplit(getattr(inv.result, "final_url", "") or "")
    origin = f"{url.scheme}://{url.netloc}"
    return RootCause(
        category="cors_refused",
        summary=f"the backend does not allow requests from {origin} (CORS)",
        confidence=Confidence.CONFIRMED,
        explanation=[
            f"Observed: {refused.text[:220]}",
            "The browser hides these responses from the app, so signing in and loading "
            "data cannot work from this address.",
            f"Allow {origin} in the backend's CORS settings, with credentials, or use a "
            "backend running on this machine.",
        ],
        evidence=[refused.text[:200]],
    )


def _rule_sign_in_failed(inv: Investigation) -> RootCause | None:
    """Signing in did not take effect. The login page itself is not at fault."""
    signal = inv.signal
    category = getattr(inv.result, "category", None)
    login_test = (
        getattr(category, "value", category) == "authentication"
        and signal.kind is SignalKind.WRONG_LOCATION
        and signal.expectation_kind == ExpectationKind.URL_NOT_MATCHES.value
    )
    if not login_test and "sign-in did not work" not in (signal.observed or ""):
        return None
    attempts = [
        f"{r.method} {r.path} -> {r.status or r.failure_text or 'no response'}"
        for r in getattr(inv.result, "network", [])
        if r.method == "POST"
    ]
    answered = [r.status for r in getattr(inv.result, "network", []) if r.method == "POST"]
    if answered and answered[-1] is not None and answered[-1] >= 500:
        return RootCause(
            category="server_error",
            summary="the server failed while handling the login",
            confidence=Confidence.CONFIRMED,
            explanation=[
                f"Observed: {attempts[-1]}",
                "A wrong password is refused with 401. This is an error in the server, and "
                "its log has the details.",
                "If logins worked moments earlier, look at how it limits login attempts.",
            ],
            evidence=[signal.observed],
        )
    return RootCause(
        category="sign_in_failed",
        summary="signing in with the configured test account did not work",
        confidence=Confidence.LIKELY,
        explanation=[
            f"Observed: {signal.observed}",
            f"Observed: {attempts[-1]}" if attempts else "No login request was sent.",
            "Check the email or username and the password first.",
        ],
        evidence=[signal.observed],
    )


def _rule_server_failed(inv: Investigation) -> RootCause | None:
    """A 5xx from a server whose source is not part of this project."""
    signal = inv.signal
    if signal.kind is not SignalKind.HTTP_ERROR or (signal.status or 0) < 500:
        return None
    call = _api_call_for(inv.analysis, signal.method, signal.path)
    if call is None:
        return None  # nothing in the source says what this request is for
    record = inv.record_for(signal.method, signal.path)
    said = _response_snippet(record)
    return RootCause(
        category="server_error",
        summary=f"the server fails on {signal.method} {signal.path}",
        confidence=Confidence.CONFIRMED,
        explanation=[
            f"Observed: {signal.method} {signal.path} returned {signal.status}.",
            f"Observed: the response said {said}." if said else "",
            f"Source: the request is sent from {call.source}.",
            "The fault is in the server; its log has the details.",
        ],
        sources=[call.source],
        evidence=[signal.observed, *_body_evidence(record)],
    )


def _rule_control_broken(inv: Investigation) -> RootCause | None:
    """A control that was used and visibly did the wrong thing."""
    signal = inv.signal
    if signal.expectation_kind != ExpectationKind.CONTROLS_WORK.value or not signal.target:
        return None
    label = re.search(r'"([^"]+)"', signal.target)
    destination = re.search(r"leads to (/[^\s,]*)", signal.observed or "")
    sources = [
        e.source
        for e in (inv.analysis.elements if inv.analysis and destination else [])
        if e.href == destination.group(1)
    ]
    if not sources and label:
        sources = [e.source for e in elements_labelled(inv.analysis, label.group(1))]
    return RootCause(
        category="broken_control",
        summary=f"{signal.target} {signal.observed}",
        confidence=Confidence.CONFIRMED,
        explanation=[f"Observed: after using {signal.target}, it {signal.observed}."],
        sources=sources,
        evidence=[signal.observed],
    )


def elements_labelled(
    analysis: ProjectAnalysis | None, label: str
) -> list[InteractiveElement]:
    """Where a control is written, when its label picks out a single place."""
    if analysis is None:
        return []
    found = [e for e in analysis.elements if (e.label or "").strip() == label]
    return found if len(found) == 1 else []


_RULES = [
    _rule_control_broken,
    _rule_cors_refused,
    _rule_sign_in_failed,
    _rule_uncaught_exception,
    _rule_method_not_implemented,
    _rule_missing_auth_check,
    _rule_unguarded_route,
    _rule_contract_mismatch,
    _rule_request_never_sent,
    _rule_cascade_from_exception,
    _rule_element_absent_in_source,
    _rule_input_accepted,
    _rule_server_failed,
]


def _unknown(inv: Investigation) -> RootCause:
    """No rule concluded anything. Say so, and say what was looked at."""
    signal = inv.signal
    explanation = [f"Observed: {signal.observed or signal.summary}"]
    if signal.expected:
        explanation.append(f"Expected: {signal.expected}")
    if inv.analysis is None:
        explanation.append(
            "No project analysis was available, so no source correlation was "
            "attempted. Run `webqa scan` first."
        )
    else:
        explanation.append(
            "No rule could tie this to a location in the source with the evidence "
            "collected."
        )
    return RootCause(
        category="unknown",
        summary=f"no root cause established for: {signal.summary}",
        confidence=Confidence.UNKNOWN,
        explanation=explanation,
        evidence=[signal.observed] if signal.observed else [],
        signal_kind=signal.kind,
        signal_origin=signal.origin,
    )


# -- analysis lookups -----------------------------------------------------


def _endpoints_for_path(analysis: ProjectAnalysis | None, path: str) -> list[ApiEndpoint]:
    if analysis is None or not path:
        return []
    return [
        endpoint for endpoint in analysis.endpoints if paths_match(path, endpoint.path)
    ]


def _endpoint_for(
    analysis: ProjectAnalysis | None, method: str | None, path: str | None
) -> ApiEndpoint | None:
    if not path:
        return None
    for endpoint in _endpoints_for_path(analysis, path):
        if method is None or endpoint.method.upper() == method.upper():
            return endpoint
    return None


def _api_call_for(
    analysis: ProjectAnalysis | None, method: str | None, path: str | None
) -> ApiCall | None:
    if analysis is None or not path:
        return None
    for call in analysis.api_calls:
        if method and call.method.upper() != method.upper():
            continue
        if paths_match(path, call.url_template):
            return call
    return None


def _handler_for_call(analysis: ProjectAnalysis | None, call: ApiCall):
    """Walk the dependency graph back from an API call to what triggers it.

    This is the graph's whole purpose in reverse: a request that never left
    the browser is explained by whatever should have sent it.
    """
    if analysis is None:
        return None
    node_id = f"api:{call.id}"
    for source_id in analysis.graph.incoming(node_id):
        node = analysis.graph.node(source_id)
        if node is not None and node.kind in {"handler", "element", "form"}:
            return node
    return None


def _handler_ref(node) -> SourceRef | None:
    """The source location of a graph node, when it has one."""
    if node is None or node.source is None:
        return None
    return SourceRef(
        file=node.source.file,
        line=node.source.line,
        column=node.source.column,
        symbol=node.label.rstrip("()") or node.source.symbol,
    )


def _guarded_siblings(
    analysis: ProjectAnalysis | None, endpoint: ApiEndpoint
) -> list[ApiEndpoint]:
    """Endpoints in the same file that *do* require authentication."""
    if analysis is None:
        return []
    return [
        other
        for other in analysis.endpoints
        if other.source.file == endpoint.source.file
        and other.auth_required
        and other.path != endpoint.path
    ]


def _form_for_route(analysis: ProjectAnalysis, path: str):
    for form in analysis.forms:
        if path in form.routes:
            return form
    return None


# -- request/response inspection ------------------------------------------

#: `req.body.email`, `body.email`
_MEMBER_RE = re.compile(r"\b(?:req(?:uest)?\.)?body\.([A-Za-z_][A-Za-z0-9_]*)")
#: `const { email, token } = req.body`
_DESTRUCTURE_RE = re.compile(r"{([^{}]*)}\s*=\s*(?:req(?:uest)?\.)?body")
#: `data.get("email")`, `payload["email"]`, `request.json["email"]`
_PY_ACCESS_RE = re.compile(
    r"(?:body|data|payload|json|request\.json|request\.data)"
    r"(?:\.get\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']|\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"'])"
)
#: A line that begins a different route, ending the handler region.
_NEXT_ROUTE_RE = re.compile(
    r"^\s*(?:app|router|api)\.(get|post|put|patch|delete)\s*\(|^\s*@(app|router|api|bp)\."
)


def _fields_sent(record, call: ApiCall | None) -> set[str]:
    """Which fields the client actually sent, preferring the observed body."""
    if record is not None and getattr(record, "request_body", None):
        observed = _json_keys(record.request_body)
        if observed:
            return observed
    if call is not None and call.body_fields:
        return set(call.body_fields)
    return set()


def _fields_read(mapper: SourceMapper, endpoint: ApiEndpoint | None) -> set[str]:
    """Which fields the handler reads from the request body.

    A bounded text scan of the handler's own region, not a parse. Callers must
    treat what it returns as `likely`, never as proof.
    """
    if endpoint is None or not endpoint.source.line:
        return set()
    start = endpoint.source.line
    region = mapper.read_region(endpoint.source.file, start, start + HANDLER_REGION_LINES)
    if not region:
        return set()

    lines: list[str] = []
    for offset, line in enumerate(region.splitlines()):
        if offset > 0 and _NEXT_ROUTE_RE.match(line):
            break
        lines.append(line)
    text = "\n".join(lines)

    fields = set(_MEMBER_RE.findall(text))
    for group in _DESTRUCTURE_RE.findall(text):
        for part in group.split(","):
            name = part.split(":")[0].split("=")[0].strip()
            if name.isidentifier():
                fields.add(name)
    for first, second in _PY_ACCESS_RE.findall(text):
        fields.add(first or second)
    return fields


def _json_keys(body: str | None) -> set[str]:
    if not body:
        return set()
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return set()
    return set(parsed) if isinstance(parsed, dict) else set()


def _body_evidence(record) -> list[str]:
    if record is None:
        return []
    evidence = []
    if getattr(record, "request_body", None):
        evidence.append(f"request body: {record.request_body[:200]}")
    if getattr(record, "response_body", None):
        evidence.append(f"response body: {record.response_body[:200]}")
    return evidence


def _response_snippet(record) -> str | None:
    body = getattr(record, "response_body", None) if record is not None else None
    return body[:160] if body else None


def _names(values: set[str]) -> str:
    return "{" + ", ".join(sorted(values)) + "}" if values else "{}"


def analyse_result(
    result,
    project_root: Path,
    analysis: ProjectAnalysis | None = None,
    observation=None,
) -> FailureAnalysis:
    """Convenience wrapper for a single result."""
    return RootCauseAnalyzer(project_root, analysis).analyse(result, observation)


def source_refs(causes: list[RootCause]) -> list[SourceRef]:
    """Every distinct source reference across *causes*, strongest cause first."""
    seen: list[SourceRef] = []
    for cause in causes:
        for ref in cause.sources:
            if all(str(ref) != str(existing) for existing in seen):
                seen.append(ref)
    return seen
