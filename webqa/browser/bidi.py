"""WebDriver BiDi: how the Selenium engine observes a browser.

Classic WebDriver can click and type but cannot say what a page requested or
logged, and WebQA's verdicts depend on both. BiDi is the W3C protocol that
can, and Chrome and Firefox both speak it.

Selenium opens the session; this module listens on it. Events arrive on a
background thread and are handed to the same recorders the Playwright engine
uses, so redaction happens in one place whichever engine ran.
"""

from __future__ import annotations

import base64
import itertools
import json
import re
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from webqa.browser.console import ConsoleRecorder
from webqa.browser.network import NetworkRecorder
from webqa.util.logging import get_logger

log = get_logger("browser.bidi")

EVENTS = [
    "network.beforeRequestSent",
    "network.responseStarted",
    "network.responseCompleted",
    "network.fetchError",
    "log.entryAdded",
]

COMMAND_TIMEOUT = 10.0

#: Methods that only read, and so are never held back.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

#: Older apps delete through a plain link: ``/posts/7/delete``, ``delete.php?id=7``.
_DELETES_BY_LINK = re.compile(
    r"/(delete|remove|destroy|erase|purge)([_-][\w-]+)?(\.(php|aspx?|jsp|cgi|html?))?/?(\?|$)"
    r"|/(delete|remove|destroy|erase|purge)/[^/.]+/?(\?|$)"
    r"|[?&](action|do|op|cmd|act|task)=(delete|remove|destroy)|[?&](delete|remove|del)(_\w+)?=",
    re.IGNORECASE,
)


def changes_data(method: str, url: str) -> bool:
    """Whether a request could change something, and so has to be asked about."""
    return method not in READ_METHODS or bool(_DELETES_BY_LINK.search(url.split("#")[0]))

#: Bodies larger than this are not collected by the browser at all.
MAX_COLLECTED_BYTES = 2_000_000


class BiDiError(RuntimeError):
    """A BiDi command was refused, or the connection is gone."""


class BiDiConnection:
    """One WebSocket to the browser: commands out, replies and events in."""

    def __init__(self, url: str, on_event: Callable[[str, dict], None]) -> None:
        import websocket

        self._on_event = on_event
        self._ids = itertools.count(1)
        self._callbacks: dict[int, Callable[[dict], None]] = {}
        self._lock = threading.Lock()
        self._closed = False
        # Chrome rejects a handshake that carries an Origin header.
        self._socket = websocket.create_connection(
            url, timeout=COMMAND_TIMEOUT, suppress_origin=True
        )
        self._socket.settimeout(None)
        self._thread = threading.Thread(target=self._read, name="webqa-bidi", daemon=True)
        self._thread.start()

    def send(self, method: str, params: dict, on_reply: Callable[[dict], None]) -> None:
        """Issue a command without waiting. Safe to call from the reader thread."""
        with self._lock:
            if self._closed:
                raise BiDiError("the browser connection is closed")
            command_id = next(self._ids)
            self._callbacks[command_id] = on_reply
        try:
            self._socket.send(
                json.dumps({"id": command_id, "method": method, "params": params})
            )
        except Exception as exc:
            with self._lock:
                self._callbacks.pop(command_id, None)
            raise BiDiError(f"could not send {method}: {exc}") from exc

    def call(self, method: str, params: dict, timeout: float = COMMAND_TIMEOUT) -> dict:
        """Issue a command and wait for its result."""
        done = threading.Event()
        box: dict[str, Any] = {}

        def received(reply: dict) -> None:
            box.update(reply)
            done.set()

        self.send(method, params, received)
        if not done.wait(timeout):
            raise BiDiError(f"{method} did not answer within {timeout:.0f}s")
        if "error" in box:
            raise BiDiError(f"{method}: {box.get('message') or box['error']}")
        return box.get("result") or {}

    def outstanding(self) -> int:
        with self._lock:
            return len(self._callbacks)

    def close(self) -> None:
        self._shut("the browser connection was closed")
        try:
            self._socket.close()
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            log.debug("error closing the BiDi socket: %s", exc)
        self._thread.join(timeout=2)

    def _read(self) -> None:
        while not self._closed:
            try:
                raw = self._socket.recv()
            except Exception as exc:  # noqa: BLE001 - the browser went away
                self._shut(str(exc))
                return
            if not raw:
                self._shut("the browser closed the connection")
                return
            try:
                self._dispatch(json.loads(raw))
            except Exception as exc:  # noqa: BLE001 - one bad event is not fatal
                log.debug("could not handle a BiDi message: %s", exc)

    def _dispatch(self, message: dict) -> None:
        if message.get("id") is not None:
            with self._lock:
                callback = self._callbacks.pop(message["id"], None)
            if callback is not None:
                callback(message)
        elif "method" in message:
            self._on_event(message["method"], message.get("params") or {})

    def _shut(self, reason: str) -> None:
        """Release anyone still waiting, rather than letting them time out."""
        with self._lock:
            self._closed = True
            waiting = list(self._callbacks.values())
            self._callbacks.clear()
        for callback in waiting:
            callback({"error": "connection closed", "message": reason})


