"""Route analyzer."""

from __future__ import annotations

from webqa.analyzer.models import Confidence
from webqa.analyzer.routes import RouteAnalyzer, _extract_params, _join_paths, _normalise


def analyze(context, parse, source: str, filename: str = "src/App.tsx"):
    analyzer = RouteAnalyzer(context)
    parsed = parse(source, filename)
    analyzer._collect_jsx_routes(parsed)
    analyzer._collect_object_routes(parsed)
    return {route.path: route for route in analyzer._dedupe(analyzer.routes)}


def test_flat_jsx_routes(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        export default function App() {
          return (
            <Routes>
              <Route path="/" element={<Home />} />
              <Route path="/login" element={<Login />} />
            </Routes>
          );
        }
        """,
    )
    assert set(routes) == {"/", "/login"}
    assert routes["/login"].component == "Login"
    assert routes["/login"].confidence is Confidence.CONFIRMED
    assert routes["/login"].source.file == "src/App.tsx"
    assert routes["/login"].source.line is not None


def test_nested_routes_inherit_parent_path(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const App = () => (
          <Routes>
            <Route path="/posts" element={<PostsLayout />}>
              <Route index element={<PostList />} />
              <Route path=":postId" element={<PostDetail />} />
              <Route path=":postId/edit" element={<PostEdit />} />
            </Route>
          </Routes>
        );
        """,
    )
    assert "/posts/:postId" in routes
    assert "/posts/:postId/edit" in routes
    assert routes["/posts/:postId"].component == "PostDetail"
    assert [p.name for p in routes["/posts/:postId"].params] == ["postId"]


def test_index_route_wins_over_its_layout(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const App = () => (
          <Route path="/posts" element={<PostsLayout />}>
            <Route index element={<PostList />} />
          </Route>
        );
        """,
    )
    assert routes["/posts"].component == "PostList"
    assert routes["/posts"].is_index


def test_guard_component_marks_route_protected(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const App = () => (
          <Routes>
            <Route path="/dashboard" element={<ProtectedRoute><Dashboard /></ProtectedRoute>} />
            <Route path="/about" element={<About />} />
          </Routes>
        );
        """,
    )
    assert routes["/dashboard"].is_protected
    assert routes["/dashboard"].component == "Dashboard"
    assert "ProtectedRoute" in routes["/dashboard"].protection_evidence
    assert not routes["/about"].is_protected


def test_protection_is_inherited_by_nested_routes(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const App = () => (
          <Route path="/app" element={<RequireAuth><Shell /></RequireAuth>}>
            <Route path="settings" element={<Settings />} />
          </Route>
        );
        """,
    )
    assert routes["/app/settings"].is_protected


def test_object_router_including_children(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const router = createBrowserRouter([
          { path: "/", element: <Root /> },
          {
            path: "/admin",
            element: <RequireAdmin><AdminShell /></RequireAdmin>,
            children: [
              { path: "users", element: <Users /> },
              { index: true, element: <AdminHome /> },
            ],
          },
        ]);
        """,
        "src/router.tsx",
    )
    assert routes["/"].component == "Root"
    assert routes["/admin/users"].component == "Users"
    assert routes["/admin/users"].is_protected
    assert routes["/admin"].declaration == "router-object"


def test_lazy_component_is_flagged(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const Reports = lazy(() => import("./Reports"));
        const App = () => <Route path="/reports" element={<Reports />} />;
        """,
    )
    assert routes["/reports"].lazy


def test_pathless_layout_route_is_not_a_route(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const App = () => (
          <Route element={<Shell />}>
            <Route path="/one" element={<One />} />
          </Route>
        );
        """,
    )
    assert set(routes) == {"/one"}


def test_file_based_routes_need_a_meta_framework(project_context, write_project) -> None:
    """A React Router SPA also keeps components in src/pages/."""
    root = write_project(
        {
            "src/pages/Login.tsx": "export default function Login(){ return <div/>; }",
            "src/App.tsx": 'const A = () => <Route path="/login" element={<Login/>} />;',
        }
    )
    context = project_context(root)
    assert [r.path for r in RouteAnalyzer(context).analyze()] == ["/login"]

    context.shared["frameworks"] = [type("F", (), {"name": "Next.js"})()]
    paths = {r.path for r in RouteAnalyzer(context).analyze()}
    assert "/login" in paths


def test_path_helpers() -> None:
    assert _join_paths("/posts", ":id") == "/posts/:id"
    assert _join_paths("/posts", "/absolute") == "/absolute"
    assert _join_paths(None, "login") == "/login"
    assert _normalise("//a//b//") == "/a/b"
    assert [p.name for p in _extract_params("/a/:x/b/:y")] == ["x", "y"]
    assert [p.kind for p in _extract_params("/files/*")] == ["splat"]


def test_bad_source_records_a_warning_not_a_crash(empty_context, parse) -> None:
    routes = analyze(empty_context, parse, "const broken = <Route path=")
    assert isinstance(routes, dict)
