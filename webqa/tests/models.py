"""Typed, serializable test objects.

A test plan is data, not code: it round-trips through JSON so a run is
reproducible and reviewable. Every test carries the source references that
justified generating it, so a developer can check the reasoning.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from webqa.analyzer.models import Confidence, SourceRef


class TestCategory(StrEnum):
    AUTHENTICATION = "authentication"
    FUNCTIONAL = "functional"
    VALIDATION = "validation"
    AUTHORIZATION = "authorization"
    ERROR_HANDLING = "error_handling"
    UI = "ui"


class Priority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


PRIORITY_ORDER = {
    Priority.CRITICAL: 0,
    Priority.HIGH: 1,
    Priority.MEDIUM: 2,
    Priority.LOW: 3,
}


class ActionType(StrEnum):
    """Browser actions an executor can perform.

    This is the complete permitted vocabulary. Anything proposed that is
    not in this list is rejected before it reaches the browser.
    """

    NAVIGATE = "navigate"
    CLICK = "click"
    FILL = "fill"
    SELECT = "select"
    CHECK = "check"
    UNCHECK = "uncheck"
    UPLOAD = "upload"
    PRESS = "press"
    HOVER = "hover"
    SCROLL = "scroll"
    WAIT = "wait"
    SCREENSHOT = "screenshot"
    INSPECT_DOM = "inspect_dom"
    INSPECT_NETWORK = "inspect_network"
    INSPECT_CONSOLE = "inspect_console"
    GET_CURRENT_URL = "get_current_url"
    #: Sign in using configured test credentials, as a single reusable step.
    LOGIN_AS = "login_as"
    #: Clear cookies and web storage, returning the browser to a signed-out state.
    CLEAR_SESSION = "clear_session"
    #: Put the browser context offline or back online, to test failure paths.
    SET_NETWORK = "set_network"
    #: Use every control on a page. What that may change is decided when it runs.
    EXPLORE = "explore"


#: Actions that change server state and therefore need an explicit opt-in.
DESTRUCTIVE_ACTIONS: frozenset[str] = frozenset()

#: Actions requiring a target to be meaningful.
ACTIONS_NEEDING_TARGET: frozenset[ActionType] = frozenset(
    {
        ActionType.CLICK,
        ActionType.FILL,
        ActionType.SELECT,
        ActionType.CHECK,
        ActionType.UNCHECK,
        ActionType.UPLOAD,
        ActionType.PRESS,
        ActionType.HOVER,
    }
)

#: Actions requiring a value.
ACTIONS_NEEDING_VALUE: frozenset[ActionType] = frozenset(
    {
        ActionType.FILL,
        ActionType.SELECT,
        ActionType.UPLOAD,
        ActionType.PRESS,
        ActionType.SET_NETWORK,
    }
)

#: Accepted values for ``set_network``.
NETWORK_STATES: frozenset[str] = frozenset({"offline", "online"})


class SelectorHint(BaseModel):
    """How to find an element, in the priority order from the spec.

    Role and accessible name come first; a raw CSS selector is a fallback and
    XPath a last resort. The executor tries each strategy in turn and records
    which one worked, so brittle selectors become visible.
    """

    role: str | None = None
    name: str | None = None
    label: str | None = None
    placeholder: str | None = None
    test_id: str | None = None
    text: str | None = None
    css: str | None = None
    xpath: str | None = None

    def is_empty(self) -> bool:
        return not any(self.model_dump().values())

    def describe(self) -> str:
        if self.role and self.name:
            return f'{self.role} "{self.name}"'
        for field in ("label", "placeholder", "test_id", "text", "name", "css", "xpath"):
            value = getattr(self, field)
            if value:
                return f"{field}={value}"
        return "unspecified"


class TestStep(BaseModel):
    """A single browser action."""

    action: ActionType
    target: str | None = None
    value: str | None = None
    #: Structured selector guidance; the executor prefers this over `target`.
    selector: SelectorHint | None = None
    description: str | None = None
    #: A failure here does not fail the test (used for best-effort setup).
    optional: bool = False
    #: Milliseconds to wait for, when ``action`` is ``wait``.
    timeout_ms: int | None = None

    @field_validator("action", mode="before")
    @classmethod
    def _normalise_action(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    def validate_shape(self) -> list[str]:
        """Structural problems with this step, as human-readable messages.

        Used to reject malformed steps before anything touches a browser.
        """
        problems: list[str] = []
        if self.action in ACTIONS_NEEDING_TARGET and not (self.target or self.selector):
            problems.append(f"action '{self.action}' requires a target")
        if self.action in ACTIONS_NEEDING_VALUE and self.value is None:
            problems.append(f"action '{self.action}' requires a value")
        if self.action is ActionType.NAVIGATE and not self.target:
            problems.append("navigate requires a URL or path")
        if self.action is ActionType.EXPLORE and not self.target:
            problems.append("explore requires a path")
        if self.action is ActionType.SET_NETWORK and self.value not in NETWORK_STATES:
            problems.append("set_network value must be 'offline' or 'online'")
        return problems

    def describe(self) -> str:
        if self.description:
            return self.description
        parts = [self.action.value]
        if self.target:
            parts.append(self.target)
        if self.value is not None and self.action is not ActionType.FILL:
            parts.append(f"= {self.value}")
        elif self.value is not None:
            parts.append("= <value>")
        return " ".join(parts)


class ExpectationKind(StrEnum):
    """Assertions that can be checked deterministically against observations."""

    URL_MATCHES = "url_matches"
    URL_NOT_MATCHES = "url_not_matches"
    TEXT_VISIBLE = "text_visible"
    TEXT_NOT_VISIBLE = "text_not_visible"
    ELEMENT_VISIBLE = "element_visible"
    ELEMENT_ABSENT = "element_absent"
    NETWORK_STATUS = "network_status"
    NETWORK_STATUS_RANGE = "network_status_range"
    NETWORK_REQUEST_MADE = "network_request_made"
    NO_CONSOLE_ERRORS = "no_console_errors"
    NO_FAILED_REQUESTS = "no_failed_requests"
    STORAGE_HAS = "storage_has"
    STORAGE_LACKS = "storage_lacks"
    RESPONSE_TIME_UNDER = "response_time_under"
    #: Nothing used by an ``explore`` step was broken.
    CONTROLS_WORK = "controls_work"


class Expectation(BaseModel):
    """One checkable claim about the application's behaviour."""

    kind: ExpectationKind
    #: What the assertion is about: a URL pattern, text, or `METHOD /path`.
    target: str | None = None
    value: str | None = None
    description: str | None = None
    #: A soft expectation is reported but does not fail the test.
    soft: bool = False

    def describe(self) -> str:
        if self.description:
            return self.description
        parts = [self.kind.value.replace("_", " ")]
        if self.target:
            parts.append(f"'{self.target}'")
        if self.value:
            parts.append(f"-> {self.value}")
        return " ".join(parts)


