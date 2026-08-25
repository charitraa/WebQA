"""Secret redaction -- the guarantee that credentials never leave the process."""

from __future__ import annotations

import json

from webqa.util.redaction import (
    REDACTED,
    is_sensitive_key,
    redact_body,
    redact_headers,
    redact_text,
    redact_url,
    redact_value,
)


def test_sensitive_keys_are_recognised() -> None:
    for key in [
        "password",
        "Password",
        "access_token",
        "refresh-token",
        "Authorization",
        "Cookie",
        "x-api-key",
        "apiKey",
        "clientSecret",
        "csrfToken",
    ]:
        assert is_sensitive_key(key), key


def test_harmless_keys_survive() -> None:
    for key in ["email", "username", "id", "title", "authenticated", "token_type"]:
        assert not is_sensitive_key(key), key


def test_jwt_is_removed_from_free_text() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.dBjftJeZ4CVPmB92K27uhbUJU1p1r_wW1g"
    assert jwt not in redact_text(f"Bearer {jwt} failed")


def test_provider_api_keys_are_removed() -> None:
    for secret in [
        "sk-abcdefghijklmnopqrstuvwxyz123456",
        "sk-ant-abcdefghijklmnopqrstuvwxyz",
        "ghp_abcdefghijklmnopqrstuvwxyz1234",
        "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
        "AKIAIOSFODNN7EXAMPLE",
    ]:
        assert secret not in redact_text(f"key={secret}")


def test_nested_structures_keep_keys_but_lose_values() -> None:
    payload = {
        "user": {"email": "a@b.com", "password": "hunter2"},
        "tokens": [{"access_token": "abc123"}],
        "count": 3,
    }
    result = redact_value(payload)
    assert result["user"]["email"] == "a@b.com"
    assert result["user"]["password"] == REDACTED
    assert result["tokens"][0]["access_token"] == REDACTED
    assert result["count"] == 3


def test_headers_are_redacted_case_insensitively() -> None:
    result = redact_headers({"Authorization": "Bearer abc123def456", "Accept": "application/json"})
    assert result["Authorization"] == REDACTED
    assert result["Accept"] == "application/json"


def test_url_query_credentials_are_redacted() -> None:
    result = redact_url("https://api.example.com/x?token=secret123&page=2")
    assert "secret123" not in result
    assert "page=2" in result


def test_url_userinfo_is_redacted() -> None:
    assert "alice:hunter2" not in redact_url("https://alice:hunter2@example.com/x")


def test_json_body_is_redacted_and_stays_valid_json() -> None:
    body = json.dumps({"email": "a@b.com", "password": "hunter2"})
    parsed = json.loads(redact_body(body))
    assert parsed["email"] == "a@b.com"
    assert parsed["password"] == REDACTED


def test_form_encoded_body_is_redacted() -> None:
    result = redact_body("email=a%40b.com&password=hunter2")
    assert "hunter2" not in result
    assert "email=" in result


def test_binary_body_is_summarised_not_dumped() -> None:
    assert redact_body(b"\x89PNG\r\n\x1a\n\xff\xfe").startswith("[binary:")


def test_known_secret_values_are_scrubbed_by_value() -> None:
    text = "login failed for correct-horse-battery"
    assert "correct-horse-battery" not in redact_text(text, ["correct-horse-battery"])


def test_inline_assignments_are_redacted() -> None:
    assert "hunter2" not in redact_text("password=hunter2 in the log")


def test_redaction_is_idempotent() -> None:
    once = redact_text("password=hunter2")
    assert redact_text(once) == once


def test_none_body_stays_none() -> None:
    assert redact_body(None) is None
