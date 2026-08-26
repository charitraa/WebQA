"""Backend endpoint analyzer."""

from __future__ import annotations

from webqa.analyzer.backend import BackendAnalyzer, _normalise_path
from webqa.analyzer.models import Confidence


def endpoints(project_context, write_project, files: dict[str, str]):
    context = project_context(write_project(files))
    return {(e.method, e.path): e for e in BackendAnalyzer(context).analyze()}, context


def test_fastapi_router_prefix_scoping(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "main.py": """
from fastapi import APIRouter, Depends, FastAPI
app = FastAPI()
router = APIRouter(prefix="/api/auth")

@router.post("/login")
async def login(payload: LoginRequest):
    return {}

@app.get("/api/posts/{post_id}")
async def get_post(post_id: int, user=Depends(get_current_user)):
    raise HTTPException(status_code=404)
"""
        },
    )
    assert ("POST", "/api/auth/login") in found
    # The router prefix must not leak onto routes declared on `app`.
    assert ("GET", "/api/posts/:post_id") in found
    assert found[("POST", "/api/auth/login")].request_schema == "LoginRequest"
    assert found[("GET", "/api/posts/:post_id")].auth_required is True
    assert 404 in found[("GET", "/api/posts/:post_id")].status_codes


def test_flask_route_methods(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "app.py": """
from flask import Flask
app = Flask(__name__)

@app.route("/api/items", methods=["GET", "POST"])
def items():
    return {}
"""
        },
    )
    assert ("GET", "/api/items") in found
    assert ("POST", "/api/items") in found
    assert found[("GET", "/api/items")].framework == "Flask"


def test_django_urls_and_drf_router(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "urls.py": """
from django.urls import path
from rest_framework.routers import DefaultRouter
from .views import PostViewSet, ProfileView

router = DefaultRouter()
router.register(r'posts', PostViewSet)

urlpatterns = [path('profile/<int:pk>/', ProfileView.as_view())]
""",
            "views.py": """
from rest_framework.permissions import IsAuthenticated, AllowAny

class PostViewSet(viewsets.ModelViewSet):
    serializer_class = PostSerializer
    permission_classes = [IsAuthenticated]

class ProfileView(APIView):
    permission_classes = [AllowAny]
""",
        },
    )
    assert found[("ANY", "/profile/:pk")].auth_required is False
    assert found[("DELETE", "/posts/:pk")].auth_required is True
    assert found[("DELETE", "/posts/:pk")].request_schema == "PostSerializer"
    # Router-generated CRUD is inferred, so it is not CONFIRMED.
    assert found[("DELETE", "/posts/:pk")].confidence is Confidence.LIKELY


def test_express_routes_mounts_and_auth(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "server.js": """
const express = require('express');
const app = express();
const router = express.Router();
router.get('/posts', listPosts);
router.post('/posts', requireAuth, createPost);
router.delete('/posts/:id', requireAuth, (req, res) => { res.status(204).send(); });
app.use('/api', router);
app.get('/health', (req, res) => res.status(200).json({ok: true}));
"""
        },
    )
    assert ("GET", "/api/posts") in found
    assert found[("POST", "/api/posts")].auth_required is True
    assert found[("GET", "/health")].auth_required is None
    assert 204 in found[("DELETE", "/api/posts/:id")].status_codes


def test_inline_auth_guard_inside_handler(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "server.mjs": """
const app = createApp();
app.get('/api/profile', async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  return send(res, 200, user);
});
app.get('/api/public', async (req, res) => send(res, 200, {}));
"""
        },
    )
    assert found[("GET", "/api/profile")].auth_required is True
    assert found[("GET", "/api/public")].auth_required is None


def test_laravel_is_possible_confidence(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "web.php": """<?php
Route::get('/dashboard', [DashboardController::class, 'index'])->middleware('auth');
Route::post('/login', [AuthController::class, 'login']);
"""
        },
    )
    dashboard = found[("GET", "/dashboard")]
    assert dashboard.framework == "Laravel"
    # No PHP parser is bundled, so this is never presented as certain.
    assert dashboard.confidence is Confidence.POSSIBLE
    assert dashboard.handler == "DashboardController@index"


def test_syntax_error_is_warned_not_raised(project_context, write_project) -> None:
    _, context = endpoints(project_context, write_project, {"broken.py": "def f(:\n"})
    assert any(w.scope == "backend" for w in context.warnings)


