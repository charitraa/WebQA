"""HTTP client classes, and the service objects built from them.

Many applications wrap axios in a class and create one object per endpoint::

    class HttpClient { constructor(endpoint) {...}  post = (data) => axios.post(this.endpoint) }
    export const createUser = () => new HttpClient("/user/create/");
    createUser().post(data)

None of those three lines looks like a request on its own. Putting them
together says that the last one is ``POST /user/create/``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from webqa.analyzer.tsparse import ParsedFile, iter_calls, iter_nodes, template_pattern

_VERBS = {"get", "post", "put", "patch", "delete"}

#: `createUser().post` and `loginService.post`, with the service name captured.
_RECEIVER_RE = re.compile(r"^([A-Za-z_$][\w$]*)\s*(?:\(.*\))?$", re.DOTALL)


@dataclass(frozen=True)
class Service:
    """A named object that sends requests to one endpoint."""

    url: str
    dynamic: tuple[str, ...]
    #: Method name on the object -> the HTTP verb it sends.
    verbs: dict[str, str]


def find_services(files: list[ParsedFile]) -> tuple[dict[str, Service], set[str]]:
    """Every service by the name it is exported under, and the client classes used."""
    classes: dict[str, dict[str, str]] = {}
    for parsed in files:
        for node in iter_nodes(parsed.root, {"class_declaration"}):
            name = node.child_by_field_name("name")
            verbs = _class_verbs(node, parsed)
            if name is not None and verbs:
                classes[parsed.text(name)] = verbs
    if not classes:
        return {}, set()

    services: dict[str, Service] = {}
    used: set[str] = set()
    ambiguous: set[str] = set()
    for parsed in files:
        for node in iter_nodes(parsed.root, {"new_expression"}):
            constructor = node.child_by_field_name("constructor")
            verbs = classes.get(parsed.text(constructor)) if constructor is not None else None
            name = _bound_name(node, parsed)
            arguments = node.child_by_field_name("arguments")
            if verbs is None or name is None or arguments is None or not arguments.named_children:
                continue
            url, dynamic = template_pattern(arguments.named_children[0], parsed)
            if url is None:
                continue
            service = Service(url=url, dynamic=tuple(dynamic), verbs=verbs)
            if name in services and services[name].url != url:
                ambiguous.add(name)
            services[name] = service
            used.add(parsed.text(constructor))
    # Two services sharing a name cannot be told apart without resolving
    # imports, and a wrong URL is worse than a missing one.
    known = {name: service for name, service in services.items() if name not in ambiguous}
    return known, used


def service_for(receiver: str, services: dict[str, Service]) -> Service | None:
    """The service a call such as ``createUser().post(...)`` is made on."""
    match = _RECEIVER_RE.match(receiver.strip())
    return services.get(match.group(1)) if match else None


def enclosing_class(node: Node, parsed: ParsedFile) -> str | None:
    """Name of the class *node* sits in, if any."""
    current = node.parent
    while current is not None:
        if current.type == "class_declaration":
            name = current.child_by_field_name("name")
            return parsed.text(name) if name is not None else None
        current = current.parent
    return None


def _class_verbs(node: Node, parsed: ParsedFile) -> dict[str, str]:
    """What each method of a class sends, for a class that stores an endpoint."""
    verbs: dict[str, str] = {}
    for member in iter_nodes(node, {"method_definition", "public_field_definition"}):
        name = member.child_by_field_name("name")
        if name is None or "this." not in parsed.text(member):
            continue
        for call in iter_calls(member, parsed):
            if call.object_name and call.method_name.lower() in _VERBS:
                verbs.setdefault(parsed.text(name), call.method_name.upper())
    return verbs


def _bound_name(node: Node, parsed: ParsedFile) -> str | None:
    """The variable or function that hands out this object."""
    current = node.parent
    while current is not None:
        if current.type in {"variable_declarator", "function_declaration"}:
            name = current.child_by_field_name("name")
            return parsed.text(name) if name is not None else None
        if current.type in {"class_declaration", "program"}:
            return None
        current = current.parent
    return None
