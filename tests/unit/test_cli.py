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
    assert data["security"]["allow_ai_fixes"] is False


def test_init_detects_vite_port(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name":"my-app"}', encoding="utf-8")
    (tmp_path / "vite.config.ts").write_text(
        "export default { server: { port: 4321 } };", encoding="utf-8"
    )
    runner.invoke(app, ["init", str(tmp_path)])
    data = yaml.safe_load((tmp_path / ".webqa" / "config.yaml").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "my-app"
    assert data["application"]["frontend_url"] == "http://localhost:4321"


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
