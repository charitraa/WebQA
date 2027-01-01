"""Test execution.

Runs a plan's tests in a real browser and produces :class:`TestResult` records.

The rule that governs this module: a test is marked `PASSED` only after every
step ran and every hard expectation was checked against a real observation.
A test that cannot run is `SKIPPED` with the reason; a test whose steps break
is `ERROR`. Nothing is ever assumed to have worked.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from webqa.analyzer.models import GitInfo, ProjectAnalysis, SourceRef
from webqa.browser import controls as page_controls
from webqa.browser import screenshots
from webqa.browser.actions import DISABLED, ActionContext, ActionExecutor
from webqa.browser.manager import BrowserManager, create_manager
from webqa.browser.observer import Observation, observe
from webqa.browser.screenshots import Screenshot
from webqa.config.models import WebQAConfig
from webqa.debugger.evidence import write_bundle
from webqa.debugger.root_cause import RootCauseAnalyzer, elements_labelled
from webqa.tests.assertions import evaluate, evaluate_all
from webqa.tests.coverage import Coverage
from webqa.tests.data import TestDataProvider
from webqa.tests.discovery import (
    LOGIN_PATHS,
    SIGN_IN,
    SIGN_UP,
    PageBook,
    address_of,
    find_login,
    in_hash,
    route_of,
)
from webqa.tests.explorer import Exploration, ExplorerSettings, Finding, PageExplorer
from webqa.tests.models import (
    ActionType,
    Expectation,
    ExpectationKind,
    Priority,
    TestCase,
    TestCategory,
    TestPlan,
    TestStep,
)
from webqa.tests.results import (
    ConsoleSummary,
    Interaction,
    NetworkSummary,
    Outcome,
    RunSummary,
    StepResult,
    TestResult,
    Verdict,
)
from webqa.util.logging import get_logger
from webqa.util.paths import relative_to_root, safe_slug

log = get_logger("executor")

#: How long a redirect may take. Query libraries commonly retry a refused
#: request three times with growing delays, which alone is seven seconds.
REDIRECT_SECONDS = 15.0

#: How long a login is reused before signing in again. Short enough that an
#: ordinary access token is still valid when a test starts with it.
SESSION_SECONDS = 600.0

#: Waits before trying again when the server, not the password, is why signing
#: in failed. Rate limits are commonly counted per minute, and a server that
#: crashes while enforcing one answers 500 rather than 429.
LOGIN_RETRY_SECONDS = {"busy": (61,), "error": (5, 61)}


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
        ask_login: Callable[[str], bool] | None = None,
    ) -> None:
        self.config = config
        #: Asks the user for a test login; told where the login form is.
        self.ask_login = ask_login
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
        self._read_credentials()
        self.manager: BrowserManager | None = None
        #: Login procedure per account, discovered from the plan.
        self._login_steps: dict[str, list[TestStep]] = {}
        #: Why signing in failed, per account. Retrying a refused login for
        #: every test would be slow, and can lock the account.
        self._login_failures: dict[str, str] = {}
        self._remote_hosts: set[str] = set()
        #: A signed-in browser state per account, with when it was saved.
        self._sessions: dict[str, tuple[float, dict]] = {}
        #: Navigation already used on one page, and the requests seen so far.
        self._shared_seen: set = set()
        self.coverage = Coverage()
        self.hash_routing = bool(analysis and analysis.hash_routing)
        #: Pages found on the way get tests of their own.
        self._discovering = False
        #: Marks what this run creates. Letters only: some name fields refuse digits.
        self.marker = _letters(self.seed)

    def _read_credentials(self) -> None:
        self.credentials = dict(self.config.auth.test_user.resolve())
        for key, value in self.config.auth.admin_user.resolve().items():
            self.credentials[f"admin_{key}"] = value
        self.data = self._data_provider_for("webqa")
        self.secret_values = self.data.secret_values()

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

    def run(
        self,
        tests: list[TestCase],
        plan: TestPlan | None = None,
        discover: bool = False,
        page: str | None = None,
    ) -> RunSummary:
        """Run *tests*, launching one browser for the whole batch.

        With *discover*, pages found by following links are tested as well.
        With *page*, that page is tested and no other is looked for.
        """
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

        discover = discover or page is not None
        if not runnable and not discover:
            summary.duration_ms = round((time.monotonic() - started) * 1000, 1)
            return summary

        try:
            info = self._start_browser()
            summary.browser = info.browser_name
            self.on_event(
                "browser_launched",
                f"{info.browser_name} {info.version} (headless={info.headless})",
            )
            waiting = deque(runnable)
            self._discovering = discover
            pages = PageBook(self.config.testing.max_pages) if discover else None
            if pages is not None:
                self._cover_planned(pages, runnable)
                pages.kinds = [
                    in_hash(route.path, self.hash_routing)
                    for route in (self.analysis.routes if self.analysis else [])
                ]
                if not self._login_steps and self._scout_login():
                    waiting.appendleft(self._login_check())
                pages.add(in_hash(page or "/", self.hash_routing))
            index = 0
            while waiting or (pages and pages.waiting):
                test = waiting.popleft() if waiting else self._page_test(pages.take())
                index += 1
                total = index + len(waiting) + (len(pages.waiting) if pages else 0)
                self.on_event("test_start", (index, total, test))
                blocked = self._login_blocking(test)
                result = self._skipped_result(test, blocked) if blocked else self._run_one(test)
                summary.results.append(result)
                self.on_event("test_end", result)
                if pages is not None and page is None:
                    for address in result.dead_links:
                        pages.cover(address)
                    if result.layout and "discovered" in test.tags:
                        pages.learn(test.steps[-1].target or "/", result.layout)
                    for address in result.links:
                        if not self._is_login_page(address):
                            pages.add(address)
            if pages is not None and pages.left_out:
                self.on_event(
                    "note",
                    f"{pages.left_out} more page(s) were found but not opened. "
                    "Raise testing.max_pages to include them.",
                )
        finally:
            if self.manager is not None:
                self.manager.stop()
            self.manager = None
            # An all-passing run retains nothing, so it should leave no
            # directories behind either.
            _prune_empty(self.config.screenshots_dir / self.run_id)
            _prune_empty(self.config.traces_dir / self.run_id)

        summary.results.sort(key=lambda r: r.test_id)
        summary.coverage = self.coverage.summarise(self.analysis)
        summary.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return summary

    # -- finding pages and the login form ----------------------------------

    def _start_browser(self):
        self.manager = create_manager(
            self.config, self.secret_values, trace_dir=self.config.traces_dir
        )
        return self.manager.start()

    def _cover_planned(self, pages: PageBook, tests: list[TestCase]) -> None:
        for test in tests:
            for step in test.steps:
                if step.action is ActionType.EXPLORE and step.target:
                    pages.cover(in_hash(step.target, self.hash_routing))

    def _is_login_page(self, address: str) -> bool:
        """The login form has its own test, and guesses would lock the account."""
        return bool(self._login_steps) and route_of(address) == route_of(self._login_path())

    def _scout_login(self) -> bool:
        """Look for a login form the source did not show. True when it can be used."""
        assert self.manager is not None
        found = self._find_login_form()
        if found is None:
            return False
        where = route_of(found[0].target or "/")
        account = self.config.auth.test_user
        if not account.resolve().get("password"):
            self.on_event("note", f"This app has a login form at {where}.")
            if self.ask_login is None or not self.ask_login(where):
                self.on_event("note", "No login was given, so only public pages are tested.")
                return False
            # What was typed must be known as a secret before anything is
            # recorded, so start over with a browser that knows it.
            self._read_credentials()
            self.manager.stop()
            self._start_browser()
        self._login_steps["test_user"] = found
        return True

    def _find_login_form(self) -> list[TestStep] | None:
        manager = self.manager
        assert manager is not None
        page = manager.page

        def look(address: str) -> list[TestStep] | None:
            try:
                page.goto(self.base_url + address, wait_until="domcontentloaded")
                try:
                    page.wait_for_load_state("networkidle", timeout=3_000)
                except Exception:  # noqa: BLE001 - polling apps never reach idle
                    pass
                page.wait_for_timeout(300)
                return find_login(page)
            except Exception as exc:  # noqa: BLE001 - not every guess is a page
                log.debug("no login form at %s: %s", address, exc)
                return None

        manager.set_write_guard(lambda _method, _url, _body: False)
        try:
            steps = look("/")
            if steps:
                return steps
            controls = page_controls.scan(page).controls
            links = [
                address_of(c.href)
                for c in controls
                if c.href and not c.external
                and (SIGN_IN.search(c.label) or SIGN_IN.search(route_of(c.href)))
            ]
            for address in dict.fromkeys([*links[:3], *LOGIN_PATHS]):
                steps = look(address)
                if steps:
                    return steps
        except Exception as exc:  # noqa: BLE001 - public pages can still be tested
            log.debug("could not look for a login form: %s", exc)
        finally:
            manager.set_write_guard(None)
            manager.reset_state()
        return None

    def _login_check(self) -> TestCase:
        where = self._login_path()
        return TestCase(
            id="PAGE-login",
            name="Login",
            category=TestCategory.AUTHENTICATION,
            priority=Priority.CRITICAL,
            description=f"Sign in with the test account through the form at {where}.",
            steps=[TestStep(action=ActionType.LOGIN_AS, target="test_user",
                            description="Sign in")],
            rationale=f"A login form was found in the browser at {where}.",
            requires_credentials=True,
            tags=["auth", "discovered"],
        )

    def _page_test(self, address: str) -> TestCase:
        """A test for a page found in the browser, signed in when that works."""
        signed_in = (
            bool(self._login_steps)
            and bool(self.config.auth.test_user.resolve().get("password"))
            and "test_user" not in self._login_failures
            and not SIGN_UP.search(route_of(address))
        )
        steps = [TestStep(action=ActionType.EXPLORE, target=address,
                          description=f"Use every control on {address}")]
        if signed_in:
            steps.insert(0, TestStep(
                action=ActionType.LOGIN_AS, target="test_user", description="Sign in"
            ))
        slug = "home" if address in {"/", "/#/"} else safe_slug(address, 50)
        # Two addresses can share a slug; the id has to be the same every run.
        number = _stable_hash(address) % 10_000
        return TestCase(
            id=f"PAGE-{slug}-{number:04d}",
            name=f"Every button and action on {address}",
            category=TestCategory.FUNCTIONAL,
            priority=Priority.MEDIUM,
            description=f"Open {address} and use everything on it.",
            steps=steps,
            expected=[Expectation(kind=ExpectationKind.CONTROLS_WORK,
                                  description=f"Every control on {address} works")],
            rationale="Found by following links in the browser.",
            requires_credentials=signed_in,
            tags=["explore", "discovered"],
        )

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
            explore=None,
            hash_routing=self.hash_routing,
            upload_root=self.config.webqa_dir / "fixtures",
            screenshot_dir=capture_dir,
            screenshot_policy=self.config.browser.screenshot,
        )
        executor = ActionExecutor(manager, action_context)
        explorations: list[Exploration] = []
        action_context.explore = self._make_explorer(
            test, executor, capture_dir, explorations
        )

        # Every test starts from a clean browser so results do not depend on
        # the order tests happened to run in.
        manager.set_offline(False)
        self._reset_between_tests(executor)

        halted = False
        for index, step in enumerate(test.steps, start=1):
            network_mark = manager.network.mark()
            console_mark = manager.console.mark()

            outcome = executor.execute(step)
            if outcome.error == DISABLED and test.category is TestCategory.VALIDATION:
                # Refusing bad input by not letting it be sent at all.
                outcome.ok, outcome.error = True, None
                outcome.detail = f"{step.target!r} is disabled, so the form cannot be sent"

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
        observation.interactions = [i for e in explorations for i in e.interactions]
        self.coverage.add(observation.network)
        self._warn_about_remote_api(observation)
        result.final_url = observation.url
        result.storage_keys = sorted(observation.storage_keys())
        result.cookies = list(observation.cookies)
        result.network = [_summarise_request(r) for r in observation.network]
        result.console = [_summarise_console(c) for c in observation.console]
        result.selector_failures = list(action_context.failed_selectors)

        result.expectations = evaluate_all(test.expected, observation)

        sent_to_login = halted and self._sent_to_login(test)
        if sent_to_login:
            result.outcome = Outcome.SKIPPED
            result.message = f"{sent_to_login} can only be opened signed in"
            result.expectations = []
        elif halted:
            result.outcome = Outcome.ERROR
        elif result.failed_expectations():
            result.outcome = Outcome.FAILED
        else:
            result.outcome = Outcome.PASSED

        result.interactions = observation.interactions
        result.links = [link for e in explorations for link in e.links]
        result.layout = next((e.layout for e in explorations if e.layout), "")
        result.dead_links = [link for e in explorations for link in e.dead]
        for interaction in result.interactions:
            if interaction.verdict is Verdict.NO_EFFECT:
                self._explain_idle(interaction)
        for exploration in explorations:
            result.findings += [
                self._explain_finding(f, result, observation) for f in exploration.findings
            ]
            if exploration.notes:
                result.message = "; ".join(dict.fromkeys(exploration.notes))

        if result.findings:
            result.analysis = result.findings[0].analysis
        elif result.outcome in {Outcome.FAILED, Outcome.ERROR}:
            result.analysis = self.debugger.analyse(result, observation)

        self._store_evidence(result, observation, capture_dir, trace_target)

        result.duration_ms = round((time.monotonic() - started) * 1000, 1)
        return result

    def _sent_to_login(self, test: TestCase) -> str | None:
        """The page a signed-out test asked for, when the login form came instead."""
        assert self.manager is not None
        opened = [s.target for s in test.steps if s.action is ActionType.NAVIGATE and s.target]
        if not opened or any(s.action is ActionType.LOGIN_AS for s in test.steps):
            return None
        wanted = route_of(in_hash(opened[-1], self.hash_routing))
        try:
            page = self.manager.page
            if route_of(page.url) != wanted and find_login(page):
                return opened[-1]
        except Exception as exc:  # noqa: BLE001 - then the failure stands as it is
            log.debug("could not check for a login form: %s", exc)
        return None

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
        moved = bundle.path_for("screenshots")
        for finding in result.findings:
            finding.evidence_dir = result.evidence_dir
            if finding.screenshot and moved is not None:
                finding.screenshot = self._relative(moved / Path(finding.screenshot).name)
        for interaction in result.interactions:
            if interaction.screenshot and moved is not None:
                interaction.screenshot = self._relative(
                    moved / Path(interaction.screenshot).name
                )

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

    # -- exploring a page ----------------------------------------------------

    def _make_explorer(
        self,
        test: TestCase,
        executor: ActionExecutor,
        capture_dir: Path,
        explorations: list[Exploration],
    ):
        """Build the `explore` procedure for this test."""
        needs_login = any(s.action is ActionType.LOGIN_AS for s in test.steps)

        def explore(path: str) -> str:
            assert self.manager is not None
            path = in_hash(path, self.hash_routing)
            # Testing the target was confirmed by the user. A backend somewhere
            # else was not, so its data is never changed.
            backend = urlsplit(self.config.application.backend_url or "").hostname
            hosts = {*self.config.security.allowed_hosts, urlsplit(self.base_url).hostname or ""}
            explorer = PageExplorer(
                self.manager,
                ExplorerSettings(
                    base_url=self.base_url,
                    path=path,
                    marker=self.marker,
                    allow_changes=self.config.security.save_test_records,
                    local_hosts=frozenset(hosts),
                    own_hosts=frozenset({*hosts, *([backend] if backend else [])}),
                    login_path=self._login_path() if needs_login else None,
                    stop_at_redirect=self._discovering,
                    budget_seconds=self.config.testing.explore_seconds,
                    screenshot_dir=capture_dir
                    if screenshots.enabled(self.config.browser.screenshot)
                    else None,
                ),
                data=self.data,
                settle=lambda: executor.settle(timeout_ms=3_000, commit_ms=200),
                sign_in=(lambda: self._make_login(test)("test_user")) if needs_login else None,
                shared_seen=self._shared_seen,
                on_interaction=lambda i: self.on_event("interaction", i),
            )
            explorations.append(explorer.result)
            return explorer.run().describe()

        return explore

    def _explain_idle(self, interaction: Interaction) -> None:
        """Say why nothing was seen to happen, when the source knows."""
        name = re.search(r'"([^"]+)"', interaction.control)
        for element in elements_labelled(self.analysis, name.group(1)) if name else []:
            written = self._source_near(element.source)
            if re.search(r"\b(mailto|tel|sms):", written):
                # It hands over to another program, which the page cannot show.
                interaction.verdict = Verdict.WORKS
                interaction.detail = "opens the mail or phone app"
            elif (
                written
                and not element.handler
                and not element.href
                and element.kind != "submit"
                # An inline handler, or props passed on, may well do something.
                and not re.search(r"\bon[A-Z]\w*=|@click|\{\.\.\.|asChild", written)
            ):
                interaction.detail += f"; it has no click handler at {element.source}"

    def _source_near(self, ref: SourceRef) -> str:
        """The few lines an element is written on."""
        try:
            lines = (self.config.project_root / ref.file).read_text("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return ""
        start = max(0, (ref.line or 1) - 1)
        return "\n".join(lines[start : start + 6])

    def _explain_finding(
        self, finding: Finding, parent: TestResult, observation: Observation
    ) -> TestResult:
        """Investigate one broken control as if it had been a test of its own."""
        interaction = finding.interaction
        seen = replace(observation, network=finding.network, console=finding.console)
        kind = (
            ExpectationKind.NO_FAILED_REQUESTS
            if finding.network
            else ExpectationKind.NO_CONSOLE_ERRORS
        )
        verdict = evaluate(
            Expectation(kind=kind, description=f"{interaction.control} works"), seen
        )
        if not finding.network and not any(e.level == "pageerror" for e in finding.console):
            # What was seen on the page is the finding; stray messages are not.
            seen = replace(seen, console=[])
            verdict.passed, verdict.observed = False, interaction.detail
            verdict.kind = ExpectationKind.CONTROLS_WORK.value
            verdict.target = f"{interaction.control} on {interaction.page}"
        result = TestResult(
            test_id=parent.test_id,
            name=f"{interaction.control} on {interaction.page}",
            category=parent.category,
            outcome=Outcome.FAILED,
            steps=[
                StepResult(index=1, action="navigate", ok=True, detail=f"open {interaction.page}"),
                StepResult(
                    index=2,
                    action="click",
                    ok=True,
                    detail=f"{interaction.action or 'use'}: {interaction.control}",
                ),
            ],
            expectations=[verdict],
            network=[_summarise_request(r) for r in finding.network],
            console=[_summarise_console(c) for c in seen.console],
            final_url=observation.url,
            screenshot=interaction.screenshot,
            git_commit=parent.git_commit,
            git_branch=parent.git_branch,
            git_dirty=parent.git_dirty,
        )
        result.analysis = self.debugger.analyse(result, seen)
        return result

    # -- login -------------------------------------------------------------

    def _login_path(self) -> str:
        steps = self._login_steps.get("test_user") or []
        opened = next((s.target for s in steps if s.action is ActionType.NAVIGATE), None)
        return route_of(in_hash(opened or "/", self.hash_routing))

    def _resume_session(self, account: str) -> bool:
        """Put back an earlier login, if the app still accepts it.

        Signing in for every test is slow, and a server that limits login
        attempts starts refusing them, which looks like a broken app.
        """
        assert self.manager is not None
        saved = self._sessions.pop(account, None)
        if saved is None or time.monotonic() - saved[0] > SESSION_SECONDS:
            return False
        manager, page = self.manager, self.manager.page
        try:
            manager.restore_session(saved[1])
            mark = manager.network.mark()
            page.goto(saved[1]["url"], wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=5_000)
            except Exception:  # noqa: BLE001 - polling apps never reach idle
                pass
            page.wait_for_timeout(500)
            refused = any(r.status == 401 for r in manager.network.since(mark))
            on_login = route_of(page.url) == self._login_path()
            asked = page.locator('input[type="password"]').count() > 0
            if not (refused or on_login or asked):
                self._sessions[account] = saved
                return True
            manager.reset_state()
        except Exception as exc:  # noqa: BLE001 - signing in normally still works
            log.debug("could not resume the session: %s", exc)
        return False

    def _keep_session(self, account: str) -> None:
        assert self.manager is not None
        try:
            state = self.manager.save_session()
            state["url"] = self.manager.page.url
            self._sessions[account] = (time.monotonic(), state)
        except Exception as exc:  # noqa: BLE001 - the next test signs in itself
            log.debug("could not keep the session: %s", exc)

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
            if self._resume_session(account):
                return f"signed in as {account} (same session)"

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
                base_url=self.base_url, resolve_value=data.resolve, login=None,
                hash_routing=self.hash_routing,
            )
            inner = ActionExecutor(self.manager, inner_context)

            for attempt in range(3):
                mark = self.manager.network.mark()
                for step in steps:
                    outcome = inner.execute(step)
                    if not outcome.ok:
                        raise RuntimeError(
                            f"login step '{step.describe()}' failed: {outcome.error}"
                        )
                problem = self._login_problem(steps)
                wait = self._server_trouble(mark, attempt)
                if problem is None or wait is None:
                    break
                self.on_event("waiting", (wait, problem))
                self.manager.page.wait_for_timeout(wait * 1000)
            if problem:
                self._login_failures[account] = problem
                raise RuntimeError(problem)
            self.manager.page.wait_for_timeout(500)
            self._keep_session(account)
            return f"signed in as {account}"

        return login

    def _server_trouble(self, mark: int, attempt: int) -> int | None:
        """Seconds to wait before trying again, when the server was the problem."""
        assert self.manager is not None
        answers = [r.status for r in self.manager.network.since(mark) if r.method == "POST"]
        if 429 in answers:
            waits = LOGIN_RETRY_SECONDS["busy"]
        elif any(status and status >= 500 for status in answers):
            waits = LOGIN_RETRY_SECONDS["error"]
        else:
            return None
        return waits[attempt] if attempt < len(waits) else None

    def _login_problem(self, steps: list[TestStep]) -> str | None:
        """Why the browser is not signed in, or ``None`` when it is.

        Signed in means the browser left the login page, or stayed at the same
        address with the password field gone. The field also disappears while a
        page reloads, so that has to last.
        """
        assert self.manager is not None
        manager = self.manager
        opened = next((s.target for s in steps if s.action is ActionType.NAVIGATE), None)
        login_path = route_of(in_hash(opened or "/", self.hash_routing))
        gone_since: float | None = None
        deadline = time.monotonic() + REDIRECT_SECONDS
        while time.monotonic() < deadline:
            if route_of(manager.page.url) != login_path:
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
        posts = [r for r in manager.network.records if r.method == "POST"]
        sent = [r.describe() for r in posts]
        reason = f"sign-in did not work: still on {login_path}"
        if sent:
            reason += f" ({sent[-1]})"
        if blocked:
            origin = "{0.scheme}://{0.netloc}".format(urlsplit(self.base_url))
            return f"{reason}. The backend does not allow requests from {origin} (CORS)"
        status = posts[-1].status if posts else None
        if status == 429:
            return f"{reason}. The server limits login attempts; wait a minute and run again"
        if status is not None and status >= 500:
            return f"{reason}. The server failed; this is not about the password"
        return f"{reason}. Check the email or username and the password"


# -- helpers --------------------------------------------------------------


def _letters(seed: int, length: int = 6) -> str:
    """A short word derived from the seed, so a replayed run uses the same one."""
    import random

    chosen = random.Random(f"marker-{seed}")
    return "".join(chosen.choice("bcdfghjkmnpqrstvwxz") for _ in range(length))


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
        blocked=record.blocked,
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
