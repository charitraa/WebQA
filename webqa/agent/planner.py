"""AI-assisted test planning.

The deterministic generator produces the plan. This layer *adds* to it: the
model sees the structured analysis and the tests that already exist, and
proposes ones that were missed.

Every proposal is validated before it enters the plan -- action vocabulary,
route existence, placeholder names, destructive flags. A proposal that fails
validation is dropped and the reason recorded, never repaired into something
plausible. Proposals are marked ``generated_by="ai"`` with ``POSSIBLE``
confidence, because a model's belief about behaviour is not an observation.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field

from webqa.agent.context import existing_tests_summary, planning_context
from webqa.analyzer.models import Confidence, ProjectAnalysis
from webqa.providers.base import AIProvider, ProviderError
from webqa.tests.data import TestDataProvider
from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    Precondition,
    Priority,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)
from webqa.util.logging import get_logger

log = get_logger("planner")

SYSTEM_PROMPT = """\
You are a meticulous QA engineer planning browser tests for a web application.

You are given a structured analysis of the application's source code. It is the
only information you have; you cannot read files or browse.

RULES

1. Only propose tests for routes, forms, fields and endpoints that appear in the
   analysis. Never invent a route, a field name or an endpoint.
2. Distinguish observation from assumption. The analysis states what was found
   in source. Anything else you believe is an assumption; say so in `rationale`.
3. Target elements by their visible label or accessible name, never by CSS.
4. Every test needs at least one expectation that could actually fail.
5. Do not repeat a test that already exists.
6. Never write a real credential. Use the placeholders listed below.

STEP ACTIONS -- use only these, with exactly these arguments:

  navigate       target=path            e.g. {"action":"navigate","target":"/login"}
  click          target=visible label
  fill           target=field label, value=placeholder
  select         target=field label, value=option text
  check          target=field label
  uncheck        target=field label
  upload         target=field label, value={{test_file}}
  press          target=field label, value=key   e.g. value="Enter"
  hover          target=visible label
  scroll         value="down" or "up"
  wait           (no arguments)
  screenshot     (no arguments)
  inspect_dom    (no arguments)
  inspect_network    (no arguments)
  inspect_console    (no arguments)
  get_current_url    (no arguments)
  login_as       target="test_user" or "admin_user"
  clear_session  (no arguments)
  set_network    value="offline" or "online"

There is no action for running commands, shell, SQL or arbitrary code.

EXPECTATION KINDS -- use only these values for `kind`:

  url_matches            target=path or pattern
  url_not_matches        target=path or pattern
  text_visible           target=text or regex
  text_not_visible       target=text or regex
  element_visible        target=accessible name
  element_absent         target=accessible name
  network_status         target="METHOD /path", value="401"
  network_status_range   target="METHOD /path", value="2xx" | "4xx" | "5xx"
  network_request_made   target="METHOD /path"
  no_console_errors      (no target)
  no_failed_requests     (no target)
  storage_has            target=storage key
  storage_lacks          target=storage key
  response_time_under    target="*", value=milliseconds

VALUE PLACEHOLDERS -- use only these for field values:

  {{test_email}} {{test_password}} {{random_email}} {{random_password}}
  {{random_name}} {{random_text}} {{random_string}} {{random_number}}
  {{invalid_email}} {{weak_password}} {{long_string}} {{test_phone}}
  {{test_file}} {{today}}

