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
