"""Evidence capture against a real browser.

The unit tests check the rules; these check that a real Chromium run actually
produces the artefacts those rules govern -- a PNG that opens, the page's own
DOM, and a bundle only when something needs explaining.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from webqa.browser.screenshots import PNG_MAGIC
from webqa.debugger.evidence import MANIFEST_NAME
from webqa.tests.executor import TestExecutor
from webqa.tests.models import (
    ActionType,
    Expectation,
    TestCase,
    TestCategory,
    TestStep,
)
from webqa.tests.models import (
    ExpectationKind as K,
)
from webqa.tests.results import Outcome

pytestmark = pytest.mark.integration


@pytest.fixture
def executor(browser_config, fixture_app, playwright_available):
    return TestExecutor(browser_config, base_url=fixture_app, seed=7)


def make_test(steps, expected, name="Example") -> TestCase:
    return TestCase(
        id="TEST-001",
        name=name,
        category=TestCategory.FUNCTIONAL,
        steps=steps,
        expected=expected,
    )


FAILING_TEST = make_test(
    [
        TestStep(action=ActionType.NAVIGATE, target="/"),
        TestStep(action=ActionType.CLICK, target="Fetch Bad"),
    ],
    [Expectation(kind=K.NETWORK_STATUS_RANGE, target="GET /api/bad", value="2xx")],
    name="Bad fetch",
)

PASSING_TEST = make_test(
    [
        TestStep(action=ActionType.NAVIGATE, target="/"),
        TestStep(action=ActionType.CLICK, target="Fetch OK"),
    ],
    [Expectation(kind=K.NETWORK_STATUS_RANGE, target="GET /api/ok", value="2xx")],
    name="Good fetch",
)


def bundle_dir(config, result) -> Path:
    assert result.evidence_dir, "a failure must record where its evidence went"
    return config.project_root / result.evidence_dir


# -- bundles --------------------------------------------------------------


def test_a_failing_test_leaves_a_complete_evidence_bundle(executor, browser_config) -> None:
    result = executor.run([FAILING_TEST]).results[0]
    assert result.outcome is Outcome.FAILED

    directory = bundle_dir(browser_config, result)
    manifest = json.loads((directory / MANIFEST_NAME).read_text())

    # Everything the manifest names must exist -- no phantom evidence.
    assert manifest["files"]
    for name in manifest["files"].values():
        assert (directory / name).exists(), name

    assert manifest["outcome"] == "failed"
    assert manifest["test"]["name"] == "Bad fetch"
    assert manifest["observed"]["failed_requests"] == ["GET /api/bad -> 500"]

    # The screenshot is a real PNG, not a placeholder.
    screenshot = directory / "screenshots" / "final.png"
    assert screenshot.is_file()
    assert screenshot.read_bytes()[:8] == PNG_MAGIC
    assert result.screenshot == str(Path(result.evidence_dir) / "screenshots/final.png")

    # The DOM snapshot is the page the browser actually had.
    html = (directory / "page.html").read_text()
    assert "Fixture App" in html and "<button" in html
    assert result.dom_snapshot

    # The network record carries the failing exchange with its response body.
    network = json.loads((directory / "network.json").read_text())
    bad = [r for r in network if r["path"] == "/api/bad"]
    assert bad and bad[0]["status"] == 500
    assert "boom" in (bad[0]["response_body"] or "")


def test_a_passing_test_keeps_nothing_by_default(executor, browser_config) -> None:
    """`retain-on-failure` means a pass leaves no screenshot and no bundle."""
    result = executor.run([PASSING_TEST]).results[0]
    assert result.outcome is Outcome.PASSED

    assert result.evidence_dir is None
    assert result.screenshot is None
    assert not list(browser_config.evidence_dir.rglob("*.png"))
    assert not list(browser_config.screenshots_dir.rglob("*.png"))
    # Not even an empty directory is left behind.
    assert not list(browser_config.screenshots_dir.iterdir())


def test_an_errored_test_is_bundled_too(executor, browser_config) -> None:
    """A step that could not run needs explaining as much as a failed one."""
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.CLICK, target="No Such Button"),
        ],
        [Expectation(kind=K.NO_CONSOLE_ERRORS)],
        name="Missing control",
    )
    result = executor.run([test]).results[0]
    assert result.outcome is Outcome.ERROR

    manifest = json.loads((bundle_dir(browser_config, result) / MANIFEST_NAME).read_text())
    assert manifest["outcome"] == "error"
    assert manifest["selector_failures"]


# -- policies -------------------------------------------------------------


def test_screenshot_on_keeps_the_image_for_a_pass(executor, browser_config) -> None:
    browser_config.browser.screenshot = "on"
    result = executor.run([PASSING_TEST]).results[0]

    assert result.outcome is Outcome.PASSED
    assert result.screenshot is not None
    image = browser_config.project_root / result.screenshot
    assert image.is_file() and image.read_bytes()[:8] == PNG_MAGIC
    # It stays in the screenshots tree; nothing failed, so nothing is bundled.
    assert browser_config.screenshots_dir in image.parents
    assert result.evidence_dir is None


def test_screenshot_off_captures_nothing(executor, browser_config) -> None:
    browser_config.browser.screenshot = "off"
    result = executor.run([FAILING_TEST]).results[0]

    assert result.outcome is Outcome.FAILED
    assert result.screenshot is None
    assert not list(browser_config.webqa_dir.rglob("*.png"))
    # The rest of the evidence is still collected.
    assert (bundle_dir(browser_config, result) / "page.html").is_file()


def test_an_explicit_screenshot_step_is_captured_and_kept(executor, browser_config) -> None:
    """A screenshot the plan asked for survives even when the test passes."""
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.SCREENSHOT, target="landing"),
            TestStep(action=ActionType.CLICK, target="Fetch OK"),
        ],
        [Expectation(kind=K.NETWORK_STATUS_RANGE, target="GET /api/ok", value="2xx")],
    )
    result = executor.run([test]).results[0]
    assert result.outcome is Outcome.PASSED

    step = result.steps[1]
    assert step.ok and step.screenshot
    image = browser_config.project_root / step.screenshot
    assert image.is_file() and image.read_bytes()[:8] == PNG_MAGIC
    assert image.name == "01-landing.png"


def test_explicit_screenshots_move_into_the_bundle_on_failure(
    executor, browser_config
) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.SCREENSHOT, target="landing"),
            TestStep(action=ActionType.CLICK, target="Fetch Bad"),
        ],
        [Expectation(kind=K.NETWORK_STATUS_RANGE, target="GET /api/bad", value="2xx")],
    )
    result = executor.run([test]).results[0]
    assert result.outcome is Outcome.FAILED

    step = result.steps[1]
    # The recorded path follows the image into the bundle.
    assert step.screenshot.endswith("screenshots/01-landing.png")
    assert (browser_config.project_root / step.screenshot).is_file()
    assert result.evidence_dir in step.screenshot


def test_a_trace_is_kept_for_a_failure_and_dropped_for_a_pass(
    executor, browser_config
) -> None:
    browser_config.browser.trace = "retain-on-failure"
    summary = executor.run([FAILING_TEST, PASSING_TEST])
    failed = next(r for r in summary.results if r.outcome is Outcome.FAILED)
    passed = next(r for r in summary.results if r.outcome is Outcome.PASSED)

    trace = bundle_dir(browser_config, failed) / "trace.zip"
    assert trace.is_file() and trace.stat().st_size > 0
    assert failed.trace == str(Path(failed.evidence_dir) / "trace.zip")

    assert passed.trace is None
    assert not list(browser_config.traces_dir.rglob("*.zip"))


# -- failure analysis ------------------------------------------------------


def test_a_failure_is_investigated_and_the_bundle_records_it(
    executor, browser_config
) -> None:
    result = executor.run([FAILING_TEST]).results[0]
    assert result.outcome is Outcome.FAILED

    assert result.analysis is not None
    kinds = [signal.kind.value for signal in result.analysis.signals]
    assert "http_error" in kinds

    # No project was scanned, so no source claim may be made.
    assert not result.analysis.analysis_available
    cause = result.analysis.primary()
    assert cause.confidence.value == "unknown"
    assert not cause.sources

    manifest = json.loads((bundle_dir(browser_config, result) / MANIFEST_NAME).read_text())
    assert manifest["analysis"]["signals"]
    assert manifest["analysis"]["causes"][0]["confidence"] == "unknown"


def test_a_passing_test_is_not_investigated(executor) -> None:
    result = executor.run([PASSING_TEST]).results[0]

    assert result.outcome is Outcome.PASSED
    assert result.analysis is None


# -- storage and cookies ---------------------------------------------------


def test_a_result_records_storage_keys_but_no_values(executor, browser_config) -> None:
    test = make_test(
        [
            TestStep(action=ActionType.NAVIGATE, target="/"),
            TestStep(action=ActionType.FILL, target="Email", value="test@example.com"),
            TestStep(action=ActionType.FILL, target="Password", value="pw-correct"),
            TestStep(action=ActionType.CLICK, target="Sign in"),
        ],
        [Expectation(kind=K.STORAGE_HAS, target="authToken")],
    )
    result = executor.run([test]).results[0]

    assert result.outcome is Outcome.PASSED
    assert "authToken" in result.storage_keys
    # The token's value is nowhere in the serialised result.
    assert "fixture-token" not in json.dumps(result.to_dict())
