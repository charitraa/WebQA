"""AI planner: proposal validation and merging."""

from __future__ import annotations

import json

import pytest

from webqa.agent.context import planning_context
from webqa.agent.planner import AIPlanner, merge_ai_tests
from webqa.analyzer.models import Confidence
from webqa.analyzer.project import ProjectScanner
from webqa.config.models import AIConfig, WebQAConfig
from webqa.providers.base import AIProvider, AIResponse, ProviderError
from webqa.tests.generator import TestGenerator
from webqa.tests.models import TestPlan


class ScriptedProvider(AIProvider):
    """Returns a canned reply, so planner validation can be tested exactly."""

    name = "scripted"

    def __init__(self, payload, available: bool = True, raises: Exception | None = None) -> None:
        super().__init__(AIConfig(provider="null", model="scripted-1"))
        self.payload = payload
        self._available = available
        self.raises = raises

    def is_available(self) -> bool:
        return self._available

    def _complete(self, system, prompt):
        if self.raises:
            raise self.raises
        text = self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        return AIResponse(text=text, model="scripted-1", provider=self.name)


@pytest.fixture(scope="module")
def demo_analysis():
    from tests.conftest import DEMO_APP

    if not DEMO_APP.is_dir():
        pytest.skip("demo app is not present")
    return ProjectScanner(WebQAConfig(project_root=DEMO_APP)).scan()


@pytest.fixture
def empty_plan() -> TestPlan:
    return TestPlan(project_name="demo")


def proposal(**overrides) -> dict:
    base = {
        "name": "Search posts by keyword",
        "category": "functional",
        "priority": "medium",
        "description": "Search the post list.",
        "rationale": "Assumption: the posts page supports search.",
        "requires_auth": False,
        "destructive": False,
        "steps": [
            {"action": "navigate", "target": "/posts"},
            {"action": "fill", "target": "Search", "value": "{{random_string}}"},
            {"action": "click", "target": "Search"},
        ],
        "expected": [{"kind": "no_console_errors", "description": "no errors"}],
    }
    base.update(overrides)
    return base


def plan_with(analysis, provider, **kwargs) -> AIPlanner:
    return AIPlanner(provider, analysis, **kwargs)


# -- context --------------------------------------------------------------


def test_planning_context_is_compact_and_structured(demo_analysis) -> None:
    context = planning_context(demo_analysis)
    assert "ROUTES (" in context
    assert "FORMS (" in context
    assert "/forgot-password" in context
    # The whole repository must never be what gets sent.
    assert len(context) < 20_000
    assert "import React" not in context


def test_planning_context_reports_contract_mismatches(demo_analysis) -> None:
    context = planning_context(demo_analysis)
    assert "POSSIBLE CLIENT/SERVER MISMATCHES" in context
    assert "PUT /api/profile" in context


# -- acceptance -----------------------------------------------------------


def test_valid_proposal_is_accepted(demo_analysis, empty_plan) -> None:
    planner = plan_with(demo_analysis, ScriptedProvider({"tests": [proposal()]}))
    result = planner.enrich(empty_plan)
    assert result.error is None
    assert len(result.accepted) == 1
    test = result.accepted[0]
    assert test.generated_by == "ai"
    # A model's belief is a hypothesis until a browser confirms it.
    assert test.confidence is Confidence.POSSIBLE
    assert "ai" in test.tags


def test_unavailable_provider_yields_an_explicit_error(demo_analysis, empty_plan) -> None:
    result = plan_with(demo_analysis, ScriptedProvider({}, available=False)).enrich(empty_plan)
    assert result.accepted == []
    assert "not available" in result.error


def test_provider_error_is_reported_not_swallowed(demo_analysis, empty_plan) -> None:
    provider = ScriptedProvider({}, raises=ProviderError("upstream exploded"))
    result = plan_with(demo_analysis, provider).enrich(empty_plan)
    assert result.accepted == []
    assert "upstream exploded" in result.error


# -- rejection ------------------------------------------------------------


def reasons_for(demo_analysis, payload, **kwargs) -> list[str]:
    planner = plan_with(demo_analysis, ScriptedProvider({"tests": [payload]}), **kwargs)
    result = planner.enrich(TestPlan())
    assert not result.accepted, "expected the proposal to be rejected"
    return result.rejected[0].reasons


def test_unknown_action_is_rejected(demo_analysis) -> None:
    payload = proposal(steps=[{"action": "run_shell", "target": "rm -rf /"}])
    assert any("unknown action" in r for r in reasons_for(demo_analysis, payload))