class BiDiObserver:
    """Turns BiDi events into network and console records."""

    def __init__(self, network: NetworkRecorder, console: ConsoleRecorder) -> None:
        self.network = network
        self.console = console
        self.connection: BiDiConnection | None = None
        self._context: str | None = None
        self._exchanges: dict[tuple[str, int], SimpleNamespace] = {}
        #: Chrome can report a response before the request it answers. Such
        #: events wait here until the request itself has been recorded.
        self._early: dict[tuple[str, int], list[tuple[str, dict]]] = {}
        self._in_flight: set[tuple[str, int]] = set()
        self._last_activity = time.monotonic()
        self._document_status: int | None = None
        self._guard: Callable[[str, str, str | None], bool] | None = None
        self._intercept: str | None = None
        self._blocked: set[str] = set()

    # -- lifecycle ---------------------------------------------------------

    def start(self, url: str, context: str) -> None:
        self._context = context
        self.connection = BiDiConnection(url, self.handle)
        self.connection.call("session.subscribe", {"events": EVENTS})
        try:
            self.connection.call(
                "network.addDataCollector",
                {
                    "dataTypes": ["request", "response"],
                    "maxEncodedDataSize": MAX_COLLECTED_BYTES,
                },
            )
        except BiDiError as exc:
            # Statuses are still observed; a body simply stays absent.
            log.debug("this browser cannot collect bodies: %s", exc)

    def stop(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    # -- holding requests back --------------------------------------------

    def set_guard(self, guard: Callable[[str, str, str | None], bool] | None) -> None:
        """Put every request that could change data to *guard* before it is sent."""
        if self.connection is None:
            return
        if guard is not None and self._intercept is None:
            self._guard = guard
            reply = self.connection.call(
                "network.addIntercept", {"phases": ["beforeRequestSent"]}
            )
            self._intercept = reply["intercept"]
        elif guard is None and self._intercept is not None:
            self.connection.call("network.removeIntercept", {"intercept": self._intercept})
            self._intercept = None
        self._guard = guard

    def mark_blocked(self, request_id: str) -> None:
        """Note a stopped request, whether or not its own event has arrived yet."""
        self._blocked.add(request_id)
        for (known, _redirects), exchange in list(self._exchanges.items()):
            if known == request_id:
                self.network.mark_blocked(exchange)

    def _release(self, params: dict, key: tuple[str, int]) -> None:
        """Let a held request go, or stop it. Every held request needs an answer."""
        request = params["request"]
        method, guard = request["method"], self._guard
        allowed = (
            guard is None
            or not changes_data(method, request["url"])
            or guard(method, request["url"], request.get("goog:postData"))
        )
        if not allowed:
            self.mark_blocked(key[0])
        try:
            answer = {"request": request["request"]}
            if allowed:
                command = "network.continueRequest"
            elif params.get("navigation"):
                # "No content" leaves the page as it is, not on an error page.
                command = "network.provideResponse"
                answer["statusCode"] = 204
            else:
                command = "network.failRequest"
            self.connection.send(command, answer, lambda _reply: None)
        except BiDiError as exc:
            log.debug("could not answer a held request: %s", exc)

    # -- what the page needs to know ---------------------------------------

    def begin_navigation(self) -> None:
        """Forget the old document's traffic; it no longer holds anything up."""
        self._document_status = None
        self._in_flight.clear()

    def document_status(self, timeout: float = 0.5) -> int | None:
        """HTTP status of the page just opened, or ``None`` if none was seen."""
        deadline = time.monotonic() + timeout
        while self._document_status is None and time.monotonic() < deadline:
            time.sleep(0.01)
        return self._document_status

    def wait_until_quiet(self, timeout: float, quiet: float = 0.3) -> bool:
        """Wait until nothing is in flight and nothing happened for *quiet*."""
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            since = max(self._last_activity, started)
            busy = self._in_flight or (self.connection and self.connection.outstanding())
            if not busy and time.monotonic() - since >= quiet:
                return True
            time.sleep(0.02)
        return False

    # -- events ------------------------------------------------------------

    def handle(self, method: str, params: dict) -> None:
        if method == "log.entryAdded":
            self._on_log(params)
            return
        if not method.startswith("network."):
            return

        if method == "network.beforeRequestSent" and params.get("isBlocked"):
            try:
                self._on_network(method, params)
            finally:
                request = params["request"]
                self._release(params, (request["request"], params.get("redirectCount", 0)))
            return
        self._on_network(method, params)

    def _on_network(self, method: str, params: dict) -> None:
        initiator = params.get("initiator") or {}
        if initiator.get("type") == "preflight":
            return
        request = params["request"]
        if is_favicon(request["url"]):
            return
        self._last_activity = time.monotonic()
        key = (request["request"], params.get("redirectCount", 0))

        if method == "network.beforeRequestSent":
            self._on_request(key, params)
            for early_method, early_params in self._early.pop(key, []):
                self._on_outcome(key, early_method, early_params)
        elif key in self._exchanges:
            self._on_outcome(key, method, params)
        else:
            self._early.setdefault(key, []).append((method, params))

    def _on_request(self, key: tuple[str, int], params: dict) -> None:
        request = params["request"]
        exchange = SimpleNamespace(
            method=request["method"],
            url=request["url"],
            resource_type=resource_type(params),
            headers=headers_of(request),
            post_data=request.get("goog:postData"),
            failure=None,
        )
        self._exchanges[key] = exchange
        if exchange.resource_type not in {"eventsource", "websocket"}:
            self._in_flight.add(key)
        self.network._on_request(exchange)
        if key[0] in self._blocked:
            self.network.mark_blocked(exchange)

    def _on_outcome(self, key: tuple[str, int], method: str, params: dict) -> None:
        exchange = self._exchanges.get(key)
        if exchange is None:
            return

        if method == "network.responseStarted":
            self._on_response(exchange, params)
            return

        # Completed or failed: either way the exchange is over.
        self._in_flight.discard(key)
        del self._exchanges[key]
        if method == "network.fetchError":
            exchange.failure = params.get("errorText") or "request failed"
            self.network._on_request_failed(exchange)
        if exchange.resource_type in {"xhr", "fetch"}:
            request_id = params["request"]["request"]
            if exchange.post_data is None and exchange.method not in {"GET", "HEAD"}:
                self._collect(request_id, "request", exchange)
            if method == "network.responseCompleted":
                self._collect(request_id, "response", exchange)

    def _on_response(self, exchange: SimpleNamespace, params: dict) -> None:
        response = params["response"]
        if (
            exchange.resource_type == "document"
            and params.get("context") == self._context
        ):
            self._document_status = response["status"]
        self.network._on_response(
            SimpleNamespace(
                request=exchange,
                url=exchange.url,
                status=response["status"],
                status_text=response.get("statusText"),
                headers=headers_of(response),
                # The body does not exist yet; `_collect` adds it on completion.
                text=lambda: None,
            )
        )

    def _collect(self, request_id: str, data_type: str, exchange: SimpleNamespace) -> None:
        """Ask for a body. The reply arrives on the thread this runs on."""

        def received(reply: dict) -> None:
            if "error" in reply:
                log.debug("no %s body for %s", data_type, exchange.url)
                return
            self.network.attach_body(
                exchange, data_type, decode_bytes((reply.get("result") or {}).get("bytes"))
            )

        if self.connection is None:
            return
        try:
            self.connection.send(
                "network.getData", {"dataType": data_type, "request": request_id}, received
            )
        except BiDiError as exc:
            log.debug("could not ask for a body: %s", exc)

    def _on_log(self, params: dict) -> None:
        frames = (params.get("stackTrace") or {}).get("callFrames") or []
        text = params.get("text") or ""
        # Firefox files its own complaints, such as a CORS refusal, as
        # JavaScript errors. Nothing was thrown, so there is no stack or name.
        thrown = bool(frames) or error_message(text) != text
        if params.get("type") == "javascript" and thrown:
            self.console._on_page_error(
                SimpleNamespace(message=error_message(text), stack=format_stack(text, frames))
            )
            return
        level = params.get("method") or params.get("level") or "log"
        self.console._on_console(
            SimpleNamespace(
                text=text,
                type="warning" if level == "warn" else level,
                location=frames[0] if frames else {},
            )
        )


class ChromeGuard:
    """Holds requests back in Chrome, over a DevTools connection of its own.

    ChromeDriver handles one command at a time, so while it waits for a page to
    load it cannot also answer whether that page's requests may proceed, and
    both wait forever. Chrome itself has no such limit.
    """

    def __init__(self, debugger_address: str, target: str, observer: BiDiObserver) -> None:
        self._url = f"ws://{debugger_address}/devtools/page/{target}"
        self._observer = observer
        self._connection: BiDiConnection | None = None
        self._guard: Callable[[str, str, str | None], bool] | None = None

    def set(self, guard: Callable[[str, str, str | None], bool] | None) -> None:
        self._guard = guard
        if guard is not None and self._connection is None:
            self._connection = BiDiConnection(self._url, self._on_event)
            self._connection.call("Fetch.enable", {})
        elif guard is None and self._connection is not None:
            try:
                self._connection.call("Fetch.disable", {})
            finally:
                self._connection.close()
                self._connection = None

    def _on_event(self, method: str, params: dict) -> None:
        connection, guard = self._connection, self._guard
        if method != "Fetch.requestPaused" or connection is None:
            return
        request = params["request"]
        allowed = (
            guard is None
            or not changes_data(request["method"], request["url"])
            or guard(request["method"], request["url"], request.get("postData"))
        )
        answer = {"requestId": params["requestId"]}
        if not allowed:
            self._observer.mark_blocked(params.get("networkId") or "")
        if allowed:
            command = "Fetch.continueRequest"
        elif params.get("resourceType") == "Document":
            # "No content" leaves the page as it is, not on an error page.
            command = "Fetch.fulfillRequest"
            answer["responseCode"] = 204
        else:
            command = "Fetch.failRequest"
            answer["errorReason"] = "BlockedByClient"
        connection.send(command, answer, lambda _reply: None)


# -- translation ----------------------------------------------------------


def is_favicon(url: str) -> bool:
    """A browser asks for this on its own; the application never did.

    Playwright hides the request, so a missing icon must not fail a test here.
    """
    return url.split("?", 1)[0].endswith("/favicon.ico")


def resource_type(params: dict) -> str:
    """Classify a request using the vocabulary the recorder expects."""
    request = params.get("request") or {}
    reported = request.get("goog:resourceType")
    if reported:
        return str(reported).lower()

    initiator = request.get("initiatorType")
    if initiator == "xmlhttprequest":
        return "xhr"
    if initiator == "fetch":
        return "fetch"
    destination = request.get("destination") or ""
    if destination in {"document", "iframe", "frame"}:
        return "document"
    return {
        "style": "stylesheet",
        "image": "image",
        "font": "font",
        "script": "script",
        "manifest": "manifest",
        "audio": "media",
        "video": "media",
    }.get(destination, "other")


def headers_of(message: dict) -> dict[str, str]:
    return {
        header["name"].lower(): decode_bytes(header.get("value")) or ""
        for header in message.get("headers") or []
    }


def decode_bytes(value: dict | None) -> str | None:
    """A BiDi ``BytesValue`` as text; ``None`` when it is not text."""
    if not value:
        return None
    if value.get("type") != "base64":
        return value.get("value")
    try:
        return base64.b64decode(value.get("value") or "").decode("utf-8")
    except ValueError:
        return None


def error_message(text: str) -> str:
    """``TypeError: x`` -> ``x``, which is how an Error's message reads."""
    name, separator, rest = text.partition(": ")
    if separator and name.isidentifier() and name.endswith(("Error", "Exception")):
        return rest
    return text


def format_stack(text: str, frames: list[dict]) -> str:
    """A V8-style stack. BiDi counts lines from zero; stack traces from one."""
    lines = [text]
    for frame in frames:
        where = (
            f"{frame.get('url', '')}:{frame.get('lineNumber', 0) + 1}"
            f":{frame.get('columnNumber', 0) + 1}"
        )
        name = frame.get("functionName")
        lines.append(f"    at {name} ({where})" if name else f"    at {where}")
    return "\n".join(lines)
