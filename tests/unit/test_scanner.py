"""End-to-end project scanning, including against the demo application."""

from __future__ import annotations

from pathlib import Path

import pytest

from webqa.analyzer.context import walk_source_files
from webqa.analyzer.models import Confidence
from webqa.analyzer.project import ProjectScanner, load_analysis, save_analysis
from webqa.config.models import ScanConfig, WebQAConfig


def scan(root: Path):
    config = WebQAConfig(project_root=root)
    config.project.name = root.name
    return ProjectScanner(config).scan()


# -- file walking ---------------------------------------------------------


def test_excluded_directories_are_not_walked(write_project) -> None:
    root = write_project(
        {
            "src/App.tsx": "export const A = () => <div />;",
            "node_modules/pkg/index.js": "module.exports = 1;",
            "dist/bundle.js": "console.log(1);",
            ".git/config": "[core]",
        }
    )
    paths = {f.rel_path for f in walk_source_files(root, ScanConfig()).files}
    assert paths == {"src/App.tsx"}


def test_oversized_and_minified_files_are_skipped(write_project) -> None:
    root = write_project(
        {
            "src/app.min.js": "var a=1;",
            "src/big.js": "x".join(["//"] * 400),
            "src/ok.js": "export const a = 1;",
        }
    )
    index = walk_source_files(root, ScanConfig(max_file_bytes=100))
    assert {f.rel_path for f in index.files} == {"src/ok.js"}
    assert index.stats.files_skipped == 2


def test_source_dirs_limits_the_walk(write_project) -> None:
    root = write_project(
        {"src/a.tsx": "export const A = () => <div/>;", "other/b.tsx": "export const B = () => <div/>;"}
    )
    index = walk_source_files(root, ScanConfig(source_dirs=["src"]))
    assert {f.rel_path for f in index.files} == {"src/a.tsx"}


# -- scanning -------------------------------------------------------------


def test_empty_project_reports_zeros_not_guesses(tmp_path: Path) -> None:
    analysis = scan(tmp_path)
    assert analysis.counts() == {
        "routes": 0,
        "components": 0,
        "forms": 0,
        "api_calls": 0,
        "endpoints": 0,
        "auth_flows": 0,
        "elements": 0,
        "workflows": 0,
    }
    assert analysis.describe() == "unknown project"


def test_counts_match_the_source(write_project) -> None:
    root = write_project(
        {
            "package.json": '{"name":"tiny","dependencies":{"react":"18.0.0","vite":"5.0.0"}}',
            "src/App.tsx": """
export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route path="/home" element={<Home />} />
    </Routes>
  );
}
""",
            "src/pages/Login.tsx": """
export default function Login() {
  const handleSubmit = () => fetch("/api/auth/login", { method: "POST" });
  return (
    <form onSubmit={handleSubmit}>
      <label htmlFor="email">Email</label>
      <input id="email" name="email" type="email" required />
      <button type="submit">Sign in</button>
    </form>
  );
}
""",
        }
    )
    analysis = scan(root)
    assert len(analysis.routes) == 2
    assert {r.path for r in analysis.routes} == {"/login", "/home"}
    assert len(analysis.forms) == 1
    assert len(analysis.api_calls) == 1
    assert analysis.api_calls[0].url_template == "/api/auth/login"
    assert analysis.describe() == "React + Vite"
    assert analysis.stats.files_scanned == 3


def test_analysis_round_trips_through_json(write_project, tmp_path: Path) -> None:
    root = write_project({"src/App.tsx": 'const A = () => <Route path="/x" element={<X/>} />;'})
    analysis = scan(root)
    path = save_analysis(analysis, tmp_path / "analysis.json")
    reloaded = load_analysis(path)
    assert reloaded is not None
    assert reloaded.counts() == analysis.counts()
    assert reloaded.routes[0].path == "/x"


def test_load_analysis_tolerates_a_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "analysis.json"
    path.write_text("{not json", encoding="utf-8")
    assert load_analysis(path) is None
    assert load_analysis(tmp_path / "missing.json") is None


def test_unparseable_file_warns_and_does_not_abort(write_project) -> None:
    root = write_project(
        {
            "src/App.tsx": 'const A = () => <Route path="/ok" element={<Ok/>} />;',
            "backend.py": "def broken(:\n",
        }
    )
    analysis = scan(root)
    assert [r.path for r in analysis.routes] == ["/ok"]
    assert any(w.scope == "backend" for w in analysis.warnings)


# -- the demo application -------------------------------------------------


@pytest.fixture(scope="module")
def demo_analysis():
    from tests.conftest import DEMO_APP

    if not DEMO_APP.is_dir():
        pytest.skip("demo app is not present")
    return scan(DEMO_APP)


def test_demo_stack_is_detected(demo_analysis) -> None:
    assert demo_analysis.describe() == "React + Vite"
    names = set(demo_analysis.framework_names())
    assert {"React", "Vite", "TypeScript", "React Router"} <= names


def test_demo_routes_match_the_application(demo_analysis) -> None:
    paths = {r.path for r in demo_analysis.routes}
    assert paths == {
        "/",
        "/login",
        "/register",
        "/forgot-password",
        "/reset-password",
        "/dashboard",
        "/profile",
        "/posts",
        "/admin",
        "/*",
    }


