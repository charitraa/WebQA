"""CLI behaviour for the commands implemented so far."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from webqa.cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _quiet_banner(monkeypatch):
    monkeypatch.setenv("WEBQA_NO_BANNER", "1")


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "webqa" in result.stdout


def test_init_creates_the_workspace(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0

    webqa = tmp_path / ".webqa"
    for name in ("tests", "reports", "screenshots", "traces", "memory", "evidence"):
        assert (webqa / name).is_dir(), name
    assert (webqa / "config.yaml").is_file()
    assert (webqa / ".gitignore").is_file()


def test_init_gitignore_excludes_run_artefacts(tmp_path: Path) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    ignored = (tmp_path / ".webqa" / ".gitignore").read_text(encoding="utf-8")
    for entry in ("database.sqlite", "screenshots/", "traces/", "evidence/"):
        assert entry in ignored


def test_init_config_references_env_names_not_secrets(tmp_path: Path) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    data = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text(encoding="utf-8"))
    assert data["auth"]["test_user"]["password_env"] == "WEBQA_TEST_PASSWORD"
    assert "password" not in data["auth"]["test_user"]
    assert data["security"]["allow_destructive_actions"] is False
    # Optional parts that are off are not written.
    assert "allow_ai_fixes" not in data["security"]
    assert "ai" not in data


def test_init_detects_vite_port(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name":"my-app"}', encoding="utf-8")
    (tmp_path / "vite.config.ts").write_text(
        "export default { server: { port: 4321 } };", encoding="utf-8"
    )
    runner.invoke(app, ["init", str(tmp_path)])
    data = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "my-app"
    assert data["application"]["frontend_url"] == "http://localhost:4321"


@pytest.mark.parametrize(
    ("files", "url"),
    [
        ({"artisan": "<?php", "vite.config.js": "export default {}"}, "http://localhost:8000"),
        ({"manage.py": "import django"}, "http://localhost:8000"),
        ({"angular.json": "{}"}, "http://localhost:4200"),
        ({"package.json": '{"dependencies": {"next": "16"}}'}, "http://localhost:3000"),
        ({"package.json": '{"dependencies": {"next": "16"}, "scripts": {"dev": "next dev -p 3005"}}'},
         "http://localhost:3005"),
        ({"app.py": "from flask import Flask\napp.run(port=5055)"}, "http://localhost:5055"),
    ],
)
def test_init_knows_where_each_framework_serves_pages(tmp_path: Path, files, url) -> None:
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    runner.invoke(app, ["init", str(tmp_path)])
    data = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text(encoding="utf-8"))
    assert data["application"]["frontend_url"] == url


def test_init_accepts_any_registered_ai_provider(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path), "--ai-provider", "groq"])
    assert result.exit_code == 0
    config = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text())
    assert config["ai"]["provider"] == "groq"


def test_init_rejects_an_unknown_ai_provider_with_the_list(tmp_path: Path) -> None:
    """A typo must not surface as a pydantic validation traceback."""
    result = runner.invoke(app, ["init", str(tmp_path), "--ai-provider", "gorq"])
    assert result.exit_code == 2
    assert "gorq" in result.stdout
    assert "groq" in result.stdout
    assert not (tmp_path / ".webqa" / "config.yaml").exists()


def test_init_refuses_to_clobber_without_force(tmp_path: Path) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    second = runner.invoke(app, ["init", str(tmp_path)])
    assert second.exit_code == 1
    assert "already exists" in second.stdout

    forced = runner.invoke(app, ["init", str(tmp_path), "--force"])
    assert forced.exit_code == 0


def test_init_rejects_a_missing_directory(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init", str(tmp_path / "nope")])
    assert result.exit_code == 2


def test_scan_without_init_is_actionable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["scan"])
    assert result.exit_code == 2
    assert "webqa init" in result.stdout


def test_scan_reports_real_counts(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.tsx").write_text(
        """
