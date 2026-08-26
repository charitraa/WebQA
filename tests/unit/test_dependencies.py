"""Dependency graph -- the UI -> source -> network chain."""

from __future__ import annotations

from webqa.analyzer.api import ApiAnalyzer
from webqa.analyzer.backend import BackendAnalyzer
from webqa.analyzer.components import ComponentAnalyzer
from webqa.analyzer.dependencies import DependencyAnalyzer, _paths_match
from webqa.analyzer.elements import ElementAnalyzer
from webqa.analyzer.forms import FormAnalyzer
from webqa.analyzer.models import Confidence
from webqa.analyzer.routes import RouteAnalyzer

PROJECT = {
    "src/api/client.ts": """
const BASE_URL = "/api";
async function request(path, options = {}) {
  return fetch(`${BASE_URL}${path}`, options);
}
export function deletePost(id) {
  return request(`/posts/${id}`, { method: "DELETE" });
}
export function listPosts() {
  return request("/posts");
}
""",
    "src/components/DeletePostButton.tsx": """
export default function DeletePostButton({ post, onDelete }) {
  return <button type="button" onClick={onDelete}>Delete</button>;
}
""",
    "src/pages/Posts.tsx": """
import { deletePost, listPosts } from "../api/client";
import DeletePostButton from "../components/DeletePostButton";

export default function Posts() {
  const handleDelete = async (id) => { await deletePost(id); };
  return <div>{posts.map((p) => <DeletePostButton post={p} onDelete={handleDelete} />)}</div>;
}
""",
    "server.js": """
const app = express();
app.delete('/api/posts/:id', requireAuth, remove);
app.get('/api/posts', requireAuth, list);
""",
}


def build_graph(context):
    routes = RouteAnalyzer(context).analyze()
    components = ComponentAnalyzer(context).analyze()
    forms = FormAnalyzer(context).analyze()
    elements = ElementAnalyzer(context).analyze()
    api_calls = ApiAnalyzer(context).analyze()
    endpoints = BackendAnalyzer(context).analyze()
    graph = DependencyAnalyzer(context).build(
        routes, components, forms, elements, api_calls, endpoints
    )
    return graph


def find(graph, kind: str, needle: str):
    return next(n for n in graph.nodes if n.kind == kind and needle in n.label)


def test_button_to_endpoint_chain(project_context, write_project) -> None:
    """The chain from the spec: button -> handler -> api client -> endpoint."""
    graph = build_graph(project_context(write_project(PROJECT)))

    button = find(graph, "element", 'button "Delete"')
    handlers = graph.neighbours(button.id, "handles")
    assert handlers, "button must link to its handler"

    # The child's `onDelete` prop resolves to the parent's `handleDelete`.
    parent_handlers = [t for h in handlers for t in graph.neighbours(h, "calls")]
    parent = next(graph.node(h) for h in parent_handlers if "handleDelete" in graph.node(h).label)
    assert parent.source.file == "src/pages/Posts.tsx"

    api_nodes = [graph.node(t) for t in graph.neighbours(parent.id, "calls")]
    delete_call = next(n for n in api_nodes if n.label == "DELETE /api/posts/:id")

    served = [graph.node(t) for t in graph.neighbours(delete_call.id, "serves")]
    assert any(n.label == "DELETE /api/posts/:id" and n.source.file == "server.js" for n in served)


def test_cross_file_imports_are_followed(project_context, write_project) -> None:
    graph = build_graph(project_context(write_project(PROJECT)))
    handler = find(graph, "handler", "handleDelete")
    evidence = [
        e.evidence
        for e in graph.edges
        if e.source_id == handler.id and e.relation == "calls" and e.evidence
    ]
    assert any("deletePost()" in text for text in evidence)


def test_method_mismatch_is_possible_not_confirmed(project_context, write_project) -> None:
    """A client PUT against a PATCH-only endpoint is a real contract bug."""
    graph = build_graph(
        project_context(
            write_project(
                {
                    "src/api.ts": 'export const save = () => fetch("/api/profile", { method: "PUT" });',
                    "server.js": "const app = express();\napp.patch('/api/profile', save);\n",
                }
            )
        )
    )
    edge = next(e for e in graph.edges if e.relation == "serves")
    assert edge.confidence is Confidence.POSSIBLE


def test_unmatched_call_creates_no_serves_edge(project_context, write_project) -> None:
    graph = build_graph(
        project_context(
            write_project({"src/api.ts": 'export const x = () => fetch("/api/nothing");'})
        )
    )
    assert [e for e in graph.edges if e.relation == "serves"] == []


