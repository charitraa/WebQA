"""Test-plan models: validation, identity and serialization."""

from __future__ import annotations

import json

import pytest

from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    Priority,
    SelectorHint,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)


def make_test(**overrides) -> TestCase:
    data = {
        "id": "TEST-001",
        "name": "Login",
        "category": TestCategory.AUTHENTICATION,
        "steps": [TestStep(action=ActionType.NAVIGATE, target="/login")],
        "expected": [Expectation(kind=ExpectationKind.URL_MATCHES, target="/login")],
    }
    data.update(overrides)
    return TestCase(**data)


def test_step_shape_validation() -> None:
    assert TestStep(action="navigate", target="/x").validate_shape() == []
    assert TestStep(action="navigate").validate_shape() == ["navigate requires a URL or path"]

    problems = TestStep(action="fill").validate_shape()
    assert "action 'fill' requires a target" in problems
    assert "action 'fill' requires a value" in problems

    assert TestStep(action="screenshot").validate_shape() == []


def test_action_strings_are_normalised() -> None:
    assert TestStep(action="  NAVIGATE ", target="/x").action is ActionType.NAVIGATE


def test_unknown_action_is_rejected() -> None:
    with pytest.raises(ValueError):
        TestStep(action="run_shell_command", target="rm -rf /")


def test_set_network_requires_a_valid_state() -> None:
    assert TestStep(action="set_network", value="offline").validate_shape() == []
    problems = TestStep(action="set_network", value="sideways").validate_shape()
    assert "set_network value must be 'offline' or 'online'" in problems


def test_a_test_without_expectations_is_invalid() -> None:
    problems = make_test(expected=[]).validate_shape()
    assert any("never fail" in p for p in problems)


def test_a_test_without_steps_is_invalid() -> None:
    assert "test has no steps" in make_test(steps=[]).validate_shape()


def test_id_matching_accepts_short_forms() -> None:
    test = make_test(id="TEST-004")
    assert test.numeric_id == 4
    for wanted in ("TEST-004", "test-004", "004", "4"):
        assert test.matches_id(wanted), wanted
    assert not test.matches_id("5")
    assert not test.matches_id("TEST-005")


def test_selector_hint_describes_itself() -> None:
    assert SelectorHint(role="button", name="Login").describe() == 'button "Login"'
    assert SelectorHint(placeholder="you@x.com").describe() == "placeholder=you@x.com"
    assert SelectorHint().is_empty()


def test_plan_sorting_and_renumbering() -> None:
    plan = TestPlan(
        tests=[
            make_test(id="X", name="low", priority=Priority.LOW),
            make_test(id="Y", name="critical", priority=Priority.CRITICAL),
            make_test(id="Z", name="medium", priority=Priority.MEDIUM),
        ]
    )
    plan.sort()
    plan.renumber()
    assert [t.name for t in plan.tests] == ["critical", "medium", "low"]
    assert [t.id for t in plan.tests] == ["TEST-001", "TEST-002", "TEST-003"]


def test_plan_lookup_and_counts() -> None:
    plan = TestPlan(
        tests=[
            make_test(id="TEST-001", name="a"),
            make_test(id="TEST-002", name="b", category=TestCategory.UI, priority=Priority.LOW),
        ]
    )
    assert plan.by_id("2").name == "b"
    assert plan.by_id("999") is None
    assert plan.category_counts() == {"authentication": 1, "ui": 1}
    assert plan.priority_counts() == {"medium": 1, "low": 1}


def test_duplicate_ids_are_reported() -> None:
    plan = TestPlan(tests=[make_test(id="TEST-001"), make_test(id="TEST-001", name="other")])
    problems = plan.validate_all()
    assert any("duplicate test id" in issue for issues in problems.values() for issue in issues)


def test_plan_round_trips_through_json() -> None:
    plan = TestPlan(project_name="demo", tests=[make_test()])
    reloaded = TestPlan.model_validate(json.loads(json.dumps(plan.to_dict())))
    assert reloaded.tests[0].steps[0].action is ActionType.NAVIGATE
    assert reloaded.project_name == "demo"


def test_enabled_filter() -> None:
    plan = TestPlan(tests=[make_test(id="A"), make_test(id="B", enabled=False)])
    assert [t.id for t in plan.enabled_tests()] == ["A"]
