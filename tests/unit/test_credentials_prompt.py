"""Asking for a test login when one is needed and none is configured."""

from __future__ import annotations

import os

import pytest

from webqa.cli import run_support
from webqa.config.models import WebQAConfig
from webqa.tests.models import TestCase, TestCategory


@pytest.fixture
def asked(monkeypatch):
    """Answers each prompt from a list, and records what was asked."""
    monkeypatch.setenv("WEBQA_TEST_EMAIL", "")
    monkeypatch.setenv("WEBQA_TEST_PASSWORD", "")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    answers: list[str] = []
    prompts: list[tuple[str, bool]] = []

    def prompt(text, hide_input=False, **_):
        prompts.append((text, hide_input))
        return answers.pop(0)

    monkeypatch.setattr(run_support.typer, "prompt", prompt)
    return answers, prompts


def make(needs: bool) -> list[TestCase]:
    return [
        TestCase(
            id="T", name="t", category=TestCategory.FUNCTIONAL, requires_credentials=needs
        )
    ]


def test_answers_become_the_test_account(asked) -> None:
    answers, prompts = asked
    answers += ["some-user", "pw"]
    config = WebQAConfig()
    run_support.ask_for_credentials(config, make(True))
    account = config.auth.test_user.resolve()
    assert (account["email"], account["password"]) == ("some-user", "pw")
    assert prompts[1] == ("Password", True)


def test_nothing_is_asked_when_it_is_not_needed(asked) -> None:
    _, prompts = asked
    run_support.ask_for_credentials(WebQAConfig(), make(False))
    assert prompts == []


def test_enter_skips(asked) -> None:
    answers, _ = asked
    answers.append("")
    run_support.ask_for_credentials(WebQAConfig(), make(True))
    assert not os.environ["WEBQA_TEST_PASSWORD"]
