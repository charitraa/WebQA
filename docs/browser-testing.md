# Browser testing

`webqa test` executes a plan against a running application in a real Chromium
browser. Playwright performs the actions; WebQA decides pass or fail from what
it observed.

**A test is marked PASSED only after every step ran and every hard expectation
was checked against a real observation.** There is no code path that reports a
pass without executing the browser.

## Running

```bash
webqa test                       # every enabled test, using application.frontend_url
webqa test --id 04               # one test
webqa test --all                 # every test, explicitly
webqa test -c authorization      # one category
webqa test -n 5                  # first five
webqa test http://localhost:3000 # explicit target
webqa test --headed              # watch the browser
webqa test --json                # machine-readable results
webqa test --seed 4242           # replay a previous run exactly
```

Exit code is `1` when anything failed or errored, so CI can gate on it.

## Engines

The same plan runs on either engine, and is judged by the same expectations.

```bash
webqa test --engine selenium                     # your installed Chrome
webqa test --engine selenium --browser firefox   # your installed Firefox
webqa test --engine selenium --headed            # watch it click and type
```

To make it permanent, set it in `.webqa/config.yaml`. `slow_mo` pauses before
each action, which makes a visible run easy to follow:

```yaml
browser:
  engine: selenium
  browser: chromium   # or firefox
  headless: false
  slow_mo: 400
```

| | `playwright` (default) | `selenium` |
|---|---|---|
| Browser | Playwright's own builds | The Chrome or Firefox you have installed |
| Setup | `playwright install chromium` | None. The driver is downloaded on the first run. |
| Typing | Sets the field's value | Sends real keystrokes, so `maxlength` applies |
| Trace file | Yes | No |
| WebKit | Yes | No |

Selenium starts a clean temporary profile: your own bookmarks, logins and
extensions are not used. Network and console evidence comes from WebDriver
BiDi, so the browser must be a recent version. WebQA refuses to run without
that evidence rather than judging a test it cannot observe.

## Outcomes

| Outcome | Meaning |
|---------|---------|
| `PASSED` | Every step ran and every hard expectation held. |
| `FAILED` | Steps ran, but an expectation did not hold. This is an application finding. |
| `ERROR` | A step could not be performed — an element was missing, or the browser broke. Not the same as a failing assertion. |
| `SKIPPED` | The test could not run, with the reason recorded. |

Tests are skipped, never silently dropped, when they are disabled, change
server state while `allow_destructive_actions` is off, need credentials that
are not configured, or need something WebQA cannot obtain (a password-reset
token arrives by email, so that test is skipped rather than failed).

Soft expectations are reported but never fail a test. A console error during
login is worth seeing; it is not a reason to call the login test broken.

## Actions

Each action maps to exactly one browser operation. This is the whole
vocabulary — there is no action that runs code, and anything outside this list
is refused before it reaches the browser:

`navigate` · `click` · `fill` · `select` · `check` · `uncheck` · `upload` ·
`press` · `hover` · `scroll` · `wait` · `screenshot` · `inspect_dom` ·
`inspect_network` · `inspect_console` · `get_current_url` · `login_as` ·
`clear_session` · `set_network`

`set_network offline` genuinely disconnects the browser context, which is how
the error-handling tests reach failure paths that are otherwise unreachable.

## Selectors

Targets resolve in the spec's priority order, and the strategy that worked is
recorded on the step:

1. accessible role + name — `get_by_role("button", name="Sign in")`
2. label
3. placeholder
4. test id
5. role alone
6. visible text
7. CSS (`[name="email"]`)
8. XPath

When nothing matches, the failure names every strategy that was tried:

```
✗ could not find 'Sign out' (tried: role+name=button "Sign out", text=Sign out)
```

Failures are collected on the result as `selector_failures`, so brittle
selectors become visible instead of silently flaky.

## Observation

Captured continuously and evaluated at the end of each test:

- **Network** — method, path, status, timing, and redacted request/response
  bodies for API calls. Successful asset and module requests are held aside:
  a dev server serves hundreds per page, and a working one is not evidence.
  A *failing* asset request is promoted into the record.
- **Console** — messages and uncaught exceptions with stack traces, minus
  dev-server noise (`[vite] connected.`, React DevTools notices).
- **Page** — URL, title, a compact inventory of interactive elements, and
  visible text. Never a raw DOM dump.
- **Storage** — which `localStorage` / `sessionStorage` keys exist, plus
  cookie names. Only key presence is asserted on. A value whose key looks like
  a credential holder (`authToken`, `refresh_token`) is replaced at the moment
  of capture, so it never reaches a result, a report or a bundle.
- **Screenshots** — a full-page PNG at the end of each test, and one wherever
  a plan places an explicit `screenshot` step.
- **DOM** — the page's serialised HTML, redacted and capped, kept as evidence
  for failures. It is never what the agent reasons over; that is the compact
  inventory above.

### Settling

After an action, WebQA waits for network quiet plus a short pause for the
framework to commit — a fetch can resolve and React can change the route on a
later tick. The budget is deliberately **bounded**: waiting for a slow request
to finish would mask exactly the stuck-loading-state defects WebQA exists to
find.

## Signing in

`login_as` replays the plan's own login test rather than injecting a token.
The browser signs in the way a user would, through the real form, so the
session is genuinely what the application produced.

Because signing in is setup rather than the subject of the test, the network
and console recorders are cleared once it completes. Without that, every
authenticated test would inherit the login flow's requests and console errors
and report them as its own findings.

