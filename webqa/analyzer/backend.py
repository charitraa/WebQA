"""Server-side endpoint discovery.

Python backends are parsed with the standard :mod:`ast` module; Express is
parsed with tree-sitter. Laravel is matched textually because no PHP parser is
bundled, and its results are therefore recorded at ``POSSIBLE`` confidence.

Adding a framework means adding one ``_scan_*`` method plus an entry in
:data:`BACKEND_SCANNERS` -- no other module needs to change.
"""

from __future__ import annotations

import ast
import re

from webqa.analyzer.context import AnalysisContext, SourceFile
from webqa.analyzer.models import ApiEndpoint, Confidence, SourceRef
from webqa.analyzer.tsparse import (
    ParsedFile,
    iter_calls,
    static_string,
    template_pattern,
)

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

DJANGO_AUTH_MARKERS = (
    "IsAuthenticated",
    "IsAdminUser",
    "login_required",
    "permission_required",
    "LoginRequiredMixin",
    "PermissionRequiredMixin",
    "TokenAuthentication",
    "SessionAuthentication",
)
FASTAPI_AUTH_MARKERS = (
    "get_current_user",
    "current_user",
    "require_auth",
    "oauth2_scheme",
    "HTTPBearer",
    "verify_token",
    "authenticate",
)
EXPRESS_AUTH_MARKERS = re.compile(
    r"^(?:auth|authenticate|authorize|requireAuth|requiresAuth|isAuthenticated|protect|"
    r"ensureAuth|verifyToken|checkAuth|jwtGuard|passport)", re.IGNORECASE
)

_STATUS_RE = re.compile(r"\b(?:HTTP_)?(\d{3})\b")