def test_path_normalisation_across_frameworks() -> None:
    assert _normalise_path("/posts/<int:pk>/") == "/posts/:pk"
    assert _normalise_path("/items/{item_id}") == "/items/:item_id"
    assert _normalise_path("^posts/(?P<pk>[0-9]+)/$") == "/posts/:pk"
    assert _normalise_path("//a//b/") == "/a/b"


# -- Go -------------------------------------------------------------------

GO_MAIN = """package main

import "net/http"

func main() {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", healthHandler)
	mux.HandleFunc("/legacy", legacyHandler)

	r := gin.Default()
	r.GET("/api/posts", listPosts)
	r.POST("/api/posts", createPost)
	r.DELETE("/api/posts/:id", deletePost)
	r.GET("/api/admin/users", AuthMiddleware(listUsers))

	g := mux.NewRouter()
	g.HandleFunc("/api/users/{id}", getUser).Methods("GET", "PUT")

	resp, _ := client.Get("https://example.com/not-a-route")
	_ = resp
}
"""


def test_go_router_registrations(project_context, write_project) -> None:
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})

    assert ("GET", "/api/posts") in found
    assert ("POST", "/api/posts") in found
    assert ("DELETE", "/api/posts/:id") in found
    assert found[("GET", "/api/posts")].handler == "listPosts"
    assert found[("GET", "/api/posts")].confidence is Confidence.LIKELY


def test_go_122_method_prefixed_pattern(project_context, write_project) -> None:
    """Go 1.22's ServeMux accepts "GET /health" as one string."""
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})
    assert ("GET", "/health") in found
    # Without a verb in the pattern, the method is genuinely unknown.
    assert ("ANY", "/legacy") in found


def test_gorilla_methods_chain(project_context, write_project) -> None:
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})
    assert ("GET", "/api/users/:id") in found
    assert ("PUT", "/api/users/:id") in found
    assert found[("GET", "/api/users/:id")].framework == "gorilla/mux"


def test_go_brace_params_become_colon_params(project_context, write_project) -> None:
    """Every framework reports one path shape, so calls can be matched to them."""
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})
    assert not any("{" in path for _, path in found)


def test_go_auth_middleware_does_not_leak_to_the_next_route(
    project_context, write_project
) -> None:
    """A window of following text would mark open endpoints protected."""
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})
    assert found[("GET", "/api/admin/users")].auth_required
    assert found[("GET", "/api/admin/users")].handler == "listUsers"
    for key in (("GET", "/api/posts"), ("POST", "/api/posts"), ("DELETE", "/api/posts/:id")):
        assert not found[key].auth_required, key


def test_a_go_http_client_call_is_not_a_route(project_context, write_project) -> None:
    found, _ = endpoints(project_context, write_project, {"main.go": GO_MAIN})
    assert not any("example.com" in path for _, path in found)


# -- Rails ----------------------------------------------------------------

RAILS_ROUTES = """Rails.application.routes.draw do
  get '/health', to: 'health#show'
  post '/login', to: 'sessions#create'

  namespace :api do
    resources :posts
    resource :profile
    get '/stats', to: 'stats#index'
  end

  delete '/logout', to: 'sessions#destroy'
end
"""


def test_rails_verbs_and_namespaces(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context, write_project, {"config/routes.rb": RAILS_ROUTES}
    )
    assert ("GET", "/health") in found
    assert ("POST", "/login") in found
    assert ("DELETE", "/logout") in found
    # A namespace prefixes everything declared inside it, and only that.
    assert ("GET", "/api/stats") in found
    assert ("GET", "/stats") not in found


def test_rails_namespace_closes_at_its_end(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context, write_project, {"config/routes.rb": RAILS_ROUTES}
    )
    assert ("DELETE", "/logout") in found
    assert ("DELETE", "/api/logout") not in found


def test_rails_controller_action_survives_comment_stripping(
    project_context, write_project
) -> None:
    """`to: 'sessions#create'` puts a `#` inside a string, not a comment."""
    found, _ = endpoints(
        project_context, write_project, {"config/routes.rb": RAILS_ROUTES}
    )
    assert found[("POST", "/login")].handler == "sessions#create"
    assert found[("GET", "/health")].handler == "health#show"