CATEGORIES: authentication, functional, validation, authorization,
error_handling, ui.
PRIORITIES: critical, high, medium, low.
"""


class ProposedStep(BaseModel):
    """One proposed browser action.

    The field descriptions are part of the JSON Schema sent to the model, so
    the argument rules reach it structurally rather than only in prose.
    """

    action: str = Field(
        description=(
            "One of: navigate, click, fill, select, check, uncheck, upload, press, "
            "hover, scroll, wait, screenshot, inspect_dom, inspect_network, "
            "inspect_console, get_current_url, login_as, clear_session, set_network."
        )
    )
    target: str | None = Field(
        default=None,
        description=(
            "The visible label or accessible name of the element, or a path for "
            "navigate. Required for click, fill, select, check, uncheck, upload, "
            "press and hover."
        ),
    )
    value: str | None = Field(
        default=None,
        description=(
            "Required for fill, select, upload, press and set_network. For fill use a "
            "{{placeholder}}. For press this is the key name, such as 'Enter' -- to "
            "activate a button use the click action instead."
        ),
    )
    description: str | None = None


class ProposedExpectation(BaseModel):
    kind: str = Field(
        description=(
            "One of: url_matches, url_not_matches, text_visible, text_not_visible, "
            "element_visible, element_absent, network_status, network_status_range, "
            "network_request_made, no_console_errors, no_failed_requests, storage_has, "
            "storage_lacks, response_time_under."
        )
    )
    target: str | None = Field(
        default=None,
        description=(
            "What the assertion is about: a URL path, visible text, or 'METHOD /path'. "
            "Required for every kind except no_console_errors and no_failed_requests."
        ),
    )
    value: str | None = Field(
        default=None,
        description="For network_status a code such as '401'; for ranges '2xx', '4xx' or '5xx'.",
    )
    description: str | None = None


class ProposedTest(BaseModel):
    name: str
    category: str
    priority: str = "medium"
    description: str = ""
    rationale: str = ""
    requires_auth: bool = False
    destructive: bool = False
    steps: list[ProposedStep] = Field(default_factory=list)
    expected: list[ProposedExpectation] = Field(default_factory=list)


class ProposedPlan(BaseModel):
    tests: list[ProposedTest] = Field(default_factory=list)


class RejectedProposal(BaseModel):
    name: str
    reasons: list[str]


class PlannerResult(BaseModel):
    """What the AI layer contributed, and what it failed to contribute."""

    accepted: list[TestCase] = Field(default_factory=list)
    rejected: list[RejectedProposal] = Field(default_factory=list)
    error: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class AIPlanner:
    """Proposes extra tests, and validates every one before accepting it."""

    def __init__(
        self,
        provider: AIProvider,
        analysis: ProjectAnalysis,
        allow_destructive: bool = False,
        max_tests: int = 8,
    ) -> None:
        self.provider = provider
        self.analysis = analysis
        self.allow_destructive = allow_destructive
        self.max_tests = max_tests
        self.data_provider = TestDataProvider()

    def enrich(self, plan: TestPlan) -> PlannerResult:
        """Ask for additional tests and merge the valid ones into *plan*."""
        if not self.provider.is_available():
            return PlannerResult(
                error=(
                    f"Provider '{self.provider.name}' is not available; "
                    "the plan is deterministic only."
                )
            )

        prompt = (
            f"Propose up to {self.max_tests} browser tests that the existing plan does not "
            "already cover. Prefer high-value gaps: workflows spanning several pages, "
            "authorization boundaries, and edge cases in the forms shown above.\n\n"
            f"TESTS THAT ALREADY EXIST:\n{existing_tests_summary(plan.tests)}\n"
        )

        try:
            proposed = self.provider.structured_output(
                ProposedPlan,
                prompt,
                context=planning_context(self.analysis),
                system=SYSTEM_PROMPT,
            )
        except ProviderError as exc:
            log.warning("AI planning failed: %s", exc)
            return PlannerResult(error=str(exc))

        result = PlannerResult(
            prompt_tokens=self.provider.usage.prompt_tokens,
            completion_tokens=self.provider.usage.completion_tokens,
        )
        existing_names = {t.name.strip().lower() for t in plan.tests}

        for proposal in proposed.tests[: self.max_tests]:
            test, reasons = self._validate(proposal, existing_names)
            if test is None:
                result.rejected.append(
                    RejectedProposal(name=proposal.name or "(unnamed)", reasons=reasons)
                )
                continue
            existing_names.add(test.name.strip().lower())
            result.accepted.append(test)

        return result

    # -- validation --------------------------------------------------------

    def _validate(
        self, proposal: ProposedTest, existing_names: set[str]
    ) -> tuple[TestCase | None, list[str]]:
        """Turn a proposal into a TestCase, or explain why it was rejected."""
        reasons: list[str] = []

        name = (proposal.name or "").strip()
        if not name:
            reasons.append("no name")
        elif name.lower() in existing_names:
            reasons.append("duplicates an existing test")

        category = _coerce_enum(proposal.category, TestCategory)
        if category is None:
            reasons.append(f"unknown category '{proposal.category}'")
        priority = _coerce_enum(proposal.priority, Priority) or Priority.MEDIUM

        if proposal.destructive and not self.allow_destructive:
            reasons.append(
                "marked destructive but security.allow_destructive_actions is disabled"
            )

        steps, step_reasons = self._validate_steps(proposal.steps)
        reasons.extend(step_reasons)

        expectations, expectation_reasons = self._validate_expectations(proposal.expected)
        reasons.extend(expectation_reasons)

        if not steps:
            reasons.append("no valid steps")
        if not expectations:
            reasons.append("no valid expectations, so the test could never fail")

        if reasons:
            return None, reasons

        preconditions: list[Precondition] = []
        if proposal.requires_auth:
            preconditions.append(Precondition(kind="authenticated", account="test_user"))
            if steps[0].action is not ActionType.LOGIN_AS:
                steps.insert(
                    0,
                    TestStep(
                        action=ActionType.LOGIN_AS, target="test_user", description="Sign in"
                    ),
                )

        return (
            TestCase(
                id="TEST-AI",  # renumbered when merged into the plan
                name=name,
                category=category,
                priority=priority,
                description=proposal.description.strip(),
                preconditions=preconditions,
                steps=steps,
                expected=expectations,
                rationale=proposal.rationale.strip()
                or "Proposed by the AI planner from the project analysis.",
                generated_by="ai",
                # A model's expectation is a hypothesis until the browser runs it.
                confidence=Confidence.POSSIBLE,
                destructive=proposal.destructive,
                requires_credentials=proposal.requires_auth,
                tags=["ai"],
            ),
            [],
        )

    def _validate_steps(self, proposed: list[ProposedStep]) -> tuple[list[TestStep], list[str]]:
        steps: list[TestStep] = []
        reasons: list[str] = []
        known_routes = {r.path for r in self.analysis.routes}

        for index, item in enumerate(proposed, start=1):
            action = _coerce_enum(item.action, ActionType)
            if action is None:
                reasons.append(f"step {index}: unknown action '{item.action}'")
                continue

            step = TestStep(
                action=action,
                target=(item.target or None),
                value=(item.value if item.value is not None else None),
                description=(item.description or None),
            )

            problems = step.validate_shape()
            if problems:
                reasons.extend(f"step {index}: {p}" for p in problems)
                continue

            if action is ActionType.NAVIGATE and step.target:
                path = _path_of(step.target)
                if not path.startswith("/"):
                    reasons.append(f"step {index}: navigate target must be a path or URL")
                    continue
                if known_routes and not _route_exists(path, known_routes):
                    # Deliberately visiting an unknown URL is a valid 404 test,
                    # so this is a note rather than a rejection.
                    log.debug("AI proposed navigating to unlisted route %s", path)

            if action is ActionType.LOGIN_AS and step.target not in {
                "test_user",
                "admin_user",
                None,
            }:
                reasons.append(f"step {index}: login_as target must be test_user or admin_user")
                continue

            unknown = self.data_provider.unknown_placeholders(step.value)
            if unknown:
                names = ", ".join("{{" + u + "}}" for u in unknown)
                reasons.append(f"step {index}: unknown placeholder(s) {names}")
                continue

            if step.value and _looks_like_a_real_secret(step.value):
                reasons.append(f"step {index}: value looks like a literal credential")
                continue

            steps.append(step)
        return steps, reasons

    def _validate_expectations(
        self, proposed: list[ProposedExpectation]
    ) -> tuple[list[Expectation], list[str]]:
        expectations: list[Expectation] = []
        reasons: list[str] = []
        for index, item in enumerate(proposed, start=1):
            kind = _coerce_enum(item.kind, ExpectationKind)
            if kind is None:
                reasons.append(f"expectation {index}: unknown kind '{item.kind}'")
                continue
            expectation = Expectation(
                kind=kind,
                target=item.target or None,
                value=item.value or None,
                description=item.description or None,
            )
            if kind in _EXPECTATIONS_NEEDING_TARGET and not expectation.target:
                reasons.append(f"expectation {index}: '{kind.value}' requires a target")
                continue
            expectations.append(expectation)
        return expectations, reasons


_EXPECTATIONS_NEEDING_TARGET = {
    ExpectationKind.URL_MATCHES,
    ExpectationKind.URL_NOT_MATCHES,
    ExpectationKind.TEXT_VISIBLE,
    ExpectationKind.TEXT_NOT_VISIBLE,
    ExpectationKind.ELEMENT_VISIBLE,
    ExpectationKind.ELEMENT_ABSENT,
    ExpectationKind.NETWORK_STATUS,
    ExpectationKind.NETWORK_STATUS_RANGE,
    ExpectationKind.NETWORK_REQUEST_MADE,
    ExpectationKind.STORAGE_HAS,
    ExpectationKind.STORAGE_LACKS,
}

#: Values that look like a real credential rather than a placeholder.
_SECRET_SHAPED_RE = re.compile(
    r"^(?!\{\{).*(?:eyJ[A-Za-z0-9_-]{5,}\.|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{16,})"
)


def _looks_like_a_real_secret(value: str) -> bool:
    return bool(_SECRET_SHAPED_RE.search(value))


def _coerce_enum(value: str | None, enum_class):
    """Map loose model output onto an enum member, or return None."""
    if value is None:
        return None
    normalised = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    for member in enum_class:
        if member.value == normalised:
            return member
    return None


def _path_of(target: str) -> str:
    if target.startswith(("http://", "https://")):
        from urllib.parse import urlsplit

        return urlsplit(target).path or "/"
    return target.split("?", 1)[0]


def _route_exists(path: str, known: set[str]) -> bool:
    if path in known:
        return True
    parts = path.strip("/").split("/")
    for candidate in known:
        candidate_parts = candidate.strip("/").split("/")
        if len(candidate_parts) != len(parts):
            continue
        if all(c.startswith(":") or c == p for c, p in zip(candidate_parts, parts, strict=False)):
            return True
    return False


def merge_ai_tests(plan: TestPlan, result: PlannerResult, provider: AIProvider) -> TestPlan:
    """Fold accepted AI proposals into *plan* and renumber it."""
    if not result.accepted:
        return plan
    plan.tests.extend(result.accepted)
    plan.generator = "deterministic+ai"
    plan.ai_provider = provider.name
    plan.ai_model = provider.config.resolve_model()
    plan.sort()
    plan.renumber()
    return plan
