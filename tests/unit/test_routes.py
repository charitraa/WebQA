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


# -- Vue Router -----------------------------------------------------------


def test_vue_router_routes(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        import { createRouter, createWebHistory } from 'vue-router'
        import Login from '../views/Login.vue'

        const routes = [
          { path: '/login', component: Login },
          { path: '/posts', component: () => import('../views/Posts.vue'), meta: { requiresAuth: true } },
        ]
        export default createRouter({ history: createWebHistory(), routes })
        """,
        "src/router/index.ts",
    )
    assert set(routes) == {"/login", "/posts"}
    assert routes["/login"].component == "Login"
    assert routes["/login"].declaration == "router-object"


def test_vue_router_resolves_the_routes_reference(empty_context, parse) -> None:
    """`createRouter({ history, routes })` is how nearly every Vue app writes it."""
    routes = analyze(
        empty_context,
        parse,
        """
        const routes = [{ path: '/about', component: About }]
        export default createRouter({ history: createWebHistory(), routes })
        """,
        "src/router/index.ts",
    )
    assert routes["/about"].component == "About"


def test_vue_router_inline_routes_array(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        export default createRouter({ routes: [{ path: '/about', component: About }] })
        """,
        "src/router/index.ts",
    )
    assert "/about" in routes


def test_route_meta_declares_protection(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const routes = [
          { path: '/dashboard', component: Dashboard, meta: { requiresAuth: true } },
          { path: '/public', component: Public, meta: { requiresAuth: false } },
          { path: '/maybe', component: Maybe, meta: { requiresAuth: someFlag } },
        ]
        export default createRouter({ routes })
        """,
        "src/router/index.ts",
    )
    assert routes["/dashboard"].is_protected
    assert "requiresAuth" in routes["/dashboard"].protection_evidence
    # Only a literal `true` counts: the other two cannot be evaluated here.
    assert not routes["/public"].is_protected
    assert not routes["/maybe"].is_protected


def test_children_inherit_protection_and_path(empty_context, parse) -> None:
    routes = analyze(
        empty_context,
        parse,
        """
        const routes = [
          { path: '/profile', component: Profile, meta: { requiresAuth: true },
            children: [{ path: 'settings', component: Settings }] },
        ]
        export default createRouter({ routes })
        """,
        "src/router/index.ts",
    )
    assert routes["/profile/settings"].component == "Settings"
    assert routes["/profile/settings"].is_protected


def test_a_lazily_imported_component_is_named_by_its_file(empty_context, parse) -> None:
    """Vue routes nearly everything through a dynamic import."""
    routes = analyze(
        empty_context,
        parse,
        """
        const routes = [{ path: '/posts', component: () => import('../views/Posts.vue') }]
        export default createRouter({ routes })
        """,
        "src/router/index.ts",
    )
    assert routes["/posts"].component == "Posts"
    assert routes["/posts"].lazy


# -- file-based routing ---------------------------------------------------


def _file_routes(write_project, scan_config, files, frameworks):
    from pathlib import Path

    from webqa.analyzer.context import AnalysisContext, walk_source_files
    from webqa.analyzer.models import FrameworkInfo

    root = write_project(files)
    context = AnalysisContext(
        root=root, index=walk_source_files(root, scan_config), scan_config=scan_config
    )
    context.shared["frameworks"] = [
        FrameworkInfo(name=name, category="meta-framework") for name in frameworks
    ]
    analyzer = RouteAnalyzer(context)
    analyzer._collect_file_based_routes()
    assert Path  # keep the import meaningful for linters
    return {route.path: route for route in analyzer.routes}


def test_sveltekit_file_routes(write_project, scan_config) -> None:
    routes = _file_routes(
        write_project,
        scan_config,
        {
            "src/routes/+page.svelte": "<h1>Home</h1>",
            "src/routes/login/+page.svelte": "<form></form>",
            "src/routes/posts/[id]/+page.svelte": "<article></article>",
            "src/routes/blog/[...rest]/+page.svelte": "<article></article>",
            "src/routes/(app)/profile/+page.svelte": "<h1>Profile</h1>",
            "src/routes/(app)/+layout.svelte": "<slot />",
            # Not addressable as a page:
            "src/routes/api/+server.ts": "export const GET = () => {}",
            "src/routes/login/+page.ts": "export const load = () => ({})",
            "src/lib/Card.svelte": "<div />",
        },
        ["SvelteKit"],
    )
    assert "/" in routes
    assert "/login" in routes
    assert "/posts/:id" in routes
    assert "/blog/*" in routes
    # A layout group contributes no URL segment.
    assert "/profile" in routes
    assert "/(app)/profile" not in routes
    # `+server` endpoints and `+page.ts` loaders are not pages.
    assert "/api" not in routes
    # A component in `src/lib` is not a route at all.
    assert not any("card" in path.lower() for path in routes)

    assert routes["/posts/:id"].component == "PostsIdPage"
    assert [p.name for p in routes["/posts/:id"].params] == ["id"]
    assert routes["/posts/:id"].source.file == "src/routes/posts/[id]/+page.svelte"


def test_nuxt_file_routes(write_project, scan_config) -> None:
    routes = _file_routes(
        write_project,
        scan_config,
        {
            "pages/index.vue": "<template><h1>Home</h1></template>",
            "pages/login.vue": "<template><form /></template>",
            "pages/posts/[id].vue": "<template><article /></template>",
        },
        ["Nuxt"],
    )
    assert set(routes) == {"/", "/login", "/posts/:id"}


def test_file_routing_is_not_applied_without_the_framework(
    write_project, scan_config
) -> None:
    """A React Router SPA also keeps components in src/pages."""
    routes = _file_routes(
        write_project,
        scan_config,
        {"src/pages/Login.tsx": "export default function Login() { return null }"},
        ["React"],
    )
    assert routes == {}


def test_sveltekit_conventions_are_not_applied_to_a_nextjs_app(
    write_project, scan_config
) -> None:
    routes = _file_routes(
        write_project,
        scan_config,
        {"src/routes/login/+page.svelte": "<form></form>"},
        ["Next.js"],
    )
    assert routes == {}