export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/about" element={<About />} />
    </Routes>
  );
}
""",
        encoding="utf-8",
    )
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["scan"])
    assert result.exit_code == 0
    assert "Routes discovered" in result.stdout
    assert "2" in result.stdout
    assert (tmp_path / ".webqa" / "memory" / "analysis.json").is_file()


def test_scan_json_output_is_machine_readable(tmp_path: Path, monkeypatch) -> None:
    import json

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.tsx").write_text(
        'const A = () => <Route path="/x" element={<X />} />;', encoding="utf-8"
    )
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["scan", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["routes"][0]["path"] == "/x"


def test_status_reports_no_analysis_before_scan(tmp_path: Path, monkeypatch) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0
    assert "No analysis cached" in result.stdout


def test_status_after_scan(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.tsx").write_text(
        'const A = () => <Route path="/x" element={<X />} />;', encoding="utf-8"
    )
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    runner.invoke(app, ["scan"])

    result = runner.invoke(app, ["status"])
    assert "Last analysis" in result.stdout
    assert "routes=1" in result.stdout


def test_status_never_prints_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "hunter2")
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "test@example.com")
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["status"])
    assert "hunter2" not in result.stdout


def test_init_detects_backend_from_vite_proxy(tmp_path: Path) -> None:
    (tmp_path / "vite.config.ts").write_text(
        """
export default defineConfig({
  server: {
    port: 5173,
    proxy: { "/api": { target: "http://localhost:8000", changeOrigin: true } },
  },
});
""",
        encoding="utf-8",
    )
    runner.invoke(app, ["init", str(tmp_path)])
    data = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text(encoding="utf-8"))
    assert data["application"]["backend_url"] == "http://localhost:8000"


# -- webqa plan -----------------------------------------------------------


TINY_APP = {
    "src/App.tsx": """
