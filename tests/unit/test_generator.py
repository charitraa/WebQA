"""Deterministic test generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.models import Confidence, ProjectAnalysis
from webqa.analyzer.project import ProjectScanner
from webqa.config.models import WebQAConfig
from webqa.tests.generator import TestGenerator, fingerprint
from webqa.tests.models import ActionType, ExpectationKind, TestCategory


def scan(root: Path) -> ProjectAnalysis:
    config = WebQAConfig(project_root=root)
    return ProjectScanner(config).scan()


# -- generation from nothing ---------------------------------------------


def test_empty_project_generates_no_tests(tmp_path: Path) -> None:
    """No application means no tests -- never a plausible-looking default."""
    plan = TestGenerator(scan(tmp_path)).generate()
    assert plan.tests == []


def test_generated_plan_is_always_structurally_valid(tmp_path: Path, write_project) -> None:
    root = write_project(
        {
            "src/App.tsx": '''
export default function App() {
  return <Routes><Route path="/login" element={<Login />} /></Routes>;
}
''',
            "src/pages/Login.tsx": '''
export default function Login() {
  const handleSubmit = () => fetch("/api/auth/login", { method: "POST" });
  return (
    <form onSubmit={handleSubmit}>
      <label htmlFor="email">Email</label>
      <input id="email" name="email" type="email" required />
      <label htmlFor="password">Password</label>
      <input id="password" name="password" type="password" required minLength={8} />
      <button type="submit">Sign in</button>
    </form>
  );
}
''',
        }
    )
    plan = TestGenerator(scan(root)).generate()
    assert plan.validate_all() == {}
    assert plan.tests


def test_generation_is_reproducible(write_project) -> None:
    root = write_project(
        {"src/App.tsx": 'const A = () => <Route path="/x" element={<X />} />;'}
    )
    analysis = scan(root)
    first = TestGenerator(analysis).generate()
    second = TestGenerator(analysis).generate()
    assert [t.name for t in first.tests] == [t.name for t in second.tests]
    assert first.analysis_fingerprint == second.analysis_fingerprint


def test_fingerprint_changes_when_the_app_changes(write_project, tmp_path: Path) -> None:
    root = write_project(
        {"src/App.tsx": 'const A = () => <Route path="/x" element={<X />} />;'}
    )
    before = fingerprint(scan(root))
    (root / "src" / "App.tsx").write_text(
        'const A = () => <><Route path="/x" element={<X />} /><Route path="/y" element={<Y />} /></>;',
        encoding="utf-8",
    )
    assert fingerprint(scan(root)) != before


# -- against the demo application ----------------------------------------


@pytest.fixture(scope="module")
def demo_plan():
    from tests.conftest import DEMO_APP

    if not DEMO_APP.is_dir():
        pytest.skip("demo app is not present")
    return TestGenerator(scan(DEMO_APP)).generate()


def test_every_category_is_covered(demo_plan) -> None:
    categories = {t.category for t in demo_plan.tests}
    assert categories == {
        TestCategory.AUTHENTICATION,
        TestCategory.AUTHORIZATION,
        TestCategory.FUNCTIONAL,
        TestCategory.VALIDATION,
        TestCategory.ERROR_HANDLING,
        TestCategory.UI,
    }


def test_demo_plan_is_valid_and_numbered(demo_plan) -> None:
    assert demo_plan.validate_all() == {}
    assert [t.id for t in demo_plan.tests] == [
        f"TEST-{i:03d}" for i in range(1, len(demo_plan.tests) + 1)
    ]


def test_login_test_uses_configured_credentials_not_literals(demo_plan) -> None:
    login = next(t for t in demo_plan.tests if t.name == "Login")
    values = [s.value for s in login.steps if s.value]
    assert "{{test_email}}" in values
    assert "{{test_password}}" in values
    assert login.requires_credentials
    # A credential must never be baked into a plan file.
    assert all(v.startswith("{{") for v in values)


def test_login_test_asserts_the_real_endpoint(demo_plan) -> None:
    login = next(t for t in demo_plan.tests if t.name == "Login")
    targets = [e.target for e in login.expected if e.target]
    assert "POST /api/auth/login" in targets


def test_forgot_password_test_expects_success(demo_plan) -> None:
    """BUG-B makes this fail at run time; the plan must still expect success."""
    test = next(t for t in demo_plan.tests if t.name == "Forgot password")
    expectation = next(
        e for e in test.expected if e.kind is ExpectationKind.NETWORK_STATUS_RANGE
    )
    assert expectation.target == "POST /api/auth/forgot-password"
    assert expectation.value == "2xx"


def test_profile_update_test_targets_the_mismatched_method(demo_plan) -> None:
    """BUG-D: the client sends PUT where the server implements PATCH."""
    test = next(t for t in demo_plan.tests if "Save changes" in t.name)
    assert any(e.target == "PUT /api/profile" for e in test.expected)


def test_admin_route_authorization_test_exists(demo_plan) -> None:
    """BUG-E: /admin has no route guard."""
    test = next(t for t in demo_plan.tests if "admin route /admin" in t.name)
    assert test.category is TestCategory.AUTHORIZATION
    assert test.priority.value == "critical"
    assert "no route guard" in test.rationale


def test_delete_test_is_traced_from_the_button(demo_plan) -> None:
    """BUG-F: the delete handler is broken; the test must click the button."""
    test = next(t for t in demo_plan.tests if t.name.startswith("Delete via"))
    clicks = [s for s in test.steps if s.action is ActionType.CLICK]
    assert any(s.target == "Delete" for s in clicks)
    assert any(e.kind is ExpectationKind.NETWORK_REQUEST_MADE for e in test.expected)


def test_loading_and_console_test_exists_for_fetching_routes(demo_plan) -> None:
    """BUG-G and BUG-H both surface on /dashboard."""
    test = next(t for t in demo_plan.tests if t.name.startswith("/dashboard finishes loading"))
    kinds = {e.kind for e in test.expected}
    assert ExpectationKind.NO_CONSOLE_ERRORS in kinds
    assert ExpectationKind.TEXT_NOT_VISIBLE in kinds


def test_password_mismatch_test_exists_for_register(demo_plan) -> None:
    """BUG-C: the register form never compares its two password fields."""
    test = next(t for t in demo_plan.tests if t.name == "Password mismatch on Create account")
    fills = {s.target: s.value for s in test.steps if s.action is ActionType.FILL}
    passwords = [v for k, v in fills.items() if "assword" in (k or "")]
    assert len(passwords) == 2
    assert passwords[0] != passwords[1]


def test_login_form_gets_no_password_strength_test(demo_plan) -> None:
    """A sign-in form checks credentials, not password strength."""
    assert not any(t.name == "Weak password on Sign in" for t in demo_plan.tests)


def test_auth_forms_do_not_also_produce_crud_tests(demo_plan) -> None:
    assert not any(t.name == "Create via Sign in" for t in demo_plan.tests)


def test_destructive_tests_are_flagged(demo_plan) -> None:
    destructive = {t.name for t in demo_plan.tests if t.destructive}
    assert "Create account" in destructive
    assert any(name.startswith("Delete via") for name in destructive)


def test_protected_routes_get_unauthenticated_tests(demo_plan) -> None:
    names = {t.name for t in demo_plan.tests}
    for path in ("/dashboard", "/posts", "/profile"):
        assert f"Unauthenticated access to {path}" in names


def test_network_failure_tests_toggle_the_network_back_on(demo_plan) -> None:
    tests = [t for t in demo_plan.tests if "Network failure" in t.name]
    assert tests
    for test in tests:
        states = [s.value for s in test.steps if s.action is ActionType.SET_NETWORK]
        assert states == ["offline", "online"]


def test_every_test_carries_provenance(demo_plan) -> None:
    for test in demo_plan.tests:
        assert test.rationale, f"{test.id} has no rationale"
        assert test.source_refs, f"{test.id} has no source references"
        assert test.confidence in {
            Confidence.CONFIRMED,
            Confidence.LIKELY,
            Confidence.POSSIBLE,
        }


def test_deterministic_tests_are_marked_as_such(demo_plan) -> None:
    assert all(t.generated_by == "deterministic" for t in demo_plan.tests)
