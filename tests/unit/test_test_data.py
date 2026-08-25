"""The safe test-data provider."""

from __future__ import annotations

import re
from pathlib import Path

from webqa.tests.data import (
    SAFE_EMAIL_DOMAIN,
    TestDataProvider,
    value_for_field,
)


def test_generated_values_are_deterministic_for_a_seed() -> None:
    a = TestDataProvider(seed=7).resolve("{{random_email}}|{{random_password}}|{{random_name}}")
    b = TestDataProvider(seed=7).resolve("{{random_email}}|{{random_password}}|{{random_name}}")
    assert a == b


def test_different_seeds_differ() -> None:
    a = TestDataProvider(seed=1).resolve("{{random_email}}")
    b = TestDataProvider(seed=2).resolve("{{random_email}}")
    assert a != b


def test_emails_use_a_reserved_domain() -> None:
    """Generated identities must never be able to reach a real person."""
    provider = TestDataProvider(seed=3)
    for _ in range(20):
        assert provider.random_email().endswith(f"@{SAFE_EMAIL_DOMAIN}")


def test_generated_password_satisfies_common_rules() -> None:
    password = TestDataProvider(seed=5).random_password()
    assert len(password) >= 12
    assert re.search(r"[a-z]", password)
    assert re.search(r"[A-Z]", password)
    assert re.search(r"\d", password)


def test_phone_numbers_use_the_fictional_range() -> None:
    assert TestDataProvider(seed=9).random_phone().startswith("+1-555-")


def test_placeholders_are_stable_within_a_run() -> None:
    """A value used at register time must match the one used at login time."""
    provider = TestDataProvider(seed=11)
    first = provider.resolve("{{random_email}}")
    assert provider.resolve("Sign in as {{random_email}}") == f"Sign in as {first}"


def test_unstable_resolution_produces_fresh_values() -> None:
    provider = TestDataProvider(seed=11)
    first = provider.resolve("{{random_email}}", stable=False)
    second = provider.resolve("{{random_email}}", stable=False)
    assert first != second


def test_configured_credentials_win_for_test_placeholders() -> None:
    provider = TestDataProvider(seed=1, credentials={"email": "me@example.com", "password": "pw"})
    assert provider.resolve("{{test_email}}") == "me@example.com"
    assert provider.resolve("{{test_password}}") == "pw"


def test_unknown_placeholder_is_left_visible() -> None:
    provider = TestDataProvider()
    assert provider.resolve("{{no_such_thing}}") == "{{no_such_thing}}"
    assert provider.unknown_placeholders("{{no_such_thing}}") == ["no_such_thing"]


def test_text_without_placeholders_is_untouched() -> None:
    assert TestDataProvider().resolve("plain value") == "plain value"
    assert TestDataProvider().resolve(None) is None


def test_secret_values_excludes_identifiers() -> None:
    provider = TestDataProvider(
        credentials={"email": "me@example.com", "password": "hunter2", "username": "me"}
    )
    secrets = provider.secret_values()
    assert "hunter2" in secrets
    assert "me@example.com" not in secrets


def test_reset_replays_the_same_sequence() -> None:
    provider = TestDataProvider(seed=13)
    first = provider.resolve("{{random_email}}")
    provider.reset()
    assert provider.resolve("{{random_email}}") == first


def test_upload_fixtures_are_real_files(tmp_path: Path) -> None:
    provider = TestDataProvider(fixture_dir=tmp_path)
    text = provider.text_fixture()
    image = provider.image_fixture()
    assert text.is_file() and text.stat().st_size > 0
    assert image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_field_value_selection_follows_type_then_name() -> None:
    assert value_for_field("email", "email") == "{{random_email}}"
    assert value_for_field("pwd", "password") == "{{random_password}}"
    assert value_for_field("userEmail", "text") == "{{random_email}}"
    assert value_for_field("fullName", "text") == "{{random_name}}"
    assert value_for_field("bio", "textarea") == "{{random_text}}"
    assert value_for_field("avatar", "file") == "{{test_file}}"
    assert value_for_field("quantity", "text") == "{{random_number}}"
    assert value_for_field("mystery", "text") == "{{random_string}}"


def test_invalid_values_are_actually_invalid() -> None:
    provider = TestDataProvider()
    assert "@" not in provider.resolve("{{invalid_email}}")
    assert len(provider.resolve("{{weak_password}}")) < 8
    assert len(provider.resolve("{{long_string}}")) > 256
