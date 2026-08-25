"""Evidence capture units: screenshots, storage and bundles.

No browser is needed here. What is checked is the promise the evidence layer
makes: it never reports a file it did not write, and nothing reaches disk with
a credential still in it.
"""

from __future__ import annotations

import json
from pathlib import Path

from webqa.browser import storage as browser_storage
from webqa.browser.console import ConsoleEntry
from webqa.browser.network import NetworkRecord
from webqa.browser.observer import Observation
from webqa.browser.screenshots import PNG_MAGIC, capture, enabled, retain_final
from webqa.debugger.evidence import MANIFEST_NAME, write_bundle
from webqa.tests.models import TestCategory
from webqa.tests.results import ExpectationResult, Outcome, StepResult, TestResult
from webqa.util.redaction import REDACTED

# -- fakes ----------------------------------------------------------------


class FakePage:
    """A page that writes whatever *content* it was given, or raises."""

    def __init__(self, content: bytes | None = PNG_MAGIC + b"body", url="http://app/x"):
        self.content_bytes = content
        self.url = url
        self.calls: list[dict] = []

    def screenshot(self, path, full_page=True, timeout=None):
        self.calls.append({"path": path, "full_page": full_page, "timeout": timeout})
        if self.content_bytes is None:
            raise RuntimeError("target page closed")
        Path(path).write_bytes(self.content_bytes)


class FakeStoragePage:
    def __init__(self, data, raises=False):
        self.data = data
        self.raises = raises

    def evaluate(self, script, arg=None):
        if self.raises:
            raise RuntimeError("Execution context was destroyed")
        return self.data


class FakeContext:
    def __init__(self, cookies=None, raises=False):
        self._cookies = cookies or []
        self.raises = raises

    def cookies(self):
        if self.raises:
            raise RuntimeError("context closed")
        return self._cookies


# -- screenshots ----------------------------------------------------------


def test_capture_writes_a_png_and_reports_its_size(tmp_path: Path) -> None:
    page = FakePage()
    path = tmp_path / "shots" / "final.png"

    shot = capture(page, path, full_page=True)

    assert shot is not None
    assert shot.path == path and path.is_file()
    assert shot.size_bytes == path.stat().st_size
    assert shot.url == "http://app/x"
    assert shot.captured_at
    # The directory is created on demand rather than assumed to exist.
    assert page.calls[0]["full_page"] is True


def test_a_failed_capture_reports_nothing_and_leaves_no_file(tmp_path: Path) -> None:
    path = tmp_path / "final.png"

    assert capture(FakePage(content=None), path) is None
    assert not path.exists()


def test_a_file_that_is_not_a_png_is_discarded(tmp_path: Path) -> None:
    """A truncated or HTML error page is not evidence, so it is not kept."""
    path = tmp_path / "final.png"

    assert capture(FakePage(content=b"<html>error</html>"), path) is None
    assert not path.exists()


def test_an_empty_file_is_discarded(tmp_path: Path) -> None:
    path = tmp_path / "final.png"

    assert capture(FakePage(content=b""), path) is None
    assert not path.exists()


def test_capture_survives_a_missing_page(tmp_path: Path) -> None:
    assert capture(None, tmp_path / "final.png") is None


def test_retention_policies() -> None:
    assert not enabled("off")
    assert enabled("on") and enabled("retain-on-failure")

    # "on" keeps everything; "off" keeps nothing.
    assert retain_final("on", passed=True) and retain_final("on", passed=False)
    assert not retain_final("off", passed=False)
    # The default keeps only what explains a failure.
    assert retain_final("retain-on-failure", passed=False)
    assert not retain_final("retain-on-failure", passed=True)


# -- storage --------------------------------------------------------------


def test_storage_keeps_keys_but_redacts_credential_values() -> None:
    page = FakeStoragePage(
        {
            "localStorage": {"authToken": "eyJhbGciOi.body.sig", "theme": "dark"},
            "sessionStorage": {"cartId": "42"},
        }
    )
    state = browser_storage.read(page, FakeContext([{"name": "sid"}, {"name": "csrf"}]))

    # Which keys exist is the evidence; the token itself never survives.
    assert state.local_storage["authToken"] == REDACTED
    assert state.local_storage["theme"] == "dark"
    assert state.keys() == {"authToken", "theme", "cartId"}
    assert state.cookie_names == ["csrf", "sid"]
    assert "REDACTED" in json.dumps(state.to_dict())


def test_storage_scrubs_a_known_password_by_value() -> None:
    page = FakeStoragePage(
        {"localStorage": {"draft": "typed hunter2 here"}, "sessionStorage": {}}
    )
    state = browser_storage.read(page, None, ["hunter2"])

    assert "hunter2" not in state.local_storage["draft"]


def test_unreadable_storage_is_empty_rather_than_an_error() -> None:
    state = browser_storage.read(FakeStoragePage({}, raises=True), FakeContext(raises=True))

    assert state.keys() == set()
    assert state.cookie_names == []


def test_storage_survives_a_page_that_returns_nothing() -> None:
    assert browser_storage.read(None, None).keys() == set()


# -- evidence bundles -----------------------------------------------------