export default function App() {
  return <Routes><Route path="/login" element={<Login />} /></Routes>;
}
""",
    "src/pages/Login.tsx": """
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
""",
}


def _init_scan(tmp_path: Path, monkeypatch, files: dict[str, str] = None) -> None:
    for rel, contents in (files or TINY_APP).items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    runner.invoke(app, ["scan"])


def test_plan_without_scan_is_actionable(tmp_path: Path, monkeypatch) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["plan"])
    assert result.exit_code == 2
    assert "webqa scan" in result.stdout


def test_plan_generates_and_saves(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    result = runner.invoke(app, ["plan", "--force"])
    assert result.exit_code == 0
    assert "Generated" in result.stdout

    plan_file = tmp_path / ".webqa" / "tests" / "plan.json"
    assert plan_file.is_file()
    data = json.loads(plan_file.read_text(encoding="utf-8"))
    assert data["tests"]
    assert data["generator"] == "deterministic"


def test_plan_file_contains_no_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "hunter2")
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "real@example.org")
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force"])

    text = (tmp_path / ".webqa" / "tests" / "plan.json").read_text(encoding="utf-8")
    assert "hunter2" not in text
    assert "real@example.org" not in text
    assert "{{test_password}}" in text


def test_plan_category_filter(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force", "--category", "validation"])
    data = json.loads((tmp_path / ".webqa" / "tests" / "plan.json").read_text(encoding="utf-8"))
    assert data["tests"]
    assert {t["category"] for t in data["tests"]} == {"validation"}


def test_plan_rejects_an_unknown_category(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    result = runner.invoke(app, ["plan", "--force", "--category", "vibes"])
    assert result.exit_code == 2
    assert "Unknown category" in result.stdout


def test_plan_json_output(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    result = runner.invoke(app, ["plan", "--force", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["schema_version"] == 1
    assert data["tests"]


def test_plan_steps_output_shows_actions(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    result = runner.invoke(app, ["plan", "--force", "--steps"])
    assert "Open /login" in result.stdout
    assert "expect" in result.stdout


def test_plan_ai_flag_without_a_provider_warns(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    result = runner.invoke(app, ["plan", "--force", "--ai"])
    assert result.exit_code == 0
    assert "not available" in result.stdout
    data = json.loads((tmp_path / ".webqa" / "tests" / "plan.json").read_text(encoding="utf-8"))
    # A missing provider must not stop the deterministic plan being produced.
    assert data["tests"]
    assert data["generator"] == "deterministic"


def test_plan_to_custom_output_path(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    target = tmp_path / "custom-plan.json"
    result = runner.invoke(app, ["plan", "--force", "-o", str(target)])
    assert result.exit_code == 0
    assert target.is_file()


# -- bugs and reports -----------------------------------------------------


def _record_bugs(tmp_path: Path, monkeypatch) -> None:
    """Put a run and its bugs on disk, the way `webqa test` would."""
    from webqa.analyzer.models import Confidence, SourceRef
    from webqa.debugger.models import FailureAnalysis, FailureSignal, RootCause, SignalKind
    from webqa.reports import bugs as bug_reports
    from webqa.tests.models import TestCategory
    from webqa.tests.results import Outcome, RunSummary, TestResult
    from webqa.tests.storage import last_run_path, save_run

    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)

    from webqa.config.loader import load_config

    config = load_config(tmp_path)
    result = TestResult(
        test_id="TEST-006",
        name="Admin API requires authentication",
        category=TestCategory.AUTHORIZATION,
        outcome=Outcome.FAILED,
        analysis=FailureAnalysis(
            test_id="TEST-006",
            signals=[
                FailureSignal(
                    kind=SignalKind.UNEXPECTED_SUCCESS,
                    summary="GET /api/admin/users returned 200",
                    observed="GET /api/admin/users -> 200",
                    origin="expectation",
                )
            ],
            causes=[
                RootCause(
                    category="missing_auth_check",
                    summary="GET /api/admin/users has no authentication check",
                    confidence=Confidence.CONFIRMED,
                    explanation=["Observed: served without a session."],
                    sources=[SourceRef(file="server.mjs", line=222)],
                    signal_origin="expectation",
                )
            ],
        ),
    )
    summary = RunSummary(run_id="20260825-120000", target_url="http://localhost:5173",
                         results=[result])
    save_run(summary, last_run_path(config))
    bug_reports.record_run(summary, config)


def test_bugs_lists_what_the_run_found(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["bugs"])

    assert result.exit_code == 0
    assert "BUG-001" in result.stdout
    assert "critical" in result.stdout


def test_bugs_shows_one_in_full(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["bugs", "--id", "1"])

    assert result.exit_code == 0
    assert "server.mjs:222" in result.stdout
    assert "confirmed" in result.stdout


def test_bugs_without_a_run_says_so(tmp_path: Path, monkeypatch) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["bugs"])

    assert result.exit_code == 2
    assert "webqa test" in result.stdout


def test_report_writes_every_format(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["report"])

    assert result.exit_code == 0
    reports = tmp_path / ".webqa" / "reports"
    for name in ("report.md", "report.html", "report.json"):
        assert (reports / name).is_file(), name
    assert "BUG-001" in (reports / "report.md").read_text(encoding="utf-8")


def test_report_to_stdout(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["report", "--format", "md", "--stdout"])

    assert result.exit_code == 0
    assert "# WebQA report" in result.stdout
    assert not (tmp_path / ".webqa" / "reports" / "report.md").exists()


def test_report_rejects_an_unknown_format(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["report", "--format", "pdf"])

    assert result.exit_code == 2
    assert "Unknown format" in result.stdout


# -- history --------------------------------------------------------------


def test_history_lists_recorded_runs(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)
    from webqa.config.loader import load_config
    from webqa.storage.history import History
    from webqa.tests.storage import last_run_path, load_run

    config = load_config(tmp_path)
    summary = load_run(last_run_path(config))
    with History(config) as history:
        history.record(summary)

    result = runner.invoke(app, ["history"])

    assert result.exit_code == 0
    assert "20260825-120000" in result.stdout


def test_history_for_one_test(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)
    from webqa.config.loader import load_config
    from webqa.storage.history import History
    from webqa.tests.storage import last_run_path, load_run

    config = load_config(tmp_path)
    with History(config) as history:
        history.record(load_run(last_run_path(config)))

    result = runner.invoke(app, ["history", "--test", "TEST-006"])

    assert result.exit_code == 0
    assert "FAILED" in result.stdout
    assert "authentication check" in result.stdout


def test_history_before_any_run_says_nothing_is_recorded(
    tmp_path: Path, monkeypatch
) -> None:
    runner.invoke(app, ["init", str(tmp_path)])
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["history"])

    assert result.exit_code == 0
    assert "No runs have been recorded" in result.stdout


# -- regression -----------------------------------------------------------


def _record_run(tmp_path: Path, monkeypatch, outcomes: dict[str, str], run_id: str) -> None:
    """Put a recorded run into history without launching a browser."""
    from webqa.config.loader import load_config
    from webqa.storage.history import History
    from webqa.tests.models import TestCategory
    from webqa.tests.results import Outcome, RunSummary, TestResult

    config = load_config(tmp_path)
    results = [
        TestResult(
            test_id=test_id,
            name=f"Test {test_id}",
            category=TestCategory.FUNCTIONAL,
            outcome=Outcome(outcome),
        )
        for test_id, outcome in outcomes.items()
    ]
    with History(config) as history:
        history.record(RunSummary(run_id=run_id, results=results))


def test_regression_without_history_says_to_run_tests_first(
    tmp_path: Path, monkeypatch
) -> None:
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force"])

    result = runner.invoke(app, ["regression"])

    assert result.exit_code == 2
    assert "No history to compare against" in result.stdout


def test_regression_rejects_combined_selections(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force"])
    _record_run(tmp_path, monkeypatch, {"TEST-001": "passed"}, "20260825-120000")

    result = runner.invoke(app, ["regression", "--passing", "--failing"])

    assert result.exit_code == 2
    assert "cannot be combined" in result.stdout


def test_regression_reports_when_nothing_matches_the_selection(
    tmp_path: Path, monkeypatch
) -> None:
    """Every known test failed, so the strict suite has nothing to protect."""
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force"])
    _record_run(tmp_path, monkeypatch, {"TEST-001": "failed"}, "20260825-120000")

    result = runner.invoke(app, ["regression", "--passing"])

    assert result.exit_code == 2
    assert "No tests to run" in result.stdout
    assert "was failed, not passing" in result.stdout


def test_regression_rejects_an_unknown_baseline(tmp_path: Path, monkeypatch) -> None:
    _init_scan(tmp_path, monkeypatch)
    runner.invoke(app, ["plan", "--force"])
    _record_run(tmp_path, monkeypatch, {"TEST-001": "passed"}, "20260825-120000")

    result = runner.invoke(app, ["regression", "--baseline", "20990101-000000"])

    assert result.exit_code == 2
    assert "No run recorded" in result.stdout


# -- fix ------------------------------------------------------------------


def test_fix_refuses_while_ai_fixes_are_disabled(tmp_path: Path, monkeypatch) -> None:
    """The default is off, because a fix rewrites the user's source."""
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["fix", "BUG-001"])

    assert result.exit_code == 2
    assert "AI fixes are disabled" in result.stdout
    assert "allow_ai_fixes" in result.stdout


def test_fix_needs_a_provider_even_when_enabled(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)
    config_path = tmp_path / ".webqa" / "config.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            "security:\n", "security:\n  allow_ai_fixes: true\n"
        ),
        encoding="utf-8",
    )

    result = runner.invoke(app, ["fix", "BUG-001"])

    assert result.exit_code == 2
    assert "No AI provider is configured" in result.stdout
    # Rich wraps at the terminal width, so assert on a phrase that cannot split.
    assert "invent" in result.stdout


def test_fix_rejects_an_unknown_bug(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["fix", "BUG-404"])

    assert result.exit_code == 2
    assert "No bug matching" in result.stdout


def test_fix_revert_without_a_prior_fix_says_so(tmp_path: Path, monkeypatch) -> None:
    _record_bugs(tmp_path, monkeypatch)

    result = runner.invoke(app, ["fix", "BUG-001", "--revert"])

    assert result.exit_code == 2
    assert "No fix has been applied" in result.stdout
