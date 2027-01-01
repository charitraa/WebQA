"""Safe, deterministic test data.

Two rules govern this module:

* **Never real people.** Every generated identity uses reserved example
  domains (RFC 2606) and obviously synthetic names. No real personal data is
  ever produced or required.
* **Deterministic by seed.** The same seed yields the same values, so a failing
  run can be reproduced exactly. The seed is recorded with each run.

Templates use ``{{placeholder}}`` syntax and are resolved just before a step
executes -- never at plan time, so plans stay readable and secret-free.
"""

from __future__ import annotations

import random
import re
import string
import struct
import zlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

#: Reserved for documentation and testing; can never reach a real inbox.
SAFE_EMAIL_DOMAIN = "example.com"
SAFE_INVALID_DOMAIN = "invalid"

PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")

#: Obviously synthetic name parts.
_FIRST_NAMES = (
    "Ada", "Blake", "Cleo", "Dara", "Emil", "Fern", "Gale", "Hana",
    "Idris", "Juno", "Kai", "Lior", "Mika", "Noor", "Omar", "Pax",
)
_LAST_NAMES = (
    "Tester", "Sample", "Example", "Fixture", "Demo", "Probe", "Trial", "Mock",
)


@dataclass
class TestDataProvider:
    """Generates safe placeholder values for test steps."""

    seed: int = 1337
    #: Credentials resolved from the environment, injected by the executor.
    credentials: dict[str, str] = field(default_factory=dict)
    #: Directory for generated upload fixtures.
    fixture_dir: Path | None = None

    _random: random.Random = field(init=False, repr=False)
    _cache: dict[str, str] = field(init=False, default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._random = random.Random(self.seed)

    # -- individual generators --------------------------------------------

    def _token(self, length: int = 8) -> str:
        alphabet = string.ascii_lowercase + string.digits
        return "".join(self._random.choice(alphabet) for _ in range(length))

    def random_email(self) -> str:
        return f"webqa+{self._token(8)}@{SAFE_EMAIL_DOMAIN}"

    def random_username(self) -> str:
        return f"webqa_{self._token(6)}"

    def random_password(self) -> str:
        """A password that satisfies common strength rules."""
        lower = "".join(self._random.choice(string.ascii_lowercase) for _ in range(6))
        upper = "".join(self._random.choice(string.ascii_uppercase) for _ in range(2))
        digits = "".join(self._random.choice(string.digits) for _ in range(3))
        symbol = self._random.choice("!@#$%^&*")
        characters = list(lower + upper + digits + symbol)
        self._random.shuffle(characters)
        return "".join(characters)

    def random_name(self) -> str:
        first = self._random.choice(_FIRST_NAMES)
        last = self._random.choice(_LAST_NAMES)
        return f"{first} {last}"

    def random_text(self, words: int = 8) -> str:
        vocabulary = (
            "webqa", "sample", "content", "fixture", "generated", "value",
            "placeholder", "record", "entry", "draft", "note", "item",
        )
        return " ".join(self._random.choice(vocabulary) for _ in range(words)).capitalize()

    def random_phone(self) -> str:
        """North American 555 range, reserved for fictional use."""
        return f"+1-555-{self._random.randint(100, 199):03d}-{self._random.randint(0, 9999):04d}"

    # -- placeholder table -------------------------------------------------

    def _generators(self) -> dict[str, callable]:
        today = date.today()
        return {
            # Identity
            "test_email": lambda: self.credentials.get("email") or self.random_email(),
            "test_password": lambda: self.credentials.get("password")
            or self.random_password(),
            "test_user": lambda: self.credentials.get("username")
            or self.credentials.get("email")
            or self.random_username(),
            "admin_email": lambda: self.credentials.get("admin_email") or self.random_email(),
            "admin_password": lambda: self.credentials.get("admin_password")
            or self.random_password(),
            # Fresh values
            "random_email": self.random_email,
            "random_username": self.random_username,
            "random_password": self.random_password,
            "random_name": self.random_name,
            "random_text": self.random_text,
            "random_string": lambda: self._token(12),
            "random_number": lambda: str(self._random.randint(1, 9999)),
            "test_phone": self.random_phone,
            # Deliberately invalid, for validation tests
            "invalid_email": lambda: f"not-an-email-{self._token(4)}",
            "weak_password": lambda: "123",
            "short_string": lambda: "a",
            "long_string": lambda: "w" * 512,
            "sql_like_string": lambda: "test' OR '1'='1",
            "script_like_string": lambda: "<script>webqa</script>",
            "unicode_string": lambda: "wébqä-ünïcodé-🧪",
            "whitespace_string": lambda: "   ",
            "empty_string": lambda: "",
            # Dates
            "today": lambda: today.isoformat(),
            "yesterday": lambda: (today - timedelta(days=1)).isoformat(),
            "tomorrow": lambda: (today + timedelta(days=1)).isoformat(),
            "past_date": lambda: (today - timedelta(days=365)).isoformat(),
            "future_date": lambda: (today + timedelta(days=365)).isoformat(),
            # Files
            "test_file": lambda: str(self.text_fixture()),
            "test_image": lambda: str(self.image_fixture()),
        }

    def known_placeholders(self) -> list[str]:
        return sorted(self._generators())

    # -- resolution --------------------------------------------------------

    def resolve(self, template: str | None, stable: bool = True) -> str | None:
        """Replace ``{{placeholder}}`` tokens in *template*.

        With *stable* set, a placeholder resolves to the same value for the
        lifetime of this provider, so ``{{random_email}}`` used in a register
        step and again in a login step refers to the same account.
        """
        if template is None:
            return None
        if "{{" not in template:
            return template

        generators = self._generators()

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            generator = generators.get(name)
            if generator is None:
                # An unknown placeholder is left intact so the failure is
                # visible rather than silently becoming an empty string.
                return match.group(0)
            if stable and name in self._cache:
                return self._cache[name]
            value = str(generator())
            if stable:
                self._cache[name] = value
            return value

        return PLACEHOLDER_RE.sub(replace, template)

    def unknown_placeholders(self, template: str | None) -> list[str]:
        """Placeholders in *template* that this provider cannot resolve."""
        if not template:
            return []
        known = set(self._generators())
        return [m.group(1) for m in PLACEHOLDER_RE.finditer(template) if m.group(1) not in known]

    def secret_values(self) -> list[str]:
        """Resolved credential values, so they can be scrubbed from evidence."""
        return [
            value
            for key, value in self.credentials.items()
            if key not in {"email", "admin_email", "username"} and value
        ]

    def reset(self) -> None:
        """Start a fresh run with the same seed."""
        self._random = random.Random(self.seed)
        self._cache.clear()

    # -- upload fixtures ---------------------------------------------------

    def _fixture_root(self) -> Path:
        root = self.fixture_dir or Path.cwd() / ".webqa" / "fixtures"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def text_fixture(self, name: str = "webqa-upload.txt") -> Path:
        path = self._fixture_root() / name
        if not path.exists():
            path.write_text(
                "This file was generated by WebQA for upload testing.\n", encoding="utf-8"
            )
        return path

    def image_fixture(self, name: str = "webqa-photo.png") -> Path:
        """A real photo-sized PNG: servers commonly refuse one that is tiny."""
        path = self._fixture_root() / name
        if not path.exists():
            path.write_bytes(_png(400, 300))
        return path

    def pdf_fixture(self, name: str = "webqa-upload.pdf") -> Path:
        """The smallest document PDF readers accept: one empty page."""
        path = self._fixture_root() / name
        if not path.exists():
            path.write_bytes(_EMPTY_PDF)
        return path


_EMPTY_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)