def make_result(outcome: Outcome = Outcome.FAILED) -> TestResult:
    return TestResult(
        test_id="TEST-009",
        name="Forgot password",
        category=TestCategory.AUTHENTICATION,
        outcome=outcome,
        message="",
        final_url="http://app/forgot-password",
        storage_keys=["authToken"],
        git_commit="7a91c2",
        git_branch="main",
        steps=[
            StepResult(index=1, action="navigate", description="open", ok=True),
            StepResult(index=2, action="click", description="submit", ok=True),
        ],
        expectations=[
            ExpectationResult(
                kind="network_status_range",
                description="POST /api/auth/forgot-password succeeds",
                passed=False,
                observed="POST /api/auth/forgot-password -> 500",
            )
        ],
    )


def make_observation() -> Observation:
    record = NetworkRecord(
        method="POST",
        url="http://app/api/auth/forgot-password",
        path="/api/auth/forgot-password",
        resource_type="fetch",
        status=500,
        request_body='{"userEmail": "a@b.c"}',
    )
    entry = ConsoleEntry(
        level="pageerror",
        text="TypeError: Cannot read properties of undefined",
        location="http://app/src/pages/Dashboard.tsx:14:9",
        stack="TypeError\n    at Dashboard (http://app/src/pages/Dashboard.tsx:14:9)",
    )
    return Observation(
        url="http://app/forgot-password",
        path="/forgot-password",
        title="Forgot password",
        network=[record],
        console=[entry],
        storage={"localStorage": {"authToken": REDACTED}},
        cookies=["sid"],
        html="<html><body>hunter2</body></html>",
    )


def test_a_bundle_holds_every_artefact_and_lists_it(tmp_path: Path) -> None:
    directory = tmp_path / "evidence" / "test-009"
    shots = tmp_path / "screenshots" / "test-009"
    shots.mkdir(parents=True)
    (shots / "final.png").write_bytes(PNG_MAGIC)
    (shots / "01-before.png").write_bytes(PNG_MAGIC)
    trace = tmp_path / "traces" / "test-009.zip"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(b"PK\x03\x04trace")

    bundle = write_bundle(
        directory,
        make_result(),
        observation=make_observation(),
        screenshot_dir=shots,
        trace_path=trace,
        target_url="http://app",
        run_id="20260825-120000",
        secret_values=["hunter2"],
    )

    for name in (MANIFEST_NAME, "page.html", "page.txt", "console.log", "network.json"):
        assert (directory / name).is_file(), name
    assert (directory / "screenshots" / "final.png").is_file()
    assert (directory / "screenshots" / "01-before.png").is_file()
    assert (directory / "trace.zip").is_file()

    # Captured artefacts move into the bundle rather than being copied.
    assert not (shots / "final.png").exists()
    assert not trace.exists()

    manifest = json.loads((directory / MANIFEST_NAME).read_text())
    assert manifest["files"]["screenshot"] == "screenshots/final.png"
    assert manifest["files"]["trace"] == "trace.zip"
    assert manifest["outcome"] == "failed"
    assert manifest["test"]["id"] == "TEST-009"
    assert manifest["run_id"] == "20260825-120000"
    assert manifest["failed_expectations"] == [
        "POST /api/auth/forgot-password succeeds"
    ]
    assert manifest["observed"]["failed_requests"] == [
        "POST /api/auth/forgot-password -> 500"
    ]
    # Source frames are the browser's own, reported as observed, not resolved.
    assert manifest["observed"]["browser_source_frames"] == [
        "http://app/src/pages/Dashboard.tsx:14:9"
    ]
    assert bundle.path_for("screenshot") == directory / "screenshots" / "final.png"


def test_a_bundle_never_names_a_file_it_did_not_write(tmp_path: Path) -> None:
    """No screenshot, no trace and no DOM means those keys are simply absent."""
    directory = tmp_path / "evidence" / "test-002"
    observation = make_observation()
    observation.html = None

    bundle = write_bundle(directory, make_result(Outcome.ERROR), observation=observation)

    assert "screenshot" not in bundle.files
    assert "trace" not in bundle.files
    assert "dom_snapshot" not in bundle.files
    assert not (directory / "page.html").exists()

    manifest = json.loads((directory / MANIFEST_NAME).read_text())
    assert set(manifest["files"]) == set(bundle.files)
    for name in manifest["files"].values():
        assert (directory / name).exists()


def test_a_bundle_redacts_credentials_before_they_reach_disk(tmp_path: Path) -> None:
    directory = tmp_path / "evidence" / "test-003"
    observation = make_observation()
    observation.console[0].text = "login failed for hunter2"

    write_bundle(
        directory, make_result(), observation=observation, secret_values=["hunter2"]
    )

    console_log = (directory / "console.log").read_text()
    assert "hunter2" not in console_log
    assert REDACTED in console_log


def test_a_bundle_with_no_observation_still_records_the_verdict(tmp_path: Path) -> None:
    """An errored test may have no page left to read; the verdict still lands."""
    directory = tmp_path / "evidence" / "test-004"

    bundle = write_bundle(directory, make_result(Outcome.ERROR))

    manifest = json.loads(bundle.manifest_path.read_text())
    assert manifest["outcome"] == "error"
    assert "observed" not in manifest
    assert manifest["steps"][0]["action"] == "navigate"