Tests that need the same account reuse one login for up to ten minutes. The
cookies and storage are kept in memory only and put back before each test, and
WebQA signs in again when the app no longer accepts them. If the server answers
a login with 429 or a 5xx, WebQA waits and tries again before giving up.

## Using every control on a page

An `explore` step opens a page and uses everything on it. It works from what is
on screen, so it also finds controls the source analysis could not trace.

- Buttons, links, tabs, menus and toggles are pressed. Whatever opens is
  explored too.
- Before a form is submitted, its empty fields are filled in. A search box or
  filter on the page is used on its own.
- The same button in every table row is tried once.
- Native prompts are accepted, and file choosers, downloads, new windows and
  printing are recorded instead of opened.
- Navigation that appears on every page is used once per run.

A control counts as broken when the server fails (5xx, 404, 405, or any error
on a read), the page throws or goes blank, or a link leads to the app's "not
found" page. A rejected form is reported as *refused*, not broken, because the
made-up values may be the reason.

Requests that change data are decided in the browser's network layer:

| Request | By default | With `--allow-changes` |
|---|---|---|
| Create a record | Held back | Sent |
| Edit or delete a record WebQA created | Held back | Sent |
| Edit or delete any other record | Held back | Held back |
| Act on many records (`delete-all`, `bulk`, ...) | Held back | Held back |
| Send a message or payment | Held back | Held back |
| Any change on a host outside `allowed_hosts` and the target | Held back | Held back |

Two things are always sent: renewing the session and logging out. So is
anything a page sends by itself while loading, as for any visitor.

## Apps WebQA cannot read

Pages and the login form are also found in the browser, so an app in any
language or framework can be tested, even without its source.

- **Login form:** WebQA looks on the start page, behind "Log in" links, and at
  common addresses such as `/login`. A form with one password field and one
  text field is a login form. WebQA asks for the account if none is set, and
  tests only the public pages if you skip it.
- **Pages:** every link to the same site seen on a page is collected, including
  `#/` routes and `?page=about` addresses. Each new page gets a test.
- **Look-alikes:** `/posts/7` and `/posts/8` are one kind of page, so one is
  opened. So are neighbouring pages with the same controls.
- **Links that act:** an address such as `/posts/7/delete` or `/logout` is never
  opened as a page. Pressing a delete link is held back like any other change.

A run of chosen tests (`--id`, `--category`, `--limit`) does not look for more
pages. Set `testing.discover_pages: false` to turn it off altogether.

## Test isolation

Each test starts from a clean browser — cookies and web storage cleared — so a
result never depends on the order tests happened to run in.

Test data is seeded per test, derived from the run seed and the test id. Two
registration tests therefore never fight over the same identity, and the whole
run stays reproducible. The seed is **random by default** and reported at the
end:

```
Replay this run with --seed 1794523661
```

A fixed default would make every run register the same email, so the second
run against a persistent server would collide and fail for the wrong reason.

## Safety

Before testing a host that is not in `security.allowed_hosts`, WebQA warns and
asks:

```
⚠ Production environment detected.
  3 selected test(s) create or modify data.
  Target: https://app.example.com

Continue? [y/N]
```

`--yes` skips the prompt for automation. `security.confirm_non_local: false`
disables it entirely.

Credentials are read from the environment at run time, resolved into form
fields, and scrubbed from every recorded request, console message and log line.
A `fill` step reports the length of what it typed, never the value.

## Evidence

Every test that does not pass gets a directory holding everything needed to
understand it:

```text
.webqa/evidence/20260825-124649/test-009-forgot-password/
├── evidence.json     verdict, steps, expectations, git state, file listing
├── page.html         the DOM the browser had, redacted
├── page.txt          the compact page inventory
├── console.log       messages and uncaught exceptions with stacks
├── network.json      every request, with redacted headers and bodies
├── screenshots/
│   └── final.png     plus any the plan asked for
└── trace.zip         open with `playwright show-trace`
```

Two rules govern what lands there.

**The manifest only names files that exist.** A screenshot that could not be
taken is absent from `files` rather than present and empty — a report can
never point at evidence that was never collected. `capture()` goes as far as
verifying the bytes on disk are a real PNG before reporting one, so a
truncated write is discarded instead of reported.

**Nothing reaches disk unredacted.** Bodies, headers and URLs were scrubbed by
the recorders at capture time; the DOM, console text and storage values are
scrubbed on the way into the bundle.

`evidence.json` also records the source locations the *browser* reported —
console message locations and exception stack frames:

```json
"browser_source_frames": ["http://localhost:5173/src/pages/Dashboard.tsx:46:29"]
```

Those are observations, not conclusions. Mapping them onto project files and
naming a root cause is the debugger's job, and does not happen yet.

### Retention

`browser.screenshot` and `browser.trace` take the same three settings:

| Setting | Effect |
|---------|--------|
| `off` | Never captured. |
| `on` | Kept for every test, pass or fail. |
| `retain-on-failure` | Kept only when the test did not pass. The default. |

The final screenshot has to be taken *before* the verdict exists — the page is
gone by the time expectations have been judged — so it is captured every time
and deleted afterwards when the test passed. A screenshot an explicit
`screenshot` step asked for is always kept: it was requested, not collected
speculatively.

A passing test leaves nothing behind. Screenshots and traces from a failing
one move into its bundle, so a failure's evidence travels together rather than
living in three parallel trees.

## Results

Written to `.webqa/reports/last-run.json` after every run: per-step outcomes
with timings, every expectation with what was actually observed, the full
network and console record, final URL, storage keys, cookie names, selector
failures, paths to the evidence written for each failure, and the git commit
the run was made against.