def _png(width: int, height: int) -> bytes:
    """A valid RGB image with a simple pattern in it."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        checksum = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)

    rows = b"".join(
        b"\0" + bytes(
            value
            for x in range(width)
            for value in (x * 255 // width, y * 255 // height, (x * y) % 256)
        )
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _normalise_hints(*parts: str | None) -> str:
    """Flatten naming hints into words that word-boundary patterns can match.

    Field names are rarely plain words: `userEmail`, `confirm_password` and
    `new-password` all need splitting before `\bemail\b` can match.
    """
    words: list[str] = []
    for part in parts:
        if not part:
            continue
        split = _CAMEL_BOUNDARY_RE.sub(" ", part)
        split = re.sub(r"[_\-.]+", " ", split)
        words.append(split.lower())
    return " ".join(words)


def value_for_field(
    field_name: str | None,
    input_type: str,
    label: str | None = None,
    placeholder: str | None = None,
) -> str:
    """Pick the placeholder template appropriate to a form field.

    Driven by the field's declared type first, then by naming hints -- the
    same signals a person filling the form in would use.
    """
    haystack = _normalise_hints(field_name, label, placeholder)

    by_type = {
        "email": "{{random_email}}",
        "password": "{{random_password}}",
        "tel": "{{test_phone}}",
        "number": "{{random_number}}",
        "date": "{{today}}",
        "datetime-local": "{{today}}",
        "url": "https://example.com",
        "search": "{{random_string}}",
        "file": "{{test_file}}",
        "textarea": "{{random_text}}",
    }
    if input_type in by_type:
        # A "confirm password" field must echo the password, not a new one.
        if input_type == "password" and re.search(r"confirm|repeat|verify|again|2", haystack):
            return "{{random_password}}"
        return by_type[input_type]

    if re.search(r"\bemail\b|e-mail", haystack):
        return "{{random_email}}"
    if re.search(r"pass(word)?\b", haystack):
        return "{{random_password}}"
    if re.search(r"user(name)?\b|handle|login", haystack):
        return "{{random_username}}"
    if re.search(r"\bname\b|full.?name|first|last|display", haystack):
        return "{{random_name}}"
    if re.search(r"phone|mobile|tel", haystack):
        return "{{test_phone}}"
    if re.search(r"title|subject|heading", haystack):
        return "{{random_text}}"
    if re.search(r"body|content|description|message|comment|bio|about", haystack):
        return "{{random_text}}"
    if re.search(r"\bdate\b|birthday|dob", haystack):
        return "{{today}}"
    if re.search(r"\b(url|website|link)\b", haystack):
        return "https://example.com"
    if re.search(r"\b(qty|quantity|amount|count|age|price)\b", haystack):
        return "{{random_number}}"
    return "{{random_string}}"
