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


    # -- Go: net/http, gorilla/mux, chi, gin, echo, fiber -----------------

    def _scan_go(self, source: SourceFile) -> list[ApiEndpoint]:
        """Go route registrations. Text-matched: no Go parser is bundled.

        Every Go router registers a route as a method call taking a path
        literal, which is what makes this tractable without a parser. What it
        cannot do is follow a router group -- ``v1 := r.Group("/api/v1")``
        puts the prefix in a variable, and the paths below it are recorded
        relative to that group rather than to the site root.
        """
        text = source.text()
        if "func " not in text:
            return []
        endpoints: list[ApiEndpoint] = []

        for match in _GO_METHOD_CALL.finditer(text):
            receiver, method, path = match.group(1), match.group(2).upper(), match.group(3)
            if receiver in _GO_NON_ROUTERS:
                continue
            endpoints.append(
                self._go_endpoint(source, text, match, method, path, _go_framework(receiver))
            )

        for match in _GO_HANDLE_FUNC.finditer(text):
            spec = match.group(2)
            # Go 1.22's ServeMux accepts "GET /path" in one string.
            verb, _, remainder = spec.partition(" ")
            if verb.upper() in HTTP_METHOD_NAMES and remainder:
                method, path = verb.upper(), remainder.strip()
            else:
                method, path = "ANY", spec
            framework = "Go net/http"
            declared = _GO_METHODS_CALL.search(_go_statement(text, match.end()))
            if declared:
                # gorilla/mux: r.HandleFunc("/x", h).Methods("GET", "POST")
                framework = "gorilla/mux"
                for verb in re.findall(r"['\"]([A-Za-z]+)['\"]", declared.group(1)):
                    if verb.upper() in HTTP_METHOD_NAMES:
                        endpoints.append(
                            self._go_endpoint(
                                source, text, match, verb.upper(), path, framework
                            )
                        )
                continue
            endpoints.append(self._go_endpoint(source, text, match, method, path, framework))

        return endpoints

    def _go_endpoint(
        self,
        source: SourceFile,
        text: str,
        match: re.Match[str],
        method: str,
        path: str,
        framework: str,
    ) -> ApiEndpoint:
        line = text.count("\n", 0, match.start()) + 1
        # Only this registration's own statement is read. A window of the
        # following text would attribute one route's auth middleware to the
        # routes registered after it, reporting open endpoints as protected.
        statement = _go_statement(text, match.end())
        handler = _go_handler(statement)
        auth_marker = _auth_marker(statement, GO_AUTH_MARKERS)
        return ApiEndpoint(
            method=method,
            path=_normalise_path(_brace_params("/" + path.lstrip("/"))),
            framework=framework,
            source=SourceRef(file=source.rel_path, line=line, symbol=handler),
            handler=handler,
            auth_required=True if auth_marker else None,
            auth_evidence=f"route wraps {auth_marker}" if auth_marker else None,
            confidence=Confidence.LIKELY,
        )

    # -- Ruby: Rails config/routes.rb -------------------------------------

    def _scan_ruby(self, source: SourceFile) -> list[ApiEndpoint]:
        """Rails routes, read from ``config/routes.rb``.

        Only the routes file is read. A ``get`` elsewhere in a Rails app is a
        controller action or an HTTP client call, not a route declaration.
        """
        if source.path.name != "routes.rb":
            return []
        text = source.text()
        if "draw" not in text:
            return []

        endpoints: list[ApiEndpoint] = []
        prefixes: list[str] = []
        depth_stack: list[int] = []
        depth = 0

        for number, raw_line in enumerate(text.splitlines(), start=1):
            # `to: 'sessions#create'` puts a `#` inside a string, so a naive
            # split on `#` would eat the controller and action.
            stripped = _strip_ruby_comment(raw_line).strip()
            if not stripped:
                continue

            scope = _RAILS_SCOPE.match(stripped)
            if scope:
                prefixes.append(scope.group(2))
                depth_stack.append(depth)
                depth += 1
                continue

            base = "/" + "/".join(prefixes) if prefixes else ""

            for match in _RAILS_VERB.finditer(stripped):
                verb, path = match.group(1).upper(), match.group(2)
                controller = _RAILS_TO.search(stripped)
                endpoints.append(
                    ApiEndpoint(
                        method=verb,
                        path=_normalise_path(_colon_params(f"{base}/{path.lstrip('/')}")),
                        framework="Rails",
                        source=SourceRef(file=source.rel_path, line=number),
                        handler=controller.group(1) if controller else None,
                        confidence=Confidence.LIKELY,
                    )
                )

            resources = _RAILS_RESOURCES.match(stripped)
            if resources:
                singular = resources.group(1) == "resource"
                for name in re.findall(r":([A-Za-z_][\w]*)", resources.group(2)):
                    endpoints.extend(
                        _rails_rest_routes(name, base, source.rel_path, number, singular)
                    )

            if stripped.endswith(" do") or stripped.endswith("do"):
                depth += 1
            if stripped in {"end", "end)"} or stripped.startswith("end"):
                depth = max(0, depth - 1)
                if depth_stack and depth == depth_stack[-1]:
                    depth_stack.pop()
                    prefixes.pop()

        return endpoints

    # -- Java / Kotlin: Spring --------------------------------------------

    def _scan_spring(self, source: SourceFile) -> list[ApiEndpoint]:
        """Spring MVC controllers, from their mapping annotations."""
        text = source.text()
        if "Mapping" not in text:
            return []

        base = ""
        class_match = _SPRING_CLASS_MAPPING.search(text)
        if class_match and ("@RestController" in text or "@Controller" in text):
            base = class_match.group(1)

        class_auth = _auth_marker(
            _annotation_block(text, class_match.start()) if class_match else "",
            SPRING_AUTH_MARKERS,
        )

        endpoints: list[ApiEndpoint] = []
        for match in _SPRING_MAPPING.finditer(text):
            annotation, arguments = match.group(1), match.group(2) or ""
            if (
                annotation == "RequestMapping"
                and class_match is not None
                and match.start() == class_match.start()
            ):
                continue  # the class-level mapping is a prefix, not a route

            paths = _spring_paths(arguments)
            methods = _spring_methods(annotation, arguments)
            if not paths:
                paths = [""]

            line = text.count("\n", 0, match.start()) + 1
            following = text[match.end() : match.end() + 400]
            # Only the annotation block attached to *this* method counts. A
            # window of surrounding text would attribute the @PreAuthorize on
            # one handler to its neighbours, marking open endpoints protected.
            marker = (
                _auth_marker(_annotation_block(text, match.start()), SPRING_AUTH_MARKERS)
                or class_auth
            )
            handler = _spring_handler(following)

            for path in paths:
                for method in methods:
                    endpoints.append(
                        ApiEndpoint(
                            method=method,
                            path=_normalise_path(_brace_params(f"{base}/{path.lstrip('/')}")),
                            framework="Spring",
                            source=SourceRef(
                                file=source.rel_path, line=line, symbol=handler
                            ),
                            handler=handler,
                            auth_required=True if marker else None,
                            auth_evidence=f"annotated {marker}" if marker else None,
                            confidence=Confidence.LIKELY,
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
    ".go": BackendAnalyzer._scan_go,
    ".rb": BackendAnalyzer._scan_ruby,
    ".java": BackendAnalyzer._scan_spring,
    ".kt": BackendAnalyzer._scan_spring,
}


# -- Go helpers -----------------------------------------------------------

HTTP_METHOD_NAMES = {m.upper() for m in HTTP_METHODS} | {"ANY"}

#: `r.GET("/users", handler)` -- gin, echo, chi, fiber all take this shape.
_GO_METHOD_CALL = re.compile(
    r"\b([A-Za-z_]\w*)\.(Get|GET|Post|POST|Put|PUT|Patch|PATCH|Delete|DELETE|"
    r"Head|HEAD|Options|OPTIONS)\s*\(\s*[\"`]([^\"`]+)[\"`]"
)
#: `mux.HandleFunc("/users", handler)` and `http.Handle("/users", h)`.
_GO_HANDLE_FUNC = re.compile(
    r"\b([A-Za-z_]\w*)\.(?:HandleFunc|Handle)\s*\(\s*[\"`]([^\"`]+)[\"`]"
)
#: gorilla/mux: `.Methods("GET", "POST")` chained onto the registration.
_GO_METHODS_CALL = re.compile(r"\.Methods\s*\(([^)]*)\)")
_GO_HANDLER_RE = re.compile(r",\s*([A-Za-z_][\w.]*)\s*[,)]")
#: `r.GET("/x", AuthMiddleware(listUsers))` -- the handler is the inner name.
_GO_WRAPPED_HANDLER_RE = re.compile(r",\s*[A-Za-z_][\w.]*\(\s*([A-Za-z_][\w.]*)\s*[,)]")

#: Receivers whose `.Get`/`.Post` is not a route registration.
_GO_NON_ROUTERS = {"http", "client", "c", "ctx", "req", "resp", "db", "cache", "redis"}

GO_AUTH_MARKERS = (
    "AuthMiddleware", "RequireAuth", "Authenticate", "Authorized", "JWTMiddleware",
    "RequireLogin", "Protected", "auth.Middleware", "middleware.Auth", "EnsureAuth",
)

SPRING_AUTH_MARKERS = (
    "@PreAuthorize", "@Secured", "@RolesAllowed", "@PostAuthorize",
    "@AuthenticationPrincipal",
)


def _go_framework(receiver: str) -> str:
    """Best-effort attribution. Every Go router shares this call shape."""
    lowered = receiver.lower()
    if lowered.startswith("app"):
        return "Fiber"
    if lowered.startswith("e"):
        return "Echo"
    if lowered.startswith(("r", "router", "mux", "g", "v1", "v2", "api")):
        return "Go router"
    return "Go router"


def _go_handler(statement: str) -> str | None:
    """The handler a route registers, seen through any middleware wrapping it."""
    match = _GO_HANDLER_RE.search(statement)
    if match:
        return match.group(1)
    wrapped = _GO_WRAPPED_HANDLER_RE.search(statement)
    return wrapped.group(1) if wrapped else None


def _go_statement(text: str, start: int) -> str:
    """The rest of the line a route registration sits on.

    Go's routers register one route per statement, so the line is the natural
    boundary -- and a boundary is what keeps a handler or a middleware from
    being read off the neighbouring route.
    """
    end = text.find("\n", start)
    return text[start:] if end == -1 else text[start:end]


# -- Rails helpers --------------------------------------------------------

#: `namespace :api do` and `scope "/v1" do` both add a path prefix.
_RAILS_SCOPE = re.compile(
    r"^(namespace|scope)\s+[:'\"]([A-Za-z_][\w/-]*)['\"]?.*\bdo\b"
)
_RAILS_VERB = re.compile(
    r"^\s*(get|post|put|patch|delete)\s+['\"]([^'\"]+)['\"]", re.IGNORECASE
)
_RAILS_TO = re.compile(r"to:\s*['\"]([^'\"]+)['\"]")
_RAILS_RESOURCES = re.compile(r"^(resources?|resource)\s+(.+)$")

#: The seven routes `resources :posts` generates.
_RAILS_REST = (
    ("GET", ""),
    ("POST", ""),
    ("GET", "/new"),
    ("GET", "/:id"),
    ("GET", "/:id/edit"),
    ("PUT", "/:id"),
    ("PATCH", "/:id"),
    ("DELETE", "/:id"),
)
#: `resource :profile` is singular: no index, and no :id in the path.
_RAILS_REST_SINGULAR = (
    ("GET", ""),
    ("POST", ""),
    ("GET", "/new"),
    ("GET", "/edit"),
    ("PUT", ""),
    ("PATCH", ""),
    ("DELETE", ""),
)


def _rails_rest_routes(
    name: str, base: str, rel_path: str, line: int, singular: bool
) -> list[ApiEndpoint]:
    """The RESTful surface `resources :posts` declares.

    Recorded at ``LIKELY``: the routes are generated by Rails rather than
    written down, and `only:` / `except:` can narrow the set.
    """
    shape = _RAILS_REST_SINGULAR if singular else _RAILS_REST
    return [
        ApiEndpoint(
            method=method,
            path=_normalise_path(f"{base}/{name}{suffix}"),
            framework="Rails",
            source=SourceRef(file=rel_path, line=line, symbol=name),
            handler=f"{name}_controller",
            confidence=Confidence.LIKELY,
        )
        for method, suffix in shape
    ]


# -- Spring helpers -------------------------------------------------------

_SPRING_MAPPING = re.compile(
    r"@(GetMapping|PostMapping|PutMapping|PatchMapping|DeleteMapping|RequestMapping)"
    r"(?:\s*\(([^)]*)\))?"
)
_SPRING_CLASS_MAPPING = re.compile(
    r"@RequestMapping\s*\(\s*(?:value\s*=\s*)?[\"']([^\"']+)[\"']"
)
_SPRING_PATH_RE = re.compile(r"[\"']([^\"']+)[\"']")
_SPRING_METHOD_RE = re.compile(r"RequestMethod\.([A-Z]+)")
_SPRING_HANDLER_RE = re.compile(r"\b(?:public|protected|private)\s+[\w<>,\[\]\s?]+\s+(\w+)\s*\(")

_SPRING_ANNOTATION_METHODS = {
    "GetMapping": ["GET"],
    "PostMapping": ["POST"],
    "PutMapping": ["PUT"],
    "PatchMapping": ["PATCH"],
    "DeleteMapping": ["DELETE"],
}


def _spring_paths(arguments: str) -> list[str]:
    """Path literals in a mapping annotation, ignoring its other attributes."""
    if not arguments:
        return []
    # `method = RequestMethod.GET` contains no quotes, so every literal here is
    # either a path or a value/params attribute; the latter are rare enough
    # that taking all of them is closer to right than taking none.
    cleaned = re.sub(r"\b(?:consumes|produces|headers|params)\s*=\s*\{[^}]*\}", "", arguments)
    cleaned = re.sub(r"\b(?:consumes|produces|headers|params)\s*=\s*[\"'][^\"']*[\"']", "", cleaned)
    return _SPRING_PATH_RE.findall(cleaned)


def _spring_methods(annotation: str, arguments: str) -> list[str]:
    if annotation in _SPRING_ANNOTATION_METHODS:
        return _SPRING_ANNOTATION_METHODS[annotation]
    declared = _SPRING_METHOD_RE.findall(arguments or "")
    return declared or ["ANY"]


def _spring_handler(following: str) -> str | None:
    match = _SPRING_HANDLER_RE.search(following)
    return match.group(1) if match else None


# -- shared ---------------------------------------------------------------


def _strip_ruby_comment(line: str) -> str:
    """Remove a trailing ``#`` comment without touching one inside a string."""
    quote: str | None = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _annotation_block(text: str, position: int) -> str:
    """The contiguous run of annotations immediately above *position*.

    Scanning upward stops at the first line that is not an annotation, so a
    ``@PreAuthorize`` on one handler is never read as protecting the handler
    declared above or below it.
    """
    lines = text[:position].splitlines()
    collected: list[str] = []
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("@"):
            break
        collected.append(stripped)
    return "\n".join(collected)


def _auth_marker(text: str, markers: tuple[str, ...]) -> str | None:
    lowered = text.lower()
    for marker in markers:
        if marker.lower() in lowered:
            return marker
    return None


def _brace_params(path: str) -> str:
    """``/users/{id}`` -> ``/users/:id``, so every framework reports one shape."""
    return re.sub(r"\{([A-Za-z_][\w]*)(?::[^}]*)?\}", r":\1", path)


def _colon_params(path: str) -> str:
    """Rails already writes ``:id``; ``*splat`` becomes ``*``."""
    return re.sub(r"\*[A-Za-z_]\w*", "*", path)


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