def test_step_missing_a_value_is_rejected(demo_analysis) -> None:
    payload = proposal(steps=[{"action": "fill", "target": "Email"}])
    assert any("requires a value" in r for r in reasons_for(demo_analysis, payload))


def test_unknown_placeholder_is_rejected(demo_analysis) -> None:
    payload = proposal(
        steps=[{"action": "fill", "target": "Email", "value": "{{ceo_home_address}}"}]
    )
    assert any("unknown placeholder" in r for r in reasons_for(demo_analysis, payload))


def test_literal_credential_is_rejected(demo_analysis) -> None:
    payload = proposal(
        steps=[
            {
                "action": "fill",
                "target": "Token",
                "value": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghijk",
            }
        ]
    )
    assert any("literal credential" in r for r in reasons_for(demo_analysis, payload))


def test_destructive_proposal_is_rejected_by_default(demo_analysis) -> None:
    reasons = reasons_for(demo_analysis, proposal(destructive=True))
    assert any("allow_destructive_actions" in r for r in reasons)


def test_destructive_proposal_is_accepted_when_enabled(demo_analysis) -> None:
    planner = plan_with(
        demo_analysis,
        ScriptedProvider({"tests": [proposal(destructive=True)]}),
        allow_destructive=True,
    )
    result = planner.enrich(TestPlan())
    assert len(result.accepted) == 1
    assert result.accepted[0].destructive


def test_proposal_without_expectations_is_rejected(demo_analysis) -> None:
    reasons = reasons_for(demo_analysis, proposal(expected=[]))
    assert any("never fail" in r for r in reasons)


def test_unknown_category_is_rejected(demo_analysis) -> None:
    reasons = reasons_for(demo_analysis, proposal(category="vibes"))
    assert any("unknown category" in r for r in reasons)


def test_unknown_expectation_kind_is_rejected(demo_analysis) -> None:
    payload = proposal(expected=[{"kind": "vibes_are_good"}])
    assert any("unknown kind" in r for r in reasons_for(demo_analysis, payload))


def test_expectation_missing_a_target_is_rejected(demo_analysis) -> None:
    payload = proposal(expected=[{"kind": "text_visible"}])
    assert any("requires a target" in r for r in reasons_for(demo_analysis, payload))


def test_bad_login_as_target_is_rejected(demo_analysis) -> None:
    payload = proposal(steps=[{"action": "login_as", "target": "root"}])
    assert any("login_as target" in r for r in reasons_for(demo_analysis, payload))


def test_duplicate_of_an_existing_test_is_rejected(demo_analysis) -> None:
    plan = TestGenerator(demo_analysis).generate()
    existing = plan.tests[0].name
    planner = plan_with(demo_analysis, ScriptedProvider({"tests": [proposal(name=existing)]}))
    result = planner.enrich(plan)
    assert any("duplicates" in r for r in result.rejected[0].reasons)


def test_non_json_reply_is_an_error_not_a_crash(demo_analysis, empty_plan) -> None:
    result = plan_with(demo_analysis, ScriptedProvider("I'd rather not")).enrich(empty_plan)
    assert result.accepted == []
    assert result.error


# -- merging --------------------------------------------------------------


def test_merging_renumbers_and_records_provenance(demo_analysis) -> None:
    plan = TestGenerator(demo_analysis).generate()
    before = len(plan.tests)
    provider = ScriptedProvider({"tests": [proposal()]})
    result = plan_with(demo_analysis, provider).enrich(plan)

    merged = merge_ai_tests(plan, result, provider)
    assert len(merged.tests) == before + 1
    assert merged.generator == "deterministic+ai"
    assert merged.ai_provider == "scripted"
    assert merged.ai_model == "scripted-1"
    ids = [t.id for t in merged.tests]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_merging_nothing_leaves_the_plan_deterministic(demo_analysis) -> None:
    plan = TestGenerator(demo_analysis).generate()
    provider = ScriptedProvider({"tests": []})
    result = plan_with(demo_analysis, provider).enrich(plan)
    merged = merge_ai_tests(plan, result, provider)
    assert merged.generator == "deterministic"


def test_auth_requirement_inserts_a_login_step(demo_analysis) -> None:
    payload = proposal(requires_auth=True)
    planner = plan_with(demo_analysis, ScriptedProvider({"tests": [payload]}))
    test = planner.enrich(TestPlan()).accepted[0]
    assert test.steps[0].action.value == "login_as"
    assert test.requires_credentials