class Precondition(BaseModel):
    """State that must hold before the test's own steps run."""

    kind: str  # authenticated | signed_out | resource_exists | route_reachable
    detail: str | None = None
    #: Which configured account to use, when ``kind`` is ``authenticated``.
    account: str | None = None

    def describe(self) -> str:
        if self.detail:
            return f"{self.kind}: {self.detail}"
        if self.account:
            return f"{self.kind} as {self.account}"
        return self.kind


class TestCase(BaseModel):
    """A single reproducible test."""

    id: str
    name: str
    category: TestCategory
    priority: Priority = Priority.MEDIUM
    description: str = ""

    preconditions: list[Precondition] = Field(default_factory=list)
    steps: list[TestStep] = Field(default_factory=list)
    expected: list[Expectation] = Field(default_factory=list)

    #: Where in the source this test came from. Provenance, not decoration.
    source_refs: list[SourceRef] = Field(default_factory=list)
    #: Why WebQA thinks this test is worth running.
    rationale: str = ""
    #: `deterministic` (from analysis), `ai` (model-proposed) or `user`.
    generated_by: str = "deterministic"
    #: How sure WebQA is that this test reflects real application behaviour.
    confidence: Confidence = Confidence.LIKELY

    #: Changes server state; requires `security.allow_destructive_actions`.
    destructive: bool = False
    #: Needs credentials to be configured to run at all.
    requires_credentials: bool = False

    workflow_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    enabled: bool = True

    def validate_shape(self) -> list[str]:
        """Structural problems with this test."""
        problems: list[str] = []
        if not self.steps:
            problems.append("test has no steps")
        if not self.expected:
            problems.append("test has no expectations, so it can never fail meaningfully")
        for index, step in enumerate(self.steps, start=1):
            problems.extend(f"step {index}: {message}" for message in step.validate_shape())
        return problems

    @property
    def numeric_id(self) -> int | None:
        """The numeric part of ``TEST-004``, for `--id 04` style lookup."""
        tail = self.id.rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else None

    def matches_id(self, wanted: str) -> bool:
        """Match ``TEST-004``, ``004``, ``4`` or a case-insensitive full id."""
        wanted = wanted.strip()
        if wanted.lower() == self.id.lower():
            return True
        if wanted.isdigit() and self.numeric_id is not None:
            return int(wanted) == self.numeric_id
        return False


class TestPlan(BaseModel):
    """A generated, serializable set of tests."""

    schema_version: int = 1
    project_name: str = "unknown"
    generated_at: str | None = None
    #: Identifies the analysis this plan was generated from.
    analysis_fingerprint: str | None = None
    #: `deterministic` or `deterministic+ai`.
    generator: str = "deterministic"
    ai_provider: str | None = None
    ai_model: str | None = None

    tests: list[TestCase] = Field(default_factory=list)
    #: Anything the generator could not do, kept visible rather than hidden.
    notes: list[str] = Field(default_factory=list)

    def by_id(self, wanted: str) -> TestCase | None:
        for test in self.tests:
            if test.matches_id(wanted):
                return test
        return None

    def by_category(self, category: TestCategory) -> list[TestCase]:
        return [t for t in self.tests if t.category is category]

    def enabled_tests(self) -> list[TestCase]:
        return [t for t in self.tests if t.enabled]

    def category_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for test in self.tests:
            counts[test.category.value] = counts.get(test.category.value, 0) + 1
        return counts

    def priority_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for test in self.tests:
            counts[test.priority.value] = counts.get(test.priority.value, 0) + 1
        return counts

    def sort(self) -> None:
        """Order by priority, then category, then id -- stable across runs."""
        self.tests.sort(
            key=lambda t: (PRIORITY_ORDER[t.priority], t.category.value, t.id)
        )

    def renumber(self, prefix: str = "TEST") -> None:
        """Assign contiguous ids after sorting, so `--id 04` is meaningful."""
        for index, test in enumerate(self.tests, start=1):
            test.id = f"{prefix}-{index:03d}"

    def validate_all(self) -> dict[str, list[str]]:
        """Structural problems, keyed by test id. Empty means the plan is sound."""
        problems: dict[str, list[str]] = {}
        seen_ids: set[str] = set()
        for test in self.tests:
            issues = test.validate_shape()
            if test.id in seen_ids:
                issues.append(f"duplicate test id {test.id}")
            seen_ids.add(test.id)
            if issues:
                problems[test.id] = issues
        return problems

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
