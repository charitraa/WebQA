"""Test execution.

Runs a plan's tests in a real browser and produces :class:`TestResult` records.

The rule that governs this module: a test is marked `PASSED` only after every
step ran and every hard expectation was checked against a real observation.
A test that cannot run is `SKIPPED` with the reason; a test whose steps break
is `ERROR`. Nothing is ever assumed to have worked.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from webqa.analyzer.models import GitInfo
from webqa.browser.actions import ActionContext, ActionExecutor
from webqa.browser.dom import snapshot
from webqa.browser.manager import BrowserManager
from webqa.config.models import WebQAConfig
from webqa.tests.assertions import Observation, evaluate_all
from webqa.tests.data import TestDataProvider
from webqa.tests.models import ActionType, TestCase, TestPlan, TestStep
from webqa.tests.results import (
    ConsoleSummary,
    NetworkSummary,
    Outcome,
    RunSummary,
    StepResult,
    TestResult,
)
from webqa.util.logging import get_logger
from webqa.util.paths import safe_slug

log = get_logger("executor")


def _fresh_seed() -> int:
    """A run seed that differs between runs but is recorded for replay."""
    import secrets

    return secrets.randbelow(2**31)


def _stable_hash(text: str) -> int:
    """A hash that does not change between processes, unlike ``hash()``."""
    import hashlib

    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:8], 16)

ProgressCallback = Callable[[str, object], None]


class ExecutionBlocked(RuntimeError):
    """The run cannot proceed, for example because the target is unreachable."""


@dataclass
class SkipReason:
    """Why a test will not be run. Recorded, never silently dropped."""

    reason: str


class TestExecutor:
    """Runs tests against a live application."""

    def __init__(
        self,
        config: WebQAConfig,
        base_url: str,
        git_info: GitInfo | None = None,
        on_event: ProgressCallback | None = None,
        seed: int | None = None,
    ) -> None:
        self.config = config
        self.base_url = base_url.rstrip("/")
        self.git_info = git_info or GitInfo()
        self.on_event = on_event or (lambda _kind, _payload: None)

        # A fixed seed would make every run register the same identity, so the
        # second run against a persistent server collides. The seed is random
        # by default and reported, so any run can be replayed with `--seed`.
        self.seed = seed if seed is not None else _fresh_seed()
        self.credentials = dict(config.auth.test_user.resolve())
        for key, value in config.auth.admin_user.resolve().items():
            self.credentials[f"admin_{key}"] = value
        self.data = self._data_provider_for("webqa")
        self.secret_values = self.data.secret_values()
        self.manager: BrowserManager | None = None
        #: Login procedure per account, discovered from the plan.
        self._login_steps: dict[str, list[TestStep]] = {}

    def _data_provider_for(self, test_id: str) -> TestDataProvider:
        """A provider seeded per test.

        Deriving the seed from the run seed and the test id keeps a run fully
        reproducible while ensuring two tests never generate the same email.
        """
        derived = (self.seed * 1_000_003 + _stable_hash(test_id)) % (2**31)
        return TestDataProvider(
            seed=derived,
            credentials=dict(self.credentials),
            fixture_dir=self.config.webqa_dir / "fixtures",
        )

    # -- public -----------------------------------------------------------

    def run(self, tests: list[TestCase], plan: TestPlan | None = None) -> RunSummary:
        """Run *tests*, launching one browser for the whole batch."""
        started = time.monotonic()
        summary = RunSummary(
            target_url=self.base_url, browser=self.config.browser.browser, seed=self.seed
        )

        if plan is not None:
            self._learn_login_procedure(plan)

        runnable, skipped = self._partition(tests)
        summary.results.extend(skipped)

        if not runnable:
            summary.duration_ms = round((time.monotonic() - started) * 1000, 1)
            return summary

        manager = BrowserManager(
            self.config, self.secret_values, trace_dir=self.config.traces_dir
        )
        self.manager = manager
        try:
            info = manager.start()
            self.on_event(
                "browser_launched",
                f"{info.browser_name} {info.version} (headless={info.headless})",
            )
            for index, test in enumerate(runnable, start=1):
                self.on_event("test_start", (index, len(runnable), test))
                result = self._run_one(test)
                summary.results.append(result)
                self.on_event("test_end", result)
        finally:
            manager.stop()
            self.manager = None

        summary.results.sort(key=lambda r: r.test_id)
        summary.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return summary

    # -- planning ----------------------------------------------------------

    def _partition(self, tests: list[TestCase]) -> tuple[list[TestCase], list[TestResult]]:
        """Split tests into runnable and skipped, recording every skip reason."""
        runnable: list[TestCase] = []
        skipped: list[TestResult] = []
        have_credentials = bool(self.config.auth.test_user.resolve().get("password"))

        for test in tests:
            reason: str | None = None
            if not test.enabled:
                reason = "disabled in the plan"
            elif test.destructive and not self.config.security.allow_destructive_actions:
                reason = (
                    "changes server state; enable security.allow_destructive_actions to run it"
                )
            elif any(pre.kind == "out_of_band" for pre in test.preconditions):
                detail = next(
                    (pre.detail for pre in test.preconditions if pre.kind == "out_of_band"), ""
                )
                reason = f"needs {detail or 'input WebQA cannot obtain'}"
            elif test.requires_credentials and not have_credentials:
                missing = ", ".join(self.config.auth.test_user.missing_env()) or "test account"
                reason = f"needs test credentials ({missing})"

            if reason:
                skipped.append(self._skipped_result(test, reason))
            else:
                runnable.append(test)
        return runnable, skipped

    def _skipped_result(self, test: TestCase, reason: str) -> TestResult:
        return TestResult(
            test_id=test.id,
            name=test.name,
            category=test.category,
            outcome=Outcome.SKIPPED,
            message=reason,
            git_commit=self.git_info.commit,
            git_branch=self.git_info.branch,
            git_dirty=self.git_info.dirty,
        )

    def _learn_login_procedure(self, plan: TestPlan) -> None:
        """Reuse the plan's own login test as the sign-in procedure.

        This keeps `login_as` honest: it signs in the same way a user would,
        through the real form, rather than injecting a token WebQA invented.
        """
        for test in plan.tests:
            if test.workflow_id != "wf:auth:login" or "negative" in test.tags:
                continue
            steps = [
                step
                for step in test.steps
                if step.action
                in {ActionType.NAVIGATE, ActionType.FILL, ActionType.CLICK, ActionType.WAIT}
            ]
            if steps:
                self._login_steps["test_user"] = steps
                return

    # -- running one test --------------------------------------------------

    def _run_one(self, test: TestCase) -> TestResult:
        assert self.manager is not None
        manager = self.manager
        started = time.monotonic()

        manager.network.clear()
        manager.console.clear()
        self.data = self._data_provider_for(test.id)

        result = TestResult(
            test_id=test.id,
            name=test.name,
            category=test.category,
            outcome=Outcome.ERROR,
            started_at=datetime.now(UTC).isoformat(),
            git_commit=self.git_info.commit,
            git_branch=self.git_info.branch,
            git_dirty=self.git_info.dirty,
        )

        action_context = ActionContext(
            base_url=self.base_url,
            resolve_value=self.data.resolve,
            login=self._make_login(test),
            upload_root=self.config.webqa_dir / "fixtures",
        )
        executor = ActionExecutor(manager, action_context)

        # Every test starts from a clean browser so results do not depend on
        # the order tests happened to run in.
        manager.set_offline(False)
        self._reset_between_tests(executor)

        halted = False
        for index, step in enumerate(test.steps, start=1):
            network_mark = manager.network.mark()
            console_mark = manager.console.mark()

            outcome = executor.execute(step)

            if step.action is ActionType.LOGIN_AS and outcome.ok:
                # Signing in is setup. Without this, every authenticated test
                # inherits the console errors and requests of the login flow
                # and reports them as its own findings.
                manager.network.clear()
                manager.console.clear()
                network_mark = manager.network.mark()
                console_mark = manager.console.mark()

            step_result = StepResult(
                index=index,
                action=step.action.value,
                description=step.describe(),
                ok=outcome.ok,
                detail=outcome.detail,
                error=outcome.error,
                selector_strategy=outcome.selector_strategy,
                duration_ms=outcome.duration_ms,
                network=[r.describe() for r in manager.network.since(network_mark)],
                console_errors=[
                    e.text for e in manager.console.since(console_mark) if e.is_error
                ],
            )
            result.steps.append(step_result)
            self.on_event("step", step_result)

            if not outcome.ok and not step.optional:
                result.message = f"step {index} ({step.action.value}) failed: {outcome.error}"
                halted = True
                break

        # Always restore the network, even when a step failed mid-test.
        manager.set_offline(False)

        # Give the app a bounded moment to finish reacting before judging it.
        # Bounded, so a stuck loading state is still observed as stuck.
        if not halted:
            executor.settle(timeout_ms=1_000)

        observation = self._observe(manager)
        result.final_url = observation.url
        result.storage_keys = sorted(observation.storage_keys())
        result.network = [_summarise_request(r) for r in observation.network]
        result.console = [_summarise_console(c) for c in observation.console]
        result.selector_failures = list(action_context.failed_selectors)

        result.expectations = evaluate_all(test.expected, observation)

        if halted:
            result.outcome = Outcome.ERROR
        elif result.failed_expectations():
            result.outcome = Outcome.FAILED
        else:
            result.outcome = Outcome.PASSED

        result.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return result

    def _reset_between_tests(self, executor: ActionExecutor) -> None:
        """Return the browser to a known state before a test's own steps."""
        assert self.manager is not None
        page = self.manager.page
        try:
            # Storage is origin-scoped, so the app must be loaded to clear it.
            if urlsplit(page.url).scheme not in {"http", "https"}:
                page.goto(self.base_url, wait_until="domcontentloaded")
            self.manager.reset_state()
        except Exception as exc:  # noqa: BLE001 - a dirty start is reported, not fatal
            log.debug("could not reset browser state: %s", exc)

    def _observe(self, manager: BrowserManager) -> Observation:
        """Capture the final state the expectations will be judged against."""
        page_snapshot = snapshot(manager.page)
        return Observation(
            url=page_snapshot.url,
            path=page_snapshot.path,
            title=page_snapshot.title,
            visible_text=page_snapshot.visible_text,
            network=list(manager.network.records),
            console=list(manager.console.entries),
            storage=manager.read_storage(),
            element_names=[e.name for e in page_snapshot.elements if e.name],
        )

    # -- login -------------------------------------------------------------

    def _make_login(self, test: TestCase):
        """Build the `login_as` procedure for this test."""

        def login(account: str) -> str:
            assert self.manager is not None
            steps = self._login_steps.get(account) or self._login_steps.get("test_user")
            if not steps:
                raise RuntimeError(
                    "no login procedure is known; the plan has no login test to reuse"
                )
            account_config = (
                self.config.auth.admin_user
                if account == "admin_user"
                else self.config.auth.test_user
            )
            credentials = account_config.resolve()
            if not credentials.get("password"):
                raise RuntimeError(f"no credentials configured for {account}")

            data = TestDataProvider(
                seed=self.data.seed,
                credentials=(
                    {**credentials, "admin_email": credentials.get("email", "")}
                    if account == "admin_user"
                    else credentials
                ),
                fixture_dir=self.config.webqa_dir / "fixtures",
            )
            inner_context = ActionContext(
                base_url=self.base_url, resolve_value=data.resolve, login=None
            )
            inner = ActionExecutor(self.manager, inner_context)

            for step in steps:
                outcome = inner.execute(step)
                if not outcome.ok:
                    raise RuntimeError(
                        f"login step '{step.describe()}' failed: {outcome.error}"
                    )
            self.manager.page.wait_for_timeout(500)
            return f"signed in as {account}"

        return login


# -- helpers --------------------------------------------------------------


def _summarise_request(record) -> NetworkSummary:
    return NetworkSummary(
        method=record.method,
        path=record.path,
        status=record.status,
        failed=record.failed,
        failure_text=record.failure_text,
        duration_ms=record.duration_ms,
    )


def _summarise_console(entry) -> ConsoleSummary:
    return ConsoleSummary(
        level=entry.level, text=entry.text, location=entry.location, stack=entry.stack
    )


def result_filename(result: TestResult) -> str:
    return f"{result.test_id.lower()}-{safe_slug(result.name, 40)}"


def check_target_reachable(url: str, timeout: float = 5.0) -> str | None:
    """Return an error message when *url* cannot be reached, else ``None``.

    Checked before launching a browser so an unreachable app produces one clear
    message instead of a screenful of navigation timeouts.
    """
    import httpx

    try:
        response = httpx.get(url, timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        return f"{url} is not reachable: {exc}"
    if response.status_code >= 500:
        return f"{url} returned HTTP {response.status_code}"
    return None


def evidence_path(config: WebQAConfig, result: TestResult) -> Path:
    return config.evidence_dir / result_filename(result)