def test_demo_protected_routes(demo_analysis) -> None:
    protected = {r.path for r in demo_analysis.routes if r.is_protected}
    assert protected == {"/dashboard", "/profile", "/posts"}


def test_demo_admin_route_is_unguarded(demo_analysis) -> None:
    """BUG-E: /admin has no ProtectedRoute wrapper."""
    admin = demo_analysis.route_by_path("/admin")
    assert admin is not None
    assert admin.is_protected is False


def test_demo_api_calls_keep_the_api_prefix(demo_analysis) -> None:
    urls = {(c.method, c.url_template) for c in demo_analysis.api_calls}
    assert ("POST", "/api/auth/login") in urls
    assert ("DELETE", "/api/posts/:id") in urls
    assert all(c.url_template.startswith("/api") for c in demo_analysis.api_calls)


def test_demo_forgot_password_payload_mismatch(demo_analysis) -> None:
    """BUG-B: the client sends `userEmail`, the server reads `email`."""
    call = next(
        c for c in demo_analysis.api_calls if c.url_template == "/api/auth/forgot-password"
    )
    assert call.body_fields == ["userEmail"]


def test_demo_profile_method_mismatch(demo_analysis) -> None:
    """BUG-D: the client sends PUT, the server only implements PATCH."""
    methods = {
        c.method for c in demo_analysis.api_calls if c.url_template == "/api/profile"
    }
    assert "PUT" in methods
    server_methods = {e.method for e in demo_analysis.endpoints if e.path == "/api/profile"}
    assert server_methods == {"GET", "PATCH"}

    edge = next(
        e
        for e in demo_analysis.graph.edges
        if e.relation == "serves"
        and demo_analysis.graph.node(e.source_id).label == "PUT /api/profile"
    )
    assert edge.confidence is Confidence.POSSIBLE


def test_demo_admin_endpoint_has_no_auth_check(demo_analysis) -> None:
    """BUG-E, server half: /api/admin/users is unauthenticated."""
    admin = next(e for e in demo_analysis.endpoints if e.path == "/api/admin/users")
    assert admin.auth_required is None
    posts = next(
        e for e in demo_analysis.endpoints if e.path == "/api/posts" and e.method == "GET"
    )
    assert posts.auth_required is True


def test_demo_backend_endpoints_are_found(demo_analysis) -> None:
    endpoints = {(e.method, e.path) for e in demo_analysis.endpoints}
    assert ("POST", "/api/auth/login") in endpoints
    assert ("DELETE", "/api/posts/:id") in endpoints
    assert all(e.framework == "Express" for e in demo_analysis.endpoints)


def test_demo_auth_flows(demo_analysis) -> None:
    kinds = {f.kind for f in demo_analysis.auth_flows}
    assert {
        "login",
        "register",
        "logout",
        "forgot_password",
        "reset_password",
        "session",
        "protected_route",
    } <= kinds


def test_demo_workflows_cover_every_category(demo_analysis) -> None:
    categories = {w.category for w in demo_analysis.workflows}
    assert {"authentication", "functional", "validation", "authorization", "ui"} <= categories
    assert len(demo_analysis.workflows) >= 15


def test_demo_scan_is_clean(demo_analysis) -> None:
    assert demo_analysis.stats.parse_errors == 0
    assert demo_analysis.warnings == []


# -- framework detection --------------------------------------------------


def test_sveltekit_is_detected_from_its_directory_convention(write_project) -> None:
    """`src/routes` beside a svelte.config is what makes filenames into URLs."""
    from webqa.analyzer.framework import detect_frameworks

    root = write_project(
        {
            "svelte.config.js": "export default { kit: {} }",
            "src/routes/+page.svelte": "<h1>Home</h1>",
        }
    )
    names = {f.name for f in detect_frameworks(root)[0]}
    assert "SvelteKit" in names
    assert "Svelte" in names


def test_sveltekit_is_detected_from_the_manifest(write_project) -> None:
    from webqa.analyzer.framework import detect_frameworks

    root = write_project(
        {"package.json": '{"devDependencies": {"@sveltejs/kit": "^2.5.0", "svelte": "^4.2.0"}}'}
    )
    names = {f.name for f in detect_frameworks(root)[0]}
    assert "SvelteKit" in names


def test_a_plain_svelte_project_is_not_called_sveltekit(write_project) -> None:
    from webqa.analyzer.framework import detect_frameworks

    root = write_project({"package.json": '{"dependencies": {"svelte": "^4.2.0"}}'})
    names = {f.name for f in detect_frameworks(root)[0]}
    assert "Svelte" in names
    assert "SvelteKit" not in names


def test_vue_stack_is_detected(write_project) -> None:
    from webqa.analyzer.framework import detect_frameworks

    root = write_project(
        {
            "package.json": (
                '{"dependencies": {"vue": "^3.4.0", "vue-router": "^4.3.0", '
                '"pinia": "^2.1.0"}}'
            )
        }
    )
    names = {f.name for f in detect_frameworks(root)[0]}
    assert {"Vue", "Vue Router", "Pinia"} <= names
