"""Client-side API call analyzer."""

from __future__ import annotations

from webqa.analyzer.api import ApiAnalyzer
from webqa.analyzer.models import Confidence


def analyze(context, parse, source: str, filename: str = "src/api/client.ts"):
    return ApiAnalyzer(context)._analyze_file(parse(source, filename))


def by_url(calls):
    return {(c.method, c.url_template): c for c in calls}


def test_fetch_with_method_and_body(empty_context, parse) -> None:
    calls = analyze(
        empty_context,
        parse,
        """
        export async function login(email, password) {
          try {
            const res = await fetch("/api/auth/login", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ email, password }),
            });
            if (!res.ok) throw new Error("bad");
            return res.json();
          } catch (e) { console.error(e); }
        }
        """,
    )
    call = by_url(calls)[("POST", "/api/auth/login")]
    assert call.client == "fetch"
    assert call.body_fields == ["email", "password"]
    assert call.enclosing_function == "login"
    assert call.has_error_handling
    assert call.url_confidence is Confidence.CONFIRMED


def test_fetch_defaults_to_get(empty_context, parse) -> None:
    call = analyze(empty_context, parse, 'const p = fetch("/api/posts");')[0]
    assert call.method == "GET"
    assert call.method_confidence is Confidence.LIKELY


def test_axios_instance_base_url_is_applied(empty_context, parse) -> None:
    calls = by_url(
        analyze(
            empty_context,
            parse,
            """
            import axios from "axios";
            const api = axios.create({ baseURL: "/api" });
            export const listPosts = () => api.get("/posts");
            export const updatePost = (id, data) => api.put(`/posts/${id}`, { title: data.title });
            """,
        )
    )
    assert calls[("GET", "/api/posts")].client == "axios"
    update = calls[("PUT", "/api/posts/:id")]
    assert update.dynamic_segments == ["id"]
    assert update.body_fields == ["title"]
    assert update.url_confidence is Confidence.LIKELY


def test_interceptor_auth_applies_to_axios_not_fetch(empty_context, parse) -> None:
    calls = by_url(
        analyze(
            empty_context,
            parse,
            """
            import axios from "axios";
            const api = axios.create({ baseURL: "/api" });
            api.interceptors.request.use((c) => { c.headers.Authorization = `Bearer ${token}`; return c; });
            export const me = () => api.get("/me");
            export const ping = () => fetch("/api/ping");
            """,
        )
    )
    assert calls[("GET", "/api/me")].sends_auth
    assert not calls[("GET", "/api/ping")].sends_auth


def test_explicit_auth_header_is_detected(empty_context, parse) -> None:
    call = analyze(
        empty_context,
        parse,
        'const r = fetch("/api/me", { headers: { Authorization: `Bearer ${t}` } });',
    )[0]
    assert call.sends_auth
    assert "authorization" in call.auth_evidence.lower()


def test_url_wrapper_prefix_is_resolved(empty_context, parse) -> None:
    """The common `request()` helper must not lose the /api prefix."""
    calls = by_url(
        analyze(
            empty_context,
            parse,
            """
            const BASE_URL = "/api";
            async function request(path, options = {}) {
              return fetch(`${BASE_URL}${path}`, options);
            }
            export const login = () => request("/auth/login", { method: "POST" });
            export const listPosts = () => request("/posts");
            """,
        )
    )
    assert ("POST", "/api/auth/login") in calls
    assert ("GET", "/api/posts") in calls
    # The template inside the wrapper is not itself an endpoint.
    assert not any("BASE_URL" in url for _, url in calls)


def test_non_http_first_arguments_are_ignored(empty_context, parse) -> None:
    calls = analyze(
        empty_context,
        parse,
        """
        const style = fetch("/assets/app.css");
        const mod = fetch("./module.js");
        """,
    )
    assert calls == []


def test_dynamic_url_is_marked_unknown_not_guessed(empty_context, parse) -> None:
    call = analyze(empty_context, parse, "const r = fetch(buildUrl(kind));")[0]
    assert call.url_confidence is Confidence.UNKNOWN
    assert "buildUrl" in call.url_template


def test_dynamic_method_is_marked_unknown(empty_context, parse) -> None:
    call = analyze(empty_context, parse, 'const r = fetch("/api/x", { method: verb });')[0]
    assert call.method_confidence is Confidence.UNKNOWN


def test_missing_error_handling_is_reported(empty_context, parse) -> None:
    call = analyze(empty_context, parse, 'export const go = () => fetch("/api/x");')[0]
    assert call.has_error_handling is False
