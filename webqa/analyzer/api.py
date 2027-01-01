"""Client-side HTTP call discovery (fetch, axios, custom clients).

For every call we resolve the URL (including template literals, which become
``:param`` patterns), the HTTP method, the request-body field names, whether
credentials are attached and whether errors are handled. Anything that cannot
be resolved statically is marked with a lowered ``confidence`` rather than
guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from webqa.analyzer.clients import Service, enclosing_class, find_services, service_for
from webqa.analyzer.context import AnalysisContext
from webqa.analyzer.models import ApiCall, Confidence
from webqa.analyzer.tsparse import (
    CallInfo,
    ParsedFile,
    enclosing_function,
    iter_calls,
    iter_nodes,
    module_string_constants,
    object_keys,
    object_properties,
    parameter_names,
    static_string,
    template_pattern,
)

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}

#: Identifiers that look like an HTTP client instance.
CLIENT_NAME_RE = re.compile(
    r"^(?:api|apiClient|client|http|httpClient|axios|request|instance|backend|service|"
    r"fetcher|xhr|rest)[A-Za-z0-9_]*$",
    re.IGNORECASE,
)

#: Parameter names that carry a whole request path, identifying a URL wrapper.
PATH_PARAM_NAMES = frozenset(
    {"path", "url", "endpoint", "route", "uri", "resource", "pathname"}
)

AUTH_HEADER_RE = re.compile(r"authorization|bearer|x-api-key|x-auth-token", re.IGNORECASE)
TOKEN_REF_RE = re.compile(r"\b(?:token|accessToken|access_token|jwt|idToken|authToken)\b")

_URL_LIKE_RE = re.compile(r"^(?:https?://|/|\.{1,2}/)")

#: A `.catch()` chain, an `ok` check, or a `catch` block near the call site.
_ERROR_HANDLING_RE = re.compile(
    r"\.\s*catch\s*\(|\bresponse\.ok\b|\bres\.ok\b|\.ok\s*\)|catch\s*\("
)


@dataclass
class UrlWrapper:
    """A local helper that builds a URL around a path argument.

    Nearly every React app funnels requests through one of these::

        const BASE_URL = "/api";
        function request(path, options) { return fetch(`${BASE_URL}${path}`, options); }
        export const login = () => request("/auth/login", { method: "POST" });

    Without resolving the wrapper, ``login`` looks like it calls
    ``/auth/login`` when the browser actually requests ``/api/auth/login``.
    """

    name: str
    prefix: str
    suffix: str
    param_index: int
    client: str


class ApiAnalyzer:
    scope = "api"

    def __init__(self, context: AnalysisContext) -> None:
        self.context = context

    def analyze(self) -> list[ApiCall]:
        calls: list[ApiCall] = []
        files = list(self.context.index.parsed_js())
        services, client_classes = find_services(files)
        for parsed in files:
            try:
                calls.extend(self._analyze_file(parsed, services, client_classes))
            except Exception as exc:  # noqa: BLE001
                self.context.warn(self.scope, f"API extraction failed: {exc}", parsed.rel_path)
        return _dedupe(calls)

    # -- per file ----------------------------------------------------------

    def _analyze_file(
        self,
        parsed: ParsedFile,
        services: dict[str, Service] | None = None,
        client_classes: set[str] | None = None,
    ) -> list[ApiCall]:
        base_urls, axios_instances = _client_base_urls(parsed)
        module_auth = _module_level_auth(parsed)
        constants = module_string_constants(parsed)
        wrappers, wrapper_call_nodes = _find_url_wrappers(parsed, constants)
        found: list[ApiCall] = []

        for call in iter_calls(parsed.root, parsed):
            # The request inside a wrapper is a template, not an endpoint; the
            # concrete URLs come from its call sites instead.
            if call.node.id in wrapper_call_nodes:
                continue
            # The same goes for a request inside a client class.
            if client_classes and enclosing_class(call.node, parsed) in client_classes:
                continue
            service = (
                service_for(call.object_name, services) if services and call.object_name else None
            )
            if service is not None and call.method_name in service.verbs:
                found.append(self._service_call(call, parsed, service))
                continue
            record = self._classify_call(
                call, parsed, base_urls, axios_instances, module_auth, constants, wrappers
            )
            if record is not None:
                found.append(record)
        return found

    def _service_call(self, call: CallInfo, parsed: ParsedFile, service: Service) -> ApiCall:
        """A request made through an object that already knows its URL."""
        method = service.verbs[call.method_name]
        function_name, _ = enclosing_function(call.node, parsed)
        sends_body = method in {"POST", "PUT", "PATCH"} and call.arguments
        return ApiCall(
            id=_call_id(parsed.rel_path, method, service.url, parsed.line_of(call.node)),
            method=method,
            url_template=service.url,
            client="custom",
            source=parsed.ref(call.node, symbol=function_name),
            component=_enclosing_component_name(call.node, parsed),
            enclosing_function=function_name,
            body_fields=_body_fields(call.arguments[0], None, parsed) if sends_body else [],
            has_error_handling=_has_error_handling(call.node, parsed),
            dynamic_segments=list(service.dynamic),
            url_confidence=Confidence.LIKELY if service.dynamic else Confidence.CONFIRMED,
        )

    def _classify_call(
        self,
        call: CallInfo,
        parsed: ParsedFile,
        base_urls: dict[str, str],
        axios_instances: set[str],
        module_auth: str | None,
        constants: dict[str, str],
        wrappers: dict[str, UrlWrapper],
    ) -> ApiCall | None:
        client_kind: str | None = None
        wrapper: UrlWrapper | None = None
        method = "GET"
        method_confidence = Confidence.CONFIRMED
        url_node: Node | None = None
        options_node: Node | None = None
        data_node: Node | None = None

        method_name = call.method_name
        object_name = call.object_name

        if not object_name and method_name in wrappers and call.arguments:
            wrapper = wrappers[method_name]
            client_kind = wrapper.client
            if wrapper.param_index >= len(call.arguments):
                return None
            url_node = call.arguments[wrapper.param_index]
            options_node = next(
                (
                    argument
                    for index, argument in enumerate(call.arguments)
                    if index != wrapper.param_index and argument.type == "object"
                ),
                None,
            )
            method, method_confidence = _method_from_options(options_node, parsed)

        elif not object_name and method_name == "fetch":
            client_kind = "fetch"
            url_node = call.arguments[0] if call.arguments else None
            options_node = call.arguments[1] if len(call.arguments) > 1 else None
            method, method_confidence = _method_from_options(options_node, parsed)

        elif (
            object_name
            and method_name.lower() in HTTP_METHODS
            and CLIENT_NAME_RE.match(object_name)
        ):
            client_kind = (
                "axios"
                if object_name.lower().startswith("axios") or object_name in axios_instances
                else "custom"
            )
            method = method_name.upper()
            url_node = call.arguments[0] if call.arguments else None
            if method in {"POST", "PUT", "PATCH"}:
                data_node = call.arguments[1] if len(call.arguments) > 1 else None
                options_node = call.arguments[2] if len(call.arguments) > 2 else None
            else:
                options_node = call.arguments[1] if len(call.arguments) > 1 else None

        elif not object_name and CLIENT_NAME_RE.match(method_name) and call.arguments:
            # `axios({ url, method })` or `api("/path", { method })`
            first = call.arguments[0]
            if first.type == "object":
                properties = object_properties(first, parsed)
                url_node = properties.get("url")
                if url_node is None:
                    return None
                client_kind = "axios" if method_name.lower().startswith("axios") else "custom"
                method, method_confidence = _method_from_options(first, parsed)
                options_node = first
                data_node = properties.get("data") or properties.get("body")
            else:
                url_node = first
                options_node = call.arguments[1] if len(call.arguments) > 1 else None
                candidate_url, _ = template_pattern(url_node, parsed)
                if candidate_url is None or not _URL_LIKE_RE.match(candidate_url):
                    return None
                client_kind = "custom"
                method, method_confidence = _method_from_options(options_node, parsed)

        if client_kind is None or url_node is None:
            return None

        url, dynamic = template_pattern(url_node, parsed, constants)
        if wrapper is not None and url is not None:
            url = wrapper.prefix + url + wrapper.suffix
        url_confidence = Confidence.CONFIRMED
        if url is None:
            # An entirely dynamic URL: record the expression so the developer
            # can still see the call, but never present it as a known path.
            url = parsed.text(url_node).strip()
            url_confidence = Confidence.UNKNOWN
            if len(url) > 120:
                url = url[:117] + "..."
        elif dynamic:
            url_confidence = Confidence.LIKELY

        if wrapper is None and object_name and object_name in base_urls:
            url = _join_url(base_urls[object_name], url)

        if not _looks_like_endpoint(url, url_confidence):
            return None

        function_name, _ = enclosing_function(call.node, parsed)
        component = _enclosing_component_name(call.node, parsed)

        auth_evidence = _call_level_auth(options_node, parsed)
        if auth_evidence is None and module_auth is not None:
            # An axios interceptor covers axios instances only, not `fetch`.
            if object_name and (
                object_name in axios_instances or object_name.lower().startswith("axios")
            ):
                auth_evidence = module_auth
        body_fields = _body_fields(data_node, options_node, parsed)

        return ApiCall(
            id=_call_id(parsed.rel_path, method, url, parsed.line_of(call.node)),
            method=method,
            url_template=url,
            client=client_kind,
            source=parsed.ref(call.node, symbol=function_name),
            component=component,
            enclosing_function=function_name,
            body_fields=body_fields,
            sends_auth=auth_evidence is not None,
            auth_evidence=auth_evidence,
            has_error_handling=_has_error_handling(call.node, parsed),
            dynamic_segments=dynamic,
            method_confidence=method_confidence,
            url_confidence=url_confidence,
        )


# -- option / body helpers ------------------------------------------------


def _method_from_options(node: Node | None, parsed: ParsedFile) -> tuple[str, Confidence]:
    """Read ``method`` from a fetch/axios options object."""
    if node is None:
        return "GET", Confidence.LIKELY
    properties = object_properties(node, parsed)
    method_node = properties.get("method")
    if method_node is None:
        return "GET", Confidence.LIKELY
    literal = static_string(method_node, parsed)
    if literal:
        return literal.strip().upper(), Confidence.CONFIRMED
    return "GET", Confidence.UNKNOWN


def _body_fields(
    data_node: Node | None, options_node: Node | None, parsed: ParsedFile
) -> list[str]:
    """Field names in the request body, from JSON.stringify or an object."""
    candidates: list[Node] = []
    if data_node is not None:
        candidates.append(data_node)
    if options_node is not None:
        properties = object_properties(options_node, parsed)
        for key in ("body", "data", "json"):
            value = properties.get(key)
            if value is not None:
                candidates.append(value)

    fields: list[str] = []
    for candidate in candidates:
        node = candidate
        if node.type == "call_expression":
            function_node = node.child_by_field_name("function")
            if function_node is not None and parsed.text(function_node) in {
                "JSON.stringify",
                "stringify",
            }:
                arguments = node.child_by_field_name("arguments")
                named = (
                    [c for c in arguments.named_children if c.type != "comment"]
                    if arguments is not None
                    else []
                )
                node = named[0] if named else node
        for key in object_keys(node, parsed):
            if key not in fields:
                fields.append(key)
    return fields


def _call_level_auth(options_node: Node | None, parsed: ParsedFile) -> str | None:
    if options_node is None:
        return None
    text = parsed.text(options_node)
    properties = object_properties(options_node, parsed)

    headers = properties.get("headers")
    if headers is not None:
        for key in object_keys(headers, parsed):
            if AUTH_HEADER_RE.search(key):
                return f"request sets {key} header"
        header_text = parsed.text(headers)
        if AUTH_HEADER_RE.search(header_text):
            return "request sets an authorization header"

    credentials = properties.get("credentials")
    if credentials is not None:
        value = static_string(credentials, parsed)
        if value in {"include", "same-origin"}:
            return f"fetch credentials: {value}"

    if "withCredentials" in properties:
        return "axios withCredentials"
    if AUTH_HEADER_RE.search(text):
        return "authorization referenced in request options"
    return None


def _module_level_auth(parsed: ParsedFile) -> str | None:
    """An interceptor or default header that attaches auth to every call."""
    text = parsed.source.decode("utf-8", errors="replace")
    if re.search(r"interceptors\.request\.use", text) and (
        AUTH_HEADER_RE.search(text) or TOKEN_REF_RE.search(text)
    ):
        return "axios request interceptor attaches a token"
    if re.search(r"defaults\.headers[^\n]*[Aa]uthorization", text):
        return "axios default Authorization header"
    return None


def _has_error_handling(node: Node, parsed: ParsedFile) -> bool:
    """A try/catch around the call, a ``.catch()`` chain, or an ``ok`` check."""
    current: Node | None = node
    depth = 0
    while current is not None and depth < 12:
        depth += 1
        if current.type == "try_statement":
            return True
        if current.type == "call_expression":
            function_node = current.child_by_field_name("function")
            if function_node is not None and function_node.type == "member_expression":
                prop = parsed.text(function_node.child_by_field_name("property"))
                if prop in {"catch", "finally"}:
                    return True
        if current.type in {"statement_block", "function_declaration", "arrow_function"}:
            block_text = parsed.text(current)
            if _ERROR_HANDLING_RE.search(block_text):
                return True
            if current.type != "statement_block":
                break
        current = current.parent
    return False


def _find_url_wrappers(
    parsed: ParsedFile, constants: dict[str, str]
) -> tuple[dict[str, UrlWrapper], set[int]]:
    """Find local functions that wrap fetch/axios around a path parameter.

    Returns the wrappers by name, plus the node ids of the requests inside them
    so those templates are not reported as endpoints in their own right.
    """
    wrappers: dict[str, UrlWrapper] = {}
    inner_nodes: set[int] = set()

    for node in iter_nodes(parsed.root, {"function_declaration", "variable_declarator"}):
        name_node = node.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            continue
        name = parsed.text(name_node)

        function_node = node
        if node.type == "variable_declarator":
            value = node.child_by_field_name("value")
            if value is None or value.type not in {"arrow_function", "function_expression"}:
                continue
            function_node = value

        params = parameter_names(function_node, parsed)
        if not params:
            continue

        body = function_node.child_by_field_name("body")
        if body is None:
            continue

        for call in iter_calls(body, parsed):
            is_fetch = not call.object_name and call.method_name == "fetch"
            is_axios = call.object_name and call.method_name.lower() in HTTP_METHODS
            if not (is_fetch or is_axios) or not call.arguments:
                continue

            template, _ = template_pattern(call.arguments[0], parsed, constants)
            if template is None:
                continue

            for index, param in enumerate(params):
                if not param or param.lower() not in PATH_PARAM_NAMES:
                    continue
                marker = f":{param}"
                if marker not in template:
                    continue
                prefix, _, suffix = template.partition(marker)
                # A wrapper must contribute something; a bare `:path` adds nothing.
                if not prefix and not suffix:
                    continue
                # The parameter must supply a whole path, not one segment of
                # one. `${BASE}${path}` is a wrapper; `/posts/${id}` is an
                # ordinary call whose prefix ends at a segment boundary.
                if prefix.endswith("/"):
                    continue
                wrappers[name] = UrlWrapper(
                    name=name,
                    prefix=prefix,
                    suffix=suffix,
                    param_index=index,
                    client="fetch" if is_fetch else "axios",
                )
                inner_nodes.add(call.node.id)
                break
            if name in wrappers:
                break
    return wrappers, inner_nodes


def _client_base_urls(parsed: ParsedFile) -> tuple[dict[str, str], set[str]]:
    """Find HTTP client instances created in this module.

    Returns ``(instance -> baseURL, axios_instance_names)``. The second value
    matters because a module-level axios interceptor applies only to axios
    instances -- never to a bare ``fetch`` call in the same file.
    """
    mapping: dict[str, str] = {}
    axios_instances: set[str] = set()
    for declarator in iter_nodes(parsed.root, {"variable_declarator"}):
        name_node = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if name_node is None or value is None or value.type != "call_expression":
            continue
        function_node = value.child_by_field_name("function")
        if function_node is None:
            continue
        callee = parsed.text(function_node)
        if not callee.endswith(".create"):
            continue
        instance_name = parsed.text(name_node)
        if callee.split(".")[0].lower().startswith("axios"):
            axios_instances.add(instance_name)
        arguments = value.child_by_field_name("arguments")
        named = (
            [c for c in arguments.named_children if c.type != "comment"]
            if arguments is not None
            else []
        )
        if not named:
            continue
        properties = object_properties(named[0], parsed)
        base_node = properties.get("baseURL") or properties.get("baseUrl")
        base, _ = template_pattern(base_node, parsed) if base_node is not None else (None, [])
        if base:
            mapping[instance_name] = base
    return mapping, axios_instances


def _enclosing_component_name(node: Node, parsed: ParsedFile) -> str | None:
    from webqa.analyzer.components import _component_candidate, _is_component_name

    current = node.parent
    while current is not None:
        candidate = _component_candidate(current, parsed)
        if candidate is not None and _is_component_name(candidate[0]):
            return candidate[0]
        current = current.parent
    return None


def _join_url(base: str, path: str) -> str:
    if not base:
        return path
    if path.startswith(("http://", "https://")):
        return path
    return base.rstrip("/") + "/" + path.lstrip("/")


def _looks_like_endpoint(url: str, confidence: Confidence) -> bool:
    """Filter out non-HTTP first arguments (module paths, CSS, etc.)."""
    if confidence is Confidence.UNKNOWN:
        return True  # dynamic: keep, clearly marked
    if not url:
        return False
    if url.startswith(("http://", "https://")):
        return True
    if not url.startswith("/"):
        return False
    if re.search(r"\.(?:css|scss|png|jpe?g|svg|gif|woff2?|ttf|ico|mp4|webp)$", url, re.IGNORECASE):
        return False
    return True


def _call_id(rel_path: str, method: str, url: str, line: int) -> str:
    from webqa.util.paths import safe_slug

    return f"api:{method.lower()}:{safe_slug(url) or 'root'}:{safe_slug(rel_path)}:{line}"


def _dedupe(calls: list[ApiCall]) -> list[ApiCall]:
    seen: set[str] = set()
    out: list[ApiCall] = []
    for call in calls:
        if call.id in seen:
            continue
        seen.add(call.id)
        out.append(call)
    return out
