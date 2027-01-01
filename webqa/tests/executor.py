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

from webqa.analyzer.models import GitInfo, ProjectAnalysis
from webqa.browser import screenshots
from webqa.browser.actions import ActionContext, ActionExecutor
from webqa.browser.manager import BrowserManager, create_manager
from webqa.browser.observer import Observation, observe
from webqa.browser.screenshots import Screenshot
from webqa.config.models import WebQAConfig
from webqa.debugger.evidence import write_bundle
from webqa.debugger.root_cause import RootCauseAnalyzer
from webqa.tests.assertions import evaluate, evaluate_all
from webqa.tests.data import TestDataProvider
from webqa.tests.models import (
    ActionType,
    ExpectationKind,
    TestCase,
    TestPlan,
    TestStep,
)
from webqa.tests.results import (
    ConsoleSummary,
    NetworkSummary,
    Outcome,
    RunSummary,
    StepResult,
    TestResult,
)
from webqa.util.logging import get_logger
from webqa.util.paths import relative_to_root, safe_slug

log = get_logger("executor")

#: How long a redirect may take. Query libraries commonly retry a refused
#: request three times with growing delays, which alone is seven seconds.
REDIRECT_SECONDS = 15.0


def _new_run_id() -> str:
    """Names this run's screenshot, trace and evidence directories."""
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S")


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
        analysis: ProjectAnalysis | None = None,
    ) -> None:
        self.config = config
        self.base_url = base_url.rstrip("/")
        self.git_info = git_info or GitInfo()
        #: The source understanding failures are explained against. Without it
        #: a failure is still recorded in full; it just cannot be traced back
        #: to a file.
        self.analysis = analysis
        self.debugger = RootCauseAnalyzer(config.project_root, analysis)
        self.on_event = on_event or (lambda _kind, _payload: None)

        # A fixed seed would make every run register the same identity, so the
        # second run against a persistent server collides. The seed is random
        # by default and reported, so any run can be replayed with `--seed`.
        self.seed = seed if seed is not None else _fresh_seed()
        self.run_id = _new_run_id()
        self.credentials = dict(config.auth.test_user.resolve())
        for key, value in config.auth.admin_user.resolve().items():
            self.credentials[f"admin_{key}"] = value
        self.data = self._data_provider_for("webqa")
        self.secret_values = self.data.secret_values()
        self.manager: BrowserManager | None = None
        #: Login procedure per account, discovered from the plan.
        self._login_steps: dict[str, list[TestStep]] = {}
        #: Why signing in failed, per account. Retrying a refused login for
        #: every test would be slow, and can lock the account.
        self._login_failures: dict[str, str] = {}
        self._remote_hosts: set[str] = set()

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
            target_url=self.base_url,
            browser=self.config.browser.browser,
            seed=self.seed,
            run_id=self.run_id,
        )

        if plan is not None:
            self._learn_login_procedure(plan)

        runnable, skipped = self._partition(tests)
        summary.results.extend(skipped)

        if not runnable:
            summary.duration_ms = round((time.monotonic() - started) * 1000, 1)
            return summary

        manager = create_manager(
            self.config, self.secret_values, trace_dir=self.config.traces_dir
        )
        self.manager = manager
        try:
            info = manager.start()
            summary.browser = info.browser_name
            self.on_event(
                "browser_launched",
                f"{info.browser_name} {info.version} (headless={info.headless})",
            )
            for index, test in enumerate(runnable, start=1):
                self.on_event("test_start", (index, len(runnable), test))
                blocked = self._login_blocking(test)
                result = self._skipped_result(test, blocked) if blocked else self._run_one(test)
                summary.results.append(result)
                self.on_event("test_end", result)
        finally:
            manager.stop()
            self.manager = None
            # An all-passing run retains nothing, so it should leave no
            # directories behind either.
            _prune_empty(self.config.screenshots_dir / self.run_id)
            _prune_empty(self.config.traces_dir / self.run_id)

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

    def _login_blocking(self, test: TestCase) -> str | None:
        """Why *test* cannot run, when it needs a login that already failed.

        The first test to try reports the failure. Repeating it for every
        other test would bury one problem under a dozen copies of itself.
        """
        for step in test.steps:
            if step.action is ActionType.LOGIN_AS:
                failure = self._login_failures.get(step.target or "test_user")
                if failure:
                    return f"needs a signed-in user, but {failure}"
        return None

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

        capture_dir = self.config.screenshots_dir / self.run_id / result_filename(result)
        trace_target = self.config.traces_dir / self.run_id / f"{result_filename(result)}.zip"
        manager.start_test_trace(f"{test.id} {test.name}")

        action_context = ActionContext(
            base_url=self.base_url,
            resolve_value=self.data.resolve,
            login=self._make_login(test),
            upload_root=self.config.webqa_dir / "fixtures",
            screenshot_dir=capture_dir,
            screenshot_policy=self.config.browser.screenshot,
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
                screenshot=self._relative(outcome.data.path)
                if isinstance(outcome.data, Screenshot)
                else None,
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

            self._await_location(manager, test)

        observation = self._observe(manager, capture_dir)
        self._warn_about_remote_api(observation)
        result.final_url = observation.url
        result.storage_keys = sorted(observation.storage_keys())
        result.cookies = list(observation.cookies)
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

        if result.outcome in {Outcome.FAILED, Outcome.ERROR}:
            result.analysis = self.debugger.analyse(result, observation)

        self._store_evidence(result, observation, capture_dir, trace_target)

        result.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return result

    def _await_location(self, manager: BrowserManager, test: TestCase) -> None:
        """Give a redirect time to happen before judging where the browser is.

        A route guard often asks the server who the visitor is, and retries
        before giving up. Judging it mid-check would report a working guard as
        broken. A browser already in the right place does not wait at all.
        """
        wanted = [
            e
            for e in test.expected
            if not e.soft
            and e.kind in {ExpectationKind.URL_MATCHES, ExpectationKind.URL_NOT_MATCHES}
        ]
        deadline = time.monotonic() + REDIRECT_SECONDS
        while wanted and time.monotonic() < deadline:
            url = manager.page.url
            here = Observation(url=url, path=urlsplit(url).path)
            if all(evaluate(e, here).passed for e in wanted):
                return
            manager.page.wait_for_timeout(250)

    def _warn_about_remote_api(self, observation: Observation) -> None:
        """Say so, once, when a local frontend is talking to a remote backend."""
        for record in observation.network:
            host = urlsplit(record.url).hostname or ""
            prefixes = tuple(self.config.application.api_prefixes)
            if (
                record.is_api
                and prefixes
                and record.path.startswith(prefixes)
                and host not in self.config.security.allowed_hosts
                and host not in self._remote_hosts
            ):
                self._remote_hosts.add(host)
                self.on_event("remote_api", host)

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

    def _observe(self, manager: BrowserManager, capture_dir: Path) -> Observation:
        """Capture the final state the expectations will be judged against.

        The final screenshot is taken here, before the verdict exists, because
        this is the only moment the page still looks the way it did when the
        test ended. Whether it is *kept* is decided afterwards, once the
        outcome is known.
        """
        final_shot: Path | None = None
        if screenshots.enabled(self.config.browser.screenshot):
            final_shot = capture_dir / "final.png"
        return observe(
            manager,
            screenshot_path=final_shot,
            secret_values=self.secret_values,
        )

    # -- evidence ----------------------------------------------------------

    def _store_evidence(
        self,
        result: TestResult,
        observation: Observation,
        capture_dir: Path,
        trace_target: Path,
    ) -> None:
        """Keep, discard or bundle what was captured, based on the verdict."""
        assert self.manager is not None
        passed = result.outcome is Outcome.PASSED

        final_shot = capture_dir / "final.png"
        if observation.screenshot is not None and not screenshots.retain_final(
            self.config.browser.screenshot, passed
        ):
            screenshots.discard(final_shot)
            observation.screenshot = None

        trace_policy = self.config.browser.trace
        keep_trace = trace_policy == "on" or (
            trace_policy == "retain-on-failure" and not passed
        )
        trace_path = self.manager.stop_test_trace(trace_target if keep_trace else None)

        if passed:
            # Nothing to explain, so nothing is bundled. Whatever survived the
            # retention rules stays where it was captured.
            if final_shot.is_file():
                result.screenshot = self._relative(final_shot)
            result.trace = self._relative(trace_path)
            _prune_empty(capture_dir)
            return

        bundle = write_bundle(
            self.config.evidence_dir / self.run_id / result_filename(result),
            result,
            observation=observation,
            screenshot_dir=capture_dir,
            trace_path=trace_path,
            target_url=self.base_url,
            run_id=self.run_id,
            secret_values=self.secret_values,
            analysis=result.analysis,
        )
        result.evidence_dir = self._relative(bundle.directory)
        result.screenshot = self._relative(bundle.path_for("screenshot"))
        result.dom_snapshot = self._relative(bundle.path_for("dom_snapshot"))
        result.trace = self._relative(bundle.path_for("trace"))
        self._remap_step_screenshots(result, bundle)

    def _remap_step_screenshots(self, result: TestResult, bundle) -> None:
        """Point step screenshots at their new home inside the bundle."""
        moved = bundle.path_for("screenshots")
        if moved is None:
            return
        for step in result.steps:
            if not step.screenshot:
                continue
            relocated = moved / Path(step.screenshot).name
            step.screenshot = (
                self._relative(relocated) if relocated.is_file() else None
            )

    def _relative(self, path: Path | None) -> str | None:
        """A project-relative path, or ``None`` when there is no file."""
        if path is None:
            return None
        return relative_to_root(path, self.config.project_root)

    # -- login -------------------------------------------------------------

    def _make_login(self, test: TestCase):
        """Build the `login_as` procedure for this test."""

        def login(account: str) -> str:
            assert self.manager is not None
            if account in self._login_failures:
                raise RuntimeError(self._login_failures[account])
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
            problem = self._login_problem(steps)
            if problem:
                self._login_failures[account] = problem
                raise RuntimeError(problem)
            self.manager.page.wait_for_timeout(500)
            return f"signed in as {account}"

        return login

    def _login_problem(self, steps: list[TestStep]) -> str | None:
        """Why the browser is not signed in, or ``None`` when it is.

        Signed in means the browser left the login page, or stayed at the same
        address with the password field gone. The field also disappears while a
        page reloads, so that has to last.
        """
        assert self.manager is not None
        manager = self.manager
        opened = next((s.target for s in steps if s.action is ActionType.NAVIGATE), None)
        login_path = urlsplit(opened or "/").path.rstrip("/")
        gone_since: float | None = None
        deadline = time.monotonic() + REDIRECT_SECONDS
        while time.monotonic() < deadline:
            if urlsplit(manager.page.url).path.rstrip("/") != login_path:
                return None
            try:
                fields = manager.page.locator('input[type="password"]').count()
            except Exception:  # noqa: BLE001 - the page is navigating
                fields = 1
            if fields:
                gone_since = None
            elif gone_since is None:
                gone_since = time.monotonic()
            elif time.monotonic() - gone_since > 2:
                return None
            manager.page.wait_for_timeout(250)

        blocked = any(
            "CORS" in e.text or "Cross-Origin" in e.text for e in manager.console.entries
        )
        sent = [r.describe() for r in manager.network.records if r.method == "POST"]
        reason = f"sign-in did not work: still on {login_path or '/'}"
        if sent:
            reason += f" ({sent[-1]})"
        if blocked:
            origin = "{0.scheme}://{0.netloc}".format(urlsplit(self.base_url))
            return f"{reason}. The backend does not allow requests from {origin} (CORS)"
        return f"{reason}. Check the email or username and the password"


# -- helpers --------------------------------------------------------------


def _prune_empty(directory: Path) -> None:
    """Remove a capture directory that ended up holding nothing."""
    if not directory.is_dir():
        return
    try:
        next(directory.iterdir())
    except StopIteration:
        try:
            directory.rmdir()
        except OSError:  # noqa: BLE001
            pass
    except OSError:  # noqa: BLE001
        pass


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


def evidence_path(config: WebQAConfig, result: TestResult, run_id: str) -> Path:
    """Where a run's evidence bundle for *result* lives."""
    return config.evidence_dir / run_id / result_filename(result)
