"""Browser storage capture.

`localStorage`, `sessionStorage` and cookies are read for one reason: knowing
*which* keys an application set is often the difference between "the session
was established" and "the request succeeded but nothing was stored".

Values are never reported raw. A key that looks like a credential holder
(`authToken`, `refresh_token`, ...) has its value replaced at the moment of
capture, and every remaining value is truncated and scrubbed before it can
reach a result, a report or an evidence bundle. Cookies contribute names only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from webqa.util.logging import get_logger
from webqa.util.redaction import redact_value

log = get_logger("browser.storage")

#: Longest value kept per key. Storage is evidence of *shape*, not content.
MAX_VALUE_CHARS = 96

#: Guards against a page that has stuffed thousands of keys into storage.
MAX_KEYS = 200

#: The limits are passed in as an argument rather than formatted into the
#: source, so the script stays valid JavaScript that can be read as-is.
_READ_JS = """(limits) => {
    const read = (store) => {
        const out = {};
        try {
            const count = Math.min(store.length, limits.maxKeys);
            for (let i = 0; i < count; i++) {
                const key = store.key(i);
                out[key] = String(store.getItem(key) ?? "").slice(0, limits.maxValue);
            }
        } catch (e) {}
        return out;
    };
    return {
        localStorage: read(localStorage),
        sessionStorage: read(sessionStorage),
    };
}"""


@dataclass
class BrowserStorage:
    """What the browser was holding at one moment, with values redacted."""

    local_storage: dict[str, str] = field(default_factory=dict)
    session_storage: dict[str, str] = field(default_factory=dict)
    cookie_names: list[str] = field(default_factory=list)

    def keys(self) -> set[str]:
        """Every web-storage key present, which is what expectations assert on."""
        return set(self.local_storage) | set(self.session_storage)

    def as_mapping(self) -> dict[str, dict[str, str]]:
        """The shape expectations consume: ``{store: {key: value}}``."""
        return {
            "localStorage": dict(self.local_storage),
            "sessionStorage": dict(self.session_storage),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "localStorage": dict(self.local_storage),
            "sessionStorage": dict(self.session_storage),
            "cookies": list(self.cookie_names),
        }


def read(page, context=None, secret_values: list[str] | None = None) -> BrowserStorage:
    """Read storage from a live page. Never raises; an unreadable store is empty.

    `about:blank` has no storage at all, and a page can be navigating while
    this runs -- both produce an empty result rather than an error, because
    "nothing was stored" and "nothing could be read" are reported the same way
    by the browser and neither is a test failure on its own.
    """
    raw: dict[str, dict[str, str]] = {"localStorage": {}, "sessionStorage": {}}
    if page is not None:
        try:
            limits = {"maxKeys": MAX_KEYS, "maxValue": MAX_VALUE_CHARS}
            raw = page.evaluate(_READ_JS, limits) or raw
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read web storage: %s", exc)

    scrubbed = redact_value(raw, secret_values or [])
    return BrowserStorage(
        local_storage=_as_str_map(scrubbed.get("localStorage")),
        session_storage=_as_str_map(scrubbed.get("sessionStorage")),
        cookie_names=cookie_names(context),
    )


def cookie_names(context) -> list[str]:
    """Cookie names only. A cookie's value is a session credential."""
    if context is None:
        return []
    try:
        cookies = context.cookies()
    except Exception as exc:  # noqa: BLE001
        log.debug("could not read cookies: %s", exc)
        return []
    names = {str(cookie.get("name", "")) for cookie in cookies if cookie.get("name")}
    return sorted(names)


def _as_str_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}