def test_route_links_to_its_component(project_context, write_project) -> None:
    graph = build_graph(
        project_context(
            write_project(
                {
                    "src/App.tsx": 'const A = () => <Route path="/posts" element={<Posts />} />;',
                    "src/pages/Posts.tsx": "export default function Posts(){ return <div/>; }",
                }
            )
        )
    )
    route = find(graph, "route", "/posts")
    assert any(graph.node(t).label == "Posts" for t in graph.neighbours(route.id, "routes_to"))


def test_path_matching_treats_params_as_wildcards() -> None:
    assert _paths_match("/api/posts/:id", "/api/posts/:pk")
    assert _paths_match("/api/posts/5", "/api/posts/:id")
    assert not _paths_match("/api/posts", "/api/users")
    assert not _paths_match("/api/posts", "/api/posts/:id")


# -- path aliases ---------------------------------------------------------


def test_sveltekit_lib_alias_is_followed(write_project, project_context) -> None:
    """`$lib` is SvelteKit's own alias, so the chain must not stop at it."""
    root = write_project(
        {
            "src/lib/api.ts": """
            export async function deletePost(id) {
              return fetch(`/api/posts/${id}`, { method: 'DELETE' })
            }
            """,
            "src/routes/posts/[id]/+page.svelte": """<script>
              import { deletePost } from '$lib/api'
              async function onDelete() { await deletePost(1) }
            </script>
            <button on:click={onDelete}>Delete</button>
            """,
        }
    )
    graph = _build_graph(project_context(root))
    assert _has_call_edge(graph, "onDelete", "DELETE /api/posts/:id")


def test_tsconfig_path_aliases_are_followed(write_project, project_context) -> None:
    root = write_project(
        {
            "tsconfig.json": """{
              // a comment, which tsconfig allows and json does not
              "compilerOptions": {
                "baseUrl": ".",
                "paths": { "@/*": ["src/*"] },
              }
            }""",
            "src/api/client.ts": """
            export async function login(email, password) {
              return fetch('/api/auth/login', { method: 'POST' })
            }
            """,
            "src/views/Login.vue": """<template>
              <form @submit.prevent="onSubmit"><button type="submit">Go</button></form>
            </template>
            <script setup>
            import { login } from '@/api/client'
            async function onSubmit() { await login('a', 'b') }
            </script>
            """,
        }
    )
    graph = _build_graph(project_context(root))
    assert _has_call_edge(graph, "onSubmit", "POST /api/auth/login")


def test_an_undeclared_alias_is_not_guessed(write_project, project_context) -> None:
    """Without a tsconfig saying so, `@/` maps to nothing."""
    root = write_project(
        {
            "src/api/client.ts": "export async function login() { return fetch('/api/auth/login', { method: 'POST' }) }",
            "src/views/Login.vue": """<template><button @click="onSubmit">Go</button></template>
            <script setup>
            import { login } from '@/api/client'
            async function onSubmit() { await login() }
            </script>
            """,
        }
    )
    graph = _build_graph(project_context(root))
    assert not _has_call_edge(graph, "onSubmit", "POST /api/auth/login")


def _build_graph(context):
    from webqa.analyzer.api import ApiAnalyzer
    from webqa.analyzer.backend import BackendAnalyzer
    from webqa.analyzer.components import ComponentAnalyzer
    from webqa.analyzer.dependencies import DependencyAnalyzer
    from webqa.analyzer.elements import ElementAnalyzer
    from webqa.analyzer.forms import FormAnalyzer
    from webqa.analyzer.routes import RouteAnalyzer
    from webqa.analyzer.templates import SFCAnalyzer

    routes = RouteAnalyzer(context).analyze()
    components = ComponentAnalyzer(context).analyze()
    forms = FormAnalyzer(context).analyze()
    elements = ElementAnalyzer(context).analyze()
    sfc = SFCAnalyzer(context).analyze()
    components += sfc.components
    forms += sfc.forms
    elements += sfc.elements
    api_calls = ApiAnalyzer(context).analyze()
    endpoints = BackendAnalyzer(context).analyze()
    return DependencyAnalyzer(context).build(
        routes, components, forms, elements, api_calls, endpoints
    )


def _has_call_edge(graph, handler: str, api: str) -> bool:
    return any(
        str(edge.relation) == "calls"
        and handler in edge.source_id
        and api.split()[0].lower() in edge.target_id.lower()
        for edge in graph.edges
    )