class BackendAnalyzer:
    scope = "backend"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> list[ApiEndpoint]:
        endpoints: list[ApiEndpoint] = []
        for source in self.context.index.files:
            scanner = BACKEND_SCANNERS.get(source.suffix)
            if scanner is None:
                continue
            try:
                endpoints.extend(scanner(self, source))
            except SyntaxError as exc:
                self.context.warn(
                    self.scope, f"could not parse backend source: {exc}", source.rel_path
                )
            except Exception as exc:  # noqa: BLE001
                self.context.warn(
                    self.scope, f"endpoint extraction failed: {exc}", source.rel_path
                )
        return _dedupe(endpoints)

    # -- Python: Django / DRF / FastAPI / Flask ---------------------------

    def _scan_python(self, source: SourceFile) -> list[ApiEndpoint]:
        text = source.text()
        if not text.strip():
            return []
        tree = ast.parse(text, filename=source.rel_path)
        endpoints: list[ApiEndpoint] = []
        endpoints.extend(self._scan_python_decorators(tree, source, text))
        if source.path.name in {"urls.py", "urlpatterns.py"} or "urlpatterns" in text:
            endpoints.extend(self._scan_django_urls(tree, source, text))
        return endpoints

    def _scan_python_decorators(
        self, tree: ast.Module, source: SourceFile, text: str
    ) -> list[ApiEndpoint]:
        """FastAPI (``@router.get``) and Flask (``@app.route``) decorators."""
        endpoints: list[ApiEndpoint] = []
        router_prefixes = _fastapi_router_prefixes(tree)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                func = decorator.func
                if not isinstance(func, ast.Attribute):
                    continue
                attribute = func.attr.lower()
                owner = _attr_root(func)

                path_arg = decorator.args[0] if decorator.args else None
                path_value = _literal_str(path_arg)
                if path_value is None:
                    continue

                methods: list[str] = []
                framework = ""
                if attribute in HTTP_METHODS:
                    methods = [attribute.upper()]
                    framework = "FastAPI" if owner in {"app", "router", "api"} else "FastAPI"
                elif attribute in {"route", "add_url_rule"}:
                    framework = "Flask"
                    methods = _literal_str_list(
                        _keyword(decorator, "methods")
                    ) or ["GET"]
                    methods = [m.upper() for m in methods]
                else:
                    continue

                # An APIRouter prefix applies only to that router's own
                # decorators -- never to routes declared straight on `app`.
                full_path = _join_path(router_prefixes.get(owner, ""), path_value)
                auth, auth_evidence = _python_auth(node, FASTAPI_AUTH_MARKERS)
                body = ast.get_source_segment(text, node) or ""
                for method in methods:
                    endpoints.append(
                        ApiEndpoint(
                            method=method,
                            path=_normalise_path(full_path),
                            framework=framework,
                            source=SourceRef(
                                file=source.rel_path, line=node.lineno, symbol=node.name
                            ),
                            handler=node.name,
                            auth_required=auth,
                            auth_evidence=auth_evidence,
                            status_codes=_status_codes(body),
                            request_schema=_fastapi_body_schema(node),
                            confidence=Confidence.CONFIRMED,
                        )
                    )
        return endpoints

    def _scan_django_urls(
        self, tree: ast.Module, source: SourceFile, text: str
    ) -> list[ApiEndpoint]:
        """``path()`` / ``re_path()`` entries and DRF router registrations."""
        endpoints: list[ApiEndpoint] = []
        drf_views = self._drf_view_index()

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = _call_name(node)

            if func_name in {"path", "re_path", "url"} and node.args:
                route = _literal_str(node.args[0])
                if route is None:
                    continue
                target = node.args[1] if len(node.args) > 1 else None
                if isinstance(target, ast.Call) and _call_name(target) == "include":
                    continue  # mount points are expanded via the included module
                handler = _handler_name(target)
                view_info = drf_views.get(handler or "", {})
                endpoints.append(
                    ApiEndpoint(
                        method="ANY",
                        path=_normalise_path("/" + route),
                        framework="Django",
                        source=SourceRef(
                            file=source.rel_path, line=node.lineno, symbol=handler
                        ),
                        handler=handler,
                        auth_required=view_info.get("auth"),
                        auth_evidence=view_info.get("auth_evidence"),
                        status_codes=view_info.get("status_codes", []),
                        request_schema=view_info.get("serializer"),
                        confidence=Confidence.CONFIRMED,
                    )
                )

            elif func_name and func_name.endswith("register") and len(node.args) >= 2:
                prefix = _literal_str(node.args[0])
                if prefix is None:
                    continue
                viewset = _handler_name(node.args[1])
                view_info = drf_views.get(viewset or "", {})
                base = _normalise_path("/" + prefix.strip("^$/"))
                # DRF routers generate a standard CRUD surface.
                for method, suffix in (
                    ("GET", ""),
                    ("POST", ""),
                    ("GET", "/:pk"),
                    ("PUT", "/:pk"),
                    ("PATCH", "/:pk"),
                    ("DELETE", "/:pk"),
                ):
                    endpoints.append(
                        ApiEndpoint(
                            method=method,
                            path=_normalise_path(base + suffix),
                            framework="Django REST Framework",
                            source=SourceRef(
                                file=source.rel_path, line=node.lineno, symbol=viewset
                            ),
                            handler=viewset,
                            auth_required=view_info.get("auth"),
                            auth_evidence=view_info.get("auth_evidence"),
                            status_codes=view_info.get("status_codes", []),
                            request_schema=view_info.get("serializer"),
                            # Router-generated routes are inferred, not written.
                            confidence=Confidence.LIKELY,
                        )
                    )
        return endpoints

    def _drf_view_index(self) -> dict[str, dict]:
        """Index Django/DRF view classes so URL entries can be enriched."""
        cached = self.context.shared.get("drf_views")
        if cached is not None:
            return cached

        index: dict[str, dict] = {}
        for source in self.context.index.files_with_suffix(".py"):
            text = source.text()
            if "class " not in text:
                continue
            try:
                tree = ast.parse(text, filename=source.rel_path)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                body_text = ast.get_source_segment(text, node) or ""
                auth, evidence = _python_auth(node, DJANGO_AUTH_MARKERS)
                index[node.name] = {
                    "auth": auth,
                    "auth_evidence": evidence,
                    "status_codes": _status_codes(body_text),
                    "serializer": _assigned_name(node, "serializer_class"),
                }
        self.context.shared["drf_views"] = index
        return index

    # -- JavaScript: Express / Fastify / Koa ------------------------------

    def _scan_javascript(self, source: SourceFile) -> list[ApiEndpoint]:
        parsed = self.context.index.get_parsed(source)
        if parsed is None:
            return []
        text = source.text()
        if not re.search(r"\b(?:express|fastify|@nestjs|koa)\b", text) and not re.search(
            r"\b(?:app|router)\.(?:get|post|put|patch|delete)\s*\(", text
        ):
            return []

        mounts = _express_mounts(parsed)
        endpoints: list[ApiEndpoint] = []
        for call in iter_calls(parsed.root, parsed):
            method = call.method_name.lower()
            if method not in HTTP_METHODS or not call.object_name:
                continue
            if call.object_name.lower() not in {"app", "router", "server", "api", "routes"}:
                continue
            if not call.arguments:
                continue
            path_value, _ = template_pattern(call.arguments[0], parsed)
            if path_value is None or not path_value.startswith("/"):
                continue

            handlers = [parsed.text(a) for a in call.arguments[1:]]
            middleware = next(
                (h for h in handlers if EXPRESS_AUTH_MARKERS.match(h.strip())), None
            )
            parent = call.node.parent
            body_text = parsed.text(parent) if parent is not None else parsed.text(call.node)

            if middleware:
                auth_evidence = f"route middleware {middleware}"
            else:
                # Many handlers guard inline (`const user = requireAuth(req, res)`)
                # instead of registering middleware; that is still a real check.
                inline = _inline_auth_call(handlers)
                auth_evidence = f"handler calls {inline}()" if inline else None

            endpoints.append(
                ApiEndpoint(
                    method=method.upper(),
                    path=_normalise_path(
                        _join_path(mounts.get(call.object_name, ""), path_value)
                    ),
                    framework="Express",
                    source=parsed.ref(call.node),
                    handler=_express_handler_name(handlers),
                    auth_required=True if auth_evidence else None,
                    auth_evidence=auth_evidence,
                    status_codes=_express_status_codes(body_text),
                    confidence=Confidence.CONFIRMED,
                )
            )
        return endpoints

    # -- PHP: Laravel ------------------------------------------------------

    def _scan_php(self, source: SourceFile) -> list[ApiEndpoint]:
        """Laravel routes. Text-matched: no PHP parser is bundled."""
        text = source.text()
        if "Route::" not in text:
            return []
        endpoints: list[ApiEndpoint] = []
        pattern = re.compile(
            r"Route::(get|post|put|patch|delete|any|match)\s*\(\s*['\"]([^'\"]+)['\"]",
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            method = match.group(1).upper()
            path = match.group(2)
            line = text.count("\n", 0, match.start()) + 1
            tail = text[match.end() : match.end() + 400]
            endpoints.append(
                ApiEndpoint(
                    method="ANY" if method in {"ANY", "MATCH"} else method,
                    path=_normalise_path("/" + path.lstrip("/")),
                    framework="Laravel",
                    source=SourceRef(file=source.rel_path, line=line),
                    handler=_laravel_handler(tail),
                    auth_required=("auth" in tail[:200].lower()) or None,
                    auth_evidence=(
                        "route declares auth middleware" if "auth" in tail[:200].lower() else None
                    ),
                    confidence=Confidence.POSSIBLE,
                )
            )
        return endpoints


BACKEND_SCANNERS = {
    ".py": BackendAnalyzer._scan_python,
    ".js": BackendAnalyzer._scan_javascript,
    ".mjs": BackendAnalyzer._scan_javascript,
    ".cjs": BackendAnalyzer._scan_javascript,
    ".ts": BackendAnalyzer._scan_javascript,
    ".php": BackendAnalyzer._scan_php,
}


# -- Python AST helpers ---------------------------------------------------


def _literal_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _literal_str_list(node: ast.AST | None) -> list[str]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [v for v in (_literal_str(e) for e in node.elts) if v]
    single = _literal_str(node)
    return [single] if single else []


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _attr_root(node: ast.Attribute) -> str:
    current: ast.AST = node.value
    while isinstance(current, ast.Attribute):
        current = current.value
    return current.id if isinstance(current, ast.Name) else ""


def _handler_name(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
            # `MyView.as_view()` -> `MyView`
            return _handler_name(func.value)
        return _call_name(node)
    return None


def _assigned_name(node: ast.ClassDef, attribute: str) -> str | None:
    for statement in node.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id == attribute:
                    return _handler_name(statement.value) or _literal_str(statement.value)
    return None


def _python_auth(node: ast.AST, markers: tuple[str, ...]) -> tuple[bool | None, str | None]:
    """Look for auth markers in decorators, bases and class attributes."""
    decorators = getattr(node, "decorator_list", []) or []
    for decorator in decorators:
        name = _handler_name(decorator) or ""
        for marker in markers:
            if marker in name or marker in ast.dump(decorator):
                return True, f"decorator @{name or marker}"

    for base in getattr(node, "bases", []) or []:
        name = _handler_name(base) or ""
        for marker in markers:
            if marker in name:
                return True, f"base class {name}"

    for statement in getattr(node, "body", []) or []:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in {
                    "permission_classes",
                    "authentication_classes",
                }:
                    dumped = ast.dump(statement.value)
                    if "AllowAny" in dumped:
                        return False, f"{target.id} = AllowAny"
                    for marker in markers:
                        if marker in dumped:
                            return True, f"{target.id} includes {marker}"
                    return True, f"{target.id} is set"

    # FastAPI: `user = Depends(get_current_user)` in the signature.
    arguments = getattr(node, "args", None)
    if isinstance(arguments, ast.arguments):
        defaults = list(arguments.defaults) + [d for d in arguments.kw_defaults if d]
        for default in defaults:
            dumped = ast.dump(default)
            if "Depends" in dumped:
                for marker in markers:
                    if marker in dumped:
                        return True, f"Depends({marker})"
    return None, None


def _status_codes(text: str) -> list[int]:
    codes: set[int] = set()
    for match in _STATUS_RE.finditer(text):
        value = int(match.group(1))
        if 100 <= value <= 599:
            codes.add(value)
    return sorted(codes)


def _express_status_codes(text: str) -> list[int]:
    codes: set[int] = set()
    for match in re.finditer(r"\.status\s*\(\s*(\d{3})\s*\)|statusCode\s*[:=]\s*(\d{3})", text):
        value = int(match.group(1) or match.group(2))
        if 100 <= value <= 599:
            codes.add(value)
    return sorted(codes)


def _fastapi_router_prefixes(tree: ast.Module) -> dict[str, str]:
    """Map each ``APIRouter(prefix=...)`` variable to its prefix.

    Keyed by variable name so ``@router.get`` picks up the prefix while
    ``@app.get`` in the same module does not.
    """
    prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        if _call_name(node.value) != "APIRouter":
            continue
        prefix = _literal_str(_keyword(node.value, "prefix")) or ""
        for target in node.targets:
            if isinstance(target, ast.Name):
                prefixes[target.id] = prefix
    return prefixes


def _fastapi_body_schema(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """The Pydantic model annotating the request body, if any."""
    for argument in list(node.args.args) + list(node.args.kwonlyargs):
        annotation = argument.annotation
        if annotation is None:
            continue
        name = _handler_name(annotation)
        if name and name[0].isupper() and name not in {"Request", "Response", "BackgroundTasks"}:
            return name
    return None


def _express_mounts(parsed: ParsedFile) -> dict[str, str]:
    """``app.use('/api', router)`` -- the prefix a router is mounted under."""
    mounts: dict[str, str] = {}
    for call in iter_calls(parsed.root, parsed):
        if call.method_name != "use" or len(call.arguments) < 2:
            continue
        prefix = static_string(call.arguments[0], parsed)
        if not prefix or not prefix.startswith("/"):
            continue
        for argument in call.arguments[1:]:
            name = parsed.text(argument).strip()
            if name.isidentifier():
                mounts[name] = prefix
    return mounts


def _inline_auth_call(handlers: list[str]) -> str | None:
    """Find an auth guard invoked inside a handler body."""
    for text in handlers:
        for match in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\(", text):
            name = match.group(1)
            if EXPRESS_AUTH_MARKERS.match(name):
                return name
    return None


def _express_handler_name(handlers: list[str]) -> str | None:
    """The last named middleware. Inline arrow handlers have no name."""
    for text in reversed(handlers):
        name = text.split("(")[0].strip()
        if name.isidentifier():
            return name
    return None


def _laravel_handler(tail: str) -> str | None:
    match = re.search(r"\[\s*([A-Za-z_\\]+)::class\s*,\s*['\"]([^'\"]+)['\"]", tail)
    if match:
        return f"{match.group(1).split(chr(92))[-1]}@{match.group(2)}"
    match = re.search(r"['\"]([A-Za-z_\\]+@[A-Za-z_]+)['\"]", tail)
    return match.group(1) if match else None


# -- shared ---------------------------------------------------------------


def _join_path(prefix: str, path: str) -> str:
    if not prefix:
        return path
    return prefix.rstrip("/") + "/" + path.lstrip("/")


def _normalise_path(path: str) -> str:
    """Normalise a server path and translate framework param syntax to ``:name``."""
    path = "/" + path.lstrip("/")
    path = re.sub(r"/{2,}", "/", path)
    # Django regex routes first: `^posts/(?P<pk>[0-9]+)/$`. This must precede
    # the bare `<name>` rule, which would otherwise chew up the `(?P<...>`.
    path = re.sub(r"\(\?P<([a-zA-Z_]\w*)>[^)]*\)", r":\1", path)
    # Django `<int:pk>` / `<slug>` and FastAPI/Laravel `{id}` -> `:id`
    path = re.sub(r"<(?:[a-zA-Z_]+:)?([a-zA-Z_][\w]*)>", r":\1", path)
    path = re.sub(r"\{([a-zA-Z_][\w]*)(?::[^}]+)?\??\}", r":\1", path)
    path = path.replace("^", "").replace("$", "")
    if len(path) > 1:
        path = path.rstrip("/")
    return path or "/"


def _dedupe(endpoints: list[ApiEndpoint]) -> list[ApiEndpoint]:
    seen: set[tuple[str, str]] = set()
    out: list[ApiEndpoint] = []
    for endpoint in endpoints:
        key = (endpoint.method, endpoint.path)
        if key in seen:
            continue
        seen.add(key)
        out.append(endpoint)
    return sorted(out, key=lambda e: (e.path, e.method))
