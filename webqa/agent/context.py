"""Staged context for the AI.

WebQA never hands a model the repository. It hands it the structured analysis,
trimmed to what the current stage needs (spec section 30):

* **planning** -- project metadata, routes, forms, API calls, endpoints
* **execution** -- the current test, its route, its form, browser state
* **debugging** -- failure evidence, the relevant source, the git diff

Each builder returns plain text, already compact, so token spend stays
proportional to the decision being made.
"""

from __future__ import annotations

from webqa.analyzer.models import Confidence, ProjectAnalysis

#: Keep summaries bounded even on very large applications.
MAX_ROUTES = 60
MAX_FORMS = 30
MAX_API_CALLS = 60
MAX_ENDPOINTS = 60
MAX_FIELDS_PER_FORM = 12


def planning_context(analysis: ProjectAnalysis) -> str:
    """The project summary used when generating a test plan."""
    lines: list[str] = []
    lines.append(f"PROJECT: {analysis.project_name}")
    lines.append(f"STACK: {analysis.describe()}")

    frameworks = [f"{f.name}{' ' + f.version if f.version else ''}" for f in analysis.frameworks]
    if frameworks:
        lines.append(f"DETECTED: {', '.join(frameworks[:15])}")
    lines.append("")

    lines.append(f"ROUTES ({len(analysis.routes)}):")
    for route in analysis.routes[:MAX_ROUTES]:
        flags = []
        if route.is_protected:
            flags.append("protected")
        if route.params:
            flags.append("params=" + ",".join(p.name for p in route.params))
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        lines.append(f"  {route.path} -> {route.component or 'unknown'}{suffix}")
    if len(analysis.routes) > MAX_ROUTES:
        lines.append(f"  ... and {len(analysis.routes) - MAX_ROUTES} more")
    lines.append("")

    lines.append(f"FORMS ({len(analysis.forms)}):")
    for form in analysis.forms[:MAX_FORMS]:
        where = ", ".join(form.routes) or form.component or "unknown location"
        lines.append(f"  [{form.id}] on {where} -- submit: {form.submit_label or 'unknown'}")
        for field in form.fields[:MAX_FIELDS_PER_FORM]:
            rules = []
            if field.validation.required:
                rules.append("required")
            if field.validation.min_length:
                rules.append(f"minLength={field.validation.min_length}")
            if field.validation.max_length:
                rules.append(f"maxLength={field.validation.max_length}")
            rule_text = f" ({', '.join(rules)})" if rules else ""
            label = field.accessible_name or field.name or "unnamed"
            lines.append(f"      - {label}: {field.input_type}{rule_text}")
        if len(form.fields) > MAX_FIELDS_PER_FORM:
            lines.append(f"      ... and {len(form.fields) - MAX_FIELDS_PER_FORM} more fields")
    lines.append("")

    lines.append(f"CLIENT API CALLS ({len(analysis.api_calls)}):")
    for call in analysis.api_calls[:MAX_API_CALLS]:
        notes = []
        if call.sends_auth:
            notes.append("authenticated")
        if not call.has_error_handling:
            notes.append("no error handling at call site")
        if call.url_confidence is not Confidence.CONFIRMED:
            notes.append(f"url {call.url_confidence.value}")
        suffix = f"  [{', '.join(notes)}]" if notes else ""
        lines.append(f"  {call.method} {call.url_template}{suffix}")
    lines.append("")

    if analysis.endpoints:
        lines.append(f"BACKEND ENDPOINTS ({len(analysis.endpoints)}):")
        for endpoint in analysis.endpoints[:MAX_ENDPOINTS]:
            auth = (
                "auth required"
                if endpoint.auth_required
                else ("public" if endpoint.auth_required is False else "auth unknown")
            )
            lines.append(
                f"  {endpoint.method} {endpoint.path} ({endpoint.framework}, {auth})"
            )
        lines.append("")

    if analysis.auth_flows:
        lines.append("AUTHENTICATION FLOWS:")
        for flow in analysis.auth_flows:
            lines.append(
                f"  {flow.kind}"
                + (f" at {flow.route}" if flow.route else "")
                + f" [{flow.confidence.value}]"
            )
        lines.append("")

    mismatches = _contract_mismatches(analysis)
    if mismatches:
        lines.append("POSSIBLE CLIENT/SERVER MISMATCHES (observed in source):")
        lines.extend(f"  {line}" for line in mismatches)
        lines.append("")

    return "\n".join(lines).rstrip()


def _contract_mismatches(analysis: ProjectAnalysis) -> list[str]:
    """Client calls with no confirmed backend route, stated as observations."""
    if not analysis.endpoints:
        return []
    served: dict[str, Confidence] = {}
    for edge in analysis.graph.edges:
        if edge.relation != "serves":
            continue
        served[edge.source_id] = edge.confidence

    findings: list[str] = []
    for call in analysis.api_calls:
        if call.url_confidence is Confidence.UNKNOWN:
            continue
        confidence = served.get(f"api:{call.id}")
        if confidence is Confidence.CONFIRMED:
            continue
        if confidence is None:
            findings.append(
                f"{call.method} {call.url_template}: no backend route matches this path"
            )
        else:
            findings.append(
                f"{call.method} {call.url_template}: path matches a backend route but the "
                f"method does not"
            )
    return findings[:15]


def existing_tests_summary(tests) -> str:
    """One line per already-generated test, so the model does not repeat them."""
    if not tests:
        return "(none)"
    return "\n".join(f"- [{t.category.value}] {t.name}" for t in tests)