def test_rails_real_comments_are_still_stripped(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "config/routes.rb": (
                "Rails.application.routes.draw do\n"
                "  # get '/commented', to: 'x#y'\n"
                "  get '/live', to: 'live#show'  # a trailing note\n"
                "end\n"
            )
        },
    )
    assert ("GET", "/live") in found
    assert ("GET", "/commented") not in found


def test_rails_resources_generates_the_rest_surface(
    project_context, write_project
) -> None:
    found, _ = endpoints(
        project_context, write_project, {"config/routes.rb": RAILS_ROUTES}
    )
    for key in (
        ("GET", "/api/posts"),
        ("POST", "/api/posts"),
        ("GET", "/api/posts/:id"),
        ("PATCH", "/api/posts/:id"),
        ("DELETE", "/api/posts/:id"),
    ):
        assert key in found, key
    # Generated, not written down, so it is not Confirmed.
    assert found[("GET", "/api/posts/:id")].confidence is Confidence.LIKELY


def test_rails_singular_resource_has_no_id(project_context, write_project) -> None:
    found, _ = endpoints(
        project_context, write_project, {"config/routes.rb": RAILS_ROUTES}
    )
    assert ("GET", "/api/profile") in found
    assert ("GET", "/api/profile/:id") not in found


def test_a_ruby_file_that_is_not_routes_rb_is_ignored(
    project_context, write_project
) -> None:
    """`get` in a controller is an action or an HTTP call, not a route."""
    found, _ = endpoints(
        project_context,
        write_project,
        {"app/controllers/posts_controller.rb": "get '/not-a-route', to: 'x#y'\n"},
    )
    assert found == {}


# -- Spring ---------------------------------------------------------------

SPRING_CONTROLLER = """package com.example;

@RestController
@RequestMapping("/api/users")
public class UserController {

    @GetMapping
    public List<User> list() { return service.all(); }

    @GetMapping("/{id}")
    public User get(@PathVariable Long id) { return service.find(id); }

    @PostMapping(value = "/", consumes = "application/json")
    public User create(@RequestBody User user) { return service.save(user); }

    @PreAuthorize("hasRole('ADMIN')")
    @DeleteMapping("/{id}")
    public void delete(@PathVariable Long id) { service.delete(id); }

    @RequestMapping(value = "/search", method = RequestMethod.GET)
    public List<User> search(String q) { return service.search(q); }
}
"""


def test_spring_class_mapping_prefixes_each_method(
    project_context, write_project
) -> None:
    found, _ = endpoints(
        project_context, write_project, {"UserController.java": SPRING_CONTROLLER}
    )
    assert ("GET", "/api/users") in found
    assert ("GET", "/api/users/:id") in found
    assert ("POST", "/api/users") in found
    assert ("DELETE", "/api/users/:id") in found
    assert found[("GET", "/api/users")].handler == "list"


def test_spring_request_mapping_reads_its_method_attribute(
    project_context, write_project
) -> None:
    found, _ = endpoints(
        project_context, write_project, {"UserController.java": SPRING_CONTROLLER}
    )
    assert ("GET", "/api/users/search") in found


def test_spring_preauthorize_applies_only_to_its_own_handler(
    project_context, write_project
) -> None:
    """The annotation block above a method is its own; neighbours are not covered."""
    found, _ = endpoints(
        project_context, write_project, {"UserController.java": SPRING_CONTROLLER}
    )
    assert found[("DELETE", "/api/users/:id")].auth_required
    assert "@PreAuthorize" in found[("DELETE", "/api/users/:id")].auth_evidence
    for key in (("POST", "/api/users"), ("GET", "/api/users/search"), ("GET", "/api/users")):
        assert not found[key].auth_required, key


def test_spring_class_level_security_covers_every_method(
    project_context, write_project
) -> None:
    found, _ = endpoints(
        project_context,
        write_project,
        {
            "AdminController.java": (
                "@RestController\n"
                '@PreAuthorize("hasRole(\'ADMIN\')")\n'
                '@RequestMapping("/api/admin")\n'
                "public class AdminController {\n"
                '    @GetMapping("/stats")\n'
                "    public Stats stats() { return s; }\n"
                "}\n"
            )
        },
    )
    assert found[("GET", "/api/admin/stats")].auth_required


def test_spring_media_types_are_not_mistaken_for_paths(
    project_context, write_project
) -> None:
    found, _ = endpoints(
        project_context, write_project, {"UserController.java": SPRING_CONTROLLER}
    )
    assert not any("application/json" in path for _, path in found)
