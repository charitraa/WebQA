# WebQA

**AI-powered autonomous web application testing.**

WebQA reads your application's source code, works out what it actually does,
generates a test plan from that understanding, drives a real browser through
those tests with Playwright or Selenium, and explains every failure with evidence tied back to the
line of code responsible.

```
AI       = reasoning          Playwright / Selenium = browser execution
AST      = source understanding   SQLite  = memory
Git      = history            Reports    = evidence
```

The rule that shapes every part of it: **WebQA never claims something it did
not observe.** A test passes only when a real browser proved it. A root cause
is labelled `Confirmed`, `Likely`, `Possible` or `Unknown` based on the
evidence actually collected. Unimplemented functionality says
`NOT IMPLEMENTED` rather than returning a plausible-looking number.

---

## How it works

```mermaid
flowchart TD
    A[Source code] --> B[Analyzer<br/>tree-sitter + Python AST]
    B --> C[ProjectAnalysis<br/>routes, components, forms,<br/>API calls, endpoints, workflows]
    C --> D[Dependency graph<br/>UI → handler → API → endpoint]
    C --> E[Planner]
    E --> F[Test plan]
    F --> G[Executor]
    G --> H[Playwright or Selenium]
    H --> I[Observations<br/>DOM, console, network, screenshots]
    I --> J{Assertions}
    J -->|pass| K[Result + history]
    J -->|fail| L[Evidence bundle]
    L --> D
    D --> M[Root-cause analysis]
    M --> N[Bug report]
```

The analyzer is the part that makes the rest meaningful. Rather than handing a
model your repository and hoping, WebQA builds a structured understanding
first, and hands the model *that*.

### The dependency graph

Static analysis links a button in the DOM to the backend route it eventually
hits. Running `webqa scan` on the bundled demo app produces this chain, across
four files, entirely from source:

```
button "Delete"                        src/components/PostCard.tsx:14
  └─[handles]→ onDelete()              src/components/PostCard.tsx:9
      └─[calls]→ handleDelete()        src/pages/Posts.tsx:6      (prop onDelete={handleDelete})
          └─[calls]→ DELETE /api/posts/:id   src/api/client.ts:88 (handleDelete → deletePost → DELETE)
              └─[serves]→ DELETE /api/posts/:id   server.mjs:196
```

When a test fails, that graph is how WebQA gets from "the request 500'd" to
"this file, this function, this contract mismatch".

---

## Installation

You need:

- **Python 3.12 or newer**
- **Git**
- **A browser:** your installed Chrome or Firefox (Selenium), or the Chromium
  that Playwright downloads
- **Node.js 18 or newer**, only to run the bundled demo app

```bash
# 1. Get the code
git clone https://github.com/charitraa/WebQA.git
cd WebQA

# 2. Create a virtual environment and activate it
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 3. Install WebQA
pip install -e .

# 4. Only for the default Playwright engine; skip it if you use Selenium
playwright install chromium

# 5. Check that it works
webqa --version
```

Selenium needs no extra setup. It downloads the driver for your browser on the
first run, so that run needs internet access.

Activate the environment again (step 2) in every new terminal.

---

## How to run

### Test your own app

**1. Start your app** the way you normally do, and leave it running.

**2. Create the test plan** in a second terminal, from your app's folder:

```bash
cd path/to/your-app

webqa init      # once per project: creates .webqa/
webqa scan      # reads your source code
webqa plan      # writes the test plan
```

Check that `frontend_url` in `.webqa/config.yaml` is the address your app runs
on.

**3. Have a test login ready**, if your app has one. `webqa test` asks for the
email or username and the password when a test needs them. They are used for
that run only and never saved. Press Enter to skip those tests.

To avoid typing them every time, or to run in CI, set them first:

```bash
export WEBQA_TEST_EMAIL=you@example.com
export WEBQA_TEST_PASSWORD=your-test-password
```

**4. Run the tests:**

```bash
webqa test --engine selenium --headed                     # your Chrome, visible
webqa test --engine selenium --browser firefox --headed   # your Firefox, visible
webqa test --headless                                     # Playwright, no window
```

**5. See what it found:**

```bash
webqa bugs      # the list of bugs
webqa report    # Markdown, HTML and JSON reports in .webqa/reports/
```

After that, run only `webqa test`. Repeat `scan` and `plan` when your app's
pages, forms or API change.

Tests that create or change data are skipped by default. To include them, set
`security.allow_destructive_actions: true` in `.webqa/config.yaml`, and use a
test database.

### Try the demo app

The demo is broken on purpose, so there are bugs to find. It already includes a
config and a test plan.

Terminal 1, from the WebQA folder:

```bash
cd examples/demo-react-app
npm install     # once
npm start       # http://localhost:5173
```

Terminal 2, from the WebQA folder:

```bash
source .venv/bin/activate
cd examples/demo-react-app

export WEBQA_TEST_EMAIL=test@example.com
export WEBQA_TEST_PASSWORD=password123
export WEBQA_ADMIN_EMAIL=admin@example.com
export WEBQA_ADMIN_PASSWORD=admin12345

webqa scan
webqa test --engine selenium --headed
```

### If something goes wrong

| Message | What to do |
|---------|------------|
| `webqa: command not found` | Activate the environment: `source .venv/bin/activate`. |
| `... is not reachable` | Start your app, or correct `frontend_url` in `.webqa/config.yaml`. |
| `No test plan found` | Run `webqa scan`, then `webqa plan`. |
| `Could not launch chromium` | Playwright: run `playwright install chromium`. Selenium: install Chrome, or add `--browser firefox`. |
| `sign-in did not work` | Check the test login. The message shows how the server answered. |
| `does not allow requests from ... (CORS)` | Your backend blocks the address your app runs on. Allow that address in the backend's CORS settings, with credentials, or use a local backend. |
| `The app is using a remote backend` | Your local app is connected to a live server, so tests act on real data. Use a local or test backend if you can. |
| `needs test credentials` | Set `WEBQA_TEST_EMAIL` and `WEBQA_TEST_PASSWORD`. |

---

## CLI commands

| Command | Description |
|---------|-------------|
| `webqa init [DIR]` | Create the `.webqa/` workspace and a starter `config.yaml`. |
| `webqa scan` | Analyse the source and cache the result in `.webqa/memory/analysis.json`. |
| `webqa plan` | Generate a structured test plan into `.webqa/tests/plan.json`. |
| `webqa test` | Run the plan in a real browser and report verdicts. |
| `webqa bugs` | List the defects the last run found, deduplicated and ranked. |
| `webqa report` | Write the run up as Markdown, HTML and JSON. |
| `webqa regression` | Re-run what history knows and report what changed. |
| `webqa history` | Show recorded runs, or one test's or bug's history. |
| `webqa fix BUG-004` | Propose a fix, apply it on confirmation, then verify it. |
| `webqa status` | Show configuration, credentials availability and analysis freshness. |

Global flags: `--verbose` for debug logging, `--version`, `-h/--help`.

### Which of these do you actually need?

**Four.** The other six read what a run already produced, so nothing breaks if
you never call them.

| Command | Needs | Run it to test? |
|---------|-------|-----------------|
| `init` | nothing | **Yes** - once per project |
| `scan` | a config | **Yes** - again when the source changes |
| `plan` | an analysis | **Yes** - again after a scan |
| `test` | a plan, and the app running | **Yes** - this *is* the test run |
| `bugs` | a finished run | No - reads the last run |
| `report` | a finished run | No - reads the last run |
| `history` | a finished run | No - reads the database |
| `regression` | history and a plan | No - an *alternative* to `test` |
| `fix` | a bug, an AI provider, and `allow_ai_fixes` | No - opt-in, edits your source |
| `status` | a config | No - a diagnostic, safe any time |

Each command says what is missing rather than failing obscurely: `webqa test`
without a plan tells you to run `webqa plan`, and `webqa bugs` before any run
tells you to run `webqa test`.

Two worth knowing about:

**`webqa regression` replaces `webqa test` once you have history.** Same
execution, same evidence, same bug reports - but it compares the result against
what was passing before, and exits non-zero when something that used to work
stops working. That is the one to put in CI.

**`webqa fix` is off by default.** It modifies your source, so it stays
disabled until you set `security.allow_ai_fixes: true`. Use `--dry-run` to see
the patch without writing anything.


### `webqa init`

Detects the project name from `package.json` and the dev-server port from
`vite.config.*`, then writes `.webqa/` with a `.gitignore` that keeps run
artefacts out of your commits.

| Flag | Meaning |
|------|---------|
| `--name` | Override the project name. |
| `--frontend-url` | URL of the app under test. |
| `--backend-url` | Backend API base URL. |
| `--ai-provider` | Any provider name from the [table below](#ai-providers). An unknown name is rejected with the list. |
| `--force` | Overwrite an existing `config.yaml`. |

### `webqa scan`

| Flag | Meaning |
|------|---------|
| `--routes` / `--forms` / `--apis` | List everything discovered in that category. |
| `--warnings` | Show every item the analyzer could not determine. |
| `--json` | Emit the full analysis as JSON. |
| `--quiet` | Summary counts only. |

Example output:

```
Project: React + Vite

✓ React 18.3.1 detected
✓ Vite 5.4.2 detected
✓ TypeScript 5.5.4 detected

Routes discovered        10
Components               14
Forms                     6
API calls (client)       12
API endpoints (backend)  13
Authentication flows      7
Buttons / links          20
Potential workflows      19

19 files scanned, 0 skipped, 0 parse errors in 0.18s
```

Every one of those numbers comes from parsing your source. None are hard-coded.

### `webqa plan`

| Flag | Meaning |
|------|---------|
| `--show` | Print each test with the rationale behind it. |
| `--steps` | Print every step and expectation. |
| `--category` / `-c` | Only generate one category. |
| `--ai` | Also ask the configured provider to propose tests. |
| `--no-ai` | Skip AI enrichment even when configured. |
| `--json` | Emit the plan as JSON. |
| `-o` / `--output` | Write the plan elsewhere. |
| `--force` | Overwrite an existing plan without asking. |

Generation is deterministic — the same analysis always yields the same tests,
ids included — so a plan can be committed and diffed. On the demo app it
produces 42 tests across all six categories.

```
Generated 42 test(s)
Generator: deterministic

Category        Tests
authentication      6
authorization       5
functional          7
validation         12
error_handling      7
ui                  5

Priority — critical: 6  high: 21  medium: 15
5 test(s) change server state (need security.allow_destructive_actions)
16 test(s) need test-account credentials
```

Each test records **why** it exists and **which source** justified it:

```
TEST-001 Login (critical)  needs credentials
    why: A login route (/login) renders a form with 2 field(s)
         submitting to POST /api/auth/login.
    1. Start signed out
    2. Open /login
    3. Enter Email
    4. Enter Password
    5. Click Sign in
    = expect POST /api/auth/login succeeds
    = expect The browser leaves the login page after signing in
    ~ expect Signing in logs no console errors
    = expect A session is stored after signing in
```

Field values are `{{placeholders}}` resolved at run time, so a plan file never
contains a credential and is safe to commit. See
[docs/test-generation.md](docs/test-generation.md).

### `webqa test`

| Flag | Meaning |
|------|---------|
| `--id` | Run one test, e.g. `--id 04`. |
| `--all` | Run every test. |
| `--category` / `-c` | Run one category. |
| `--limit` / `-n` | Run at most N tests. |
| `--headed` / `--headless` | Show or hide the browser window. |
| `--engine` | `playwright` (default), or `selenium` to drive your installed browser. |
| `--browser` | `chrome`, `firefox` or `webkit`. |
| `--seed` | Replay a previous run's test data exactly. |
| `--json` | Machine-readable results. |
| `--yes` | Skip the confirmation for a non-local target. |

**Prefer Selenium and your own Chrome or Firefox?** Run
`webqa test --engine selenium --headed`, or set `browser.engine: selenium`.
See [Engines](docs/browser-testing.md#engines).

A positional URL overrides `application.frontend_url`. Exit code is `1` when
anything failed or errored, so CI can gate on it.

```
[09/42] Forgot password (TEST-009, authentication)
  ✓ cookies and storage cleared
  ✓ opened /forgot-password (HTTP 200)
  ✓ filled 'Email' (26 chars)
  ✓ clicked 'Send reset link'
      POST /api/auth/forgot-password -> 500
  ✗ POST /api/auth/forgot-password succeeds
      observed: POST /api/auth/forgot-password -> 500
  Result: FAILED (1204ms)
```

**A test is marked PASSED only after every step ran and every hard expectation
was checked against a real observation.** A test that cannot run is `SKIPPED`
with the reason — including one that needs something WebQA cannot obtain, like
a password-reset token delivered by email. See
[docs/browser-testing.md](docs/browser-testing.md).

#### Verified against the demo app

Running the full plan against the bundled deliberately-broken app finds every
documented bug and nothing spurious:

```
42 run  32 passed  8 failed  1 errored  1 skipped
```

| Failure | Bug found |
|---------|-----------|
| Anonymous access to `/admin` | Route has no guard (BUG-E) |
| `GET /api/admin/users` returns 200 unauthenticated | Endpoint has no auth check (BUG-E) |
| `POST /api/auth/forgot-password` → 500 | Client sends `userEmail`, server reads `email` (BUG-B) |
| `PUT /api/profile` → 405 | Server only implements `PATCH` (BUG-D) |
| `/dashboard` logs a `TypeError` | Reads `user.preferences.theme` (BUG-G) |
| Password mismatch accepted, lands on `/dashboard` | Register never compares the two fields (BUG-C) |
| Delete request never sent | Handler references an undefined variable (BUG-F) |
| Logout errors: no "Sign out" control | Cascade of BUG-G — the crash unmounts the navbar |

Those nine failures become **eight** bug reports: two tests fail on the same
Dashboard crash, and one defect is one bug however many tests trip over it.

#### Evidence for every failure

Each of those nine failures leaves a directory holding what it was judged on:

```text
.webqa/evidence/20260825-124649/test-009-forgot-password/
├── evidence.json     verdict, steps, expectations, git state, file listing
├── page.html         the DOM the browser had, redacted
├── page.txt          the compact page inventory
├── console.log       messages and uncaught exceptions with stacks
├── network.json      every request, with redacted headers and bodies
├── screenshots/final.png
└── trace.zip         open with `playwright show-trace`
```

The manifest names only files that exist — a screenshot that could not be
taken is absent rather than empty, and `capture()` verifies the bytes on disk
are a real PNG before reporting one. Credentials are stripped on the way in:
bodies and headers by the recorders, the DOM, console text and storage values
by the bundle writer. A passing test leaves nothing behind.

`console.log` is where the source trail starts:

```text
PAGEERROR [http://localhost:5173/src/pages/Dashboard.tsx:46:29]:
    Cannot read properties of undefined (reading 'theme')
    at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:46:29)
```

#### Root cause for every failure

Each failure is then investigated against the source, and every claim carries
the strength of its evidence. This is the whole run's analysis on the demo
app — nine failures, nine explanations:

```
TEST-005  /admin renders without a route guard                          confirmed
          src/App.tsx:50 (Admin)
TEST-006  GET /api/admin/users has no authentication check              confirmed
          server.mjs:222
TEST-009  the request body does not match the handler:                  likely
          client sends {userEmail}, the handler reads {email}
          src/api/client.ts:59 (requestPasswordReset) · server.mjs:153
TEST-010  'Sign out' exists in source but did not render                possible
          src/components/Navbar.tsx:24 (handleSignOut)
TEST-012  the server implements GET, PATCH for /api/profile, not PUT    confirmed
          src/api/client.ts:98 (updateProfile) · server.mjs:206
TEST-014  src/pages/Dashboard.tsx:46 threw: Cannot read properties      confirmed
          of undefined (reading 'theme')
          src/pages/Dashboard.tsx:46 (Dashboard)
TEST-025  the form at /register accepted input the test made invalid    possible
          src/pages/Register.tsx:31 (Register)
TEST-036  the handler did not reach DELETE /api/posts/:id               likely
          src/pages/Posts.tsx (handleDelete)
```

Those map one-to-one onto BUGS.md, and the labels are load-bearing.
`confirmed` means the browser observed it and the source says the same thing —
the line at `Dashboard.tsx:46` really does read `user.preferences.theme`.
`likely` on TEST-009 is one step short: the fields the client sent were
observed, but the fields the handler reads came from a text scan rather than a
parser. `possible` on TEST-025 is honest about its limit — WebQA can see the
form accepted a mismatched password, not which check should have rejected it.

Nothing is left as a shrug: a signal no rule explains is reported as
`unknown`, with what was observed and what was expected.
See [docs/failure-analysis.md](docs/failure-analysis.md).

### `webqa bugs`

Every failure becomes a bug report, recorded automatically at the end of a
run. Three tests failing on the same crash are one bug seen three times, and a
bug keeps its number between runs.

| Flag | Meaning |
|------|---------|
| `--id` | Show one bug in full, e.g. `--id BUG-003`. |
| `--severity` / `-s` | Only bugs of this severity. |
| `--all` | Include bugs the latest run did not reproduce. |
| `--json` | Machine-readable. |

```
Bug      Severity  Title                                        Confidence  Tests
BUG-001  critical  /admin renders without a route guard         confirmed   TEST-005
BUG-002  critical  GET /api/admin/users has no auth check       confirmed   TEST-006
BUG-003  high      The server implements GET, PATCH for         confirmed   TEST-012
                   /api/profile, not PUT
BUG-004  high      src/pages/Dashboard.tsx:46 threw: Cannot     confirmed   TEST-014,
                   read properties of undefined                             TEST-018
```

Severity comes from the root cause, raised a level when an authorization test
was the one that failed. A failure nothing explained is still a bug — with
confidence `unknown`, not an invented cause.

### `webqa report`

| Flag | Meaning |
|------|---------|
| `--format` / `-f` | `md`, `html`, `json`, or `all` (the default). |
| `--output` / `-o` | Write somewhere other than `.webqa/reports/`. |
| `--stdout` | Print instead of writing a file. |

The HTML report is one self-contained file — no CDN, no external stylesheet —
with screenshots linked relative to it, so it opens offline and can be
attached to a ticket. See [docs/bug-reports.md](docs/bug-reports.md).

### `webqa regression`

Re-runs tests WebQA has run before and compares them with what history knows.
Same execution, same evidence, same bug reports — only the question at the end
differs.

| Flag | Meaning |
|------|---------|
| `--passing` | Only tests that were passing: the strict suite. |
| `--failing` | Only tests that were failing: did the fixes land? |
| `--all` | Every enabled test, compared against history where it exists. |
| `--bug` / `-b` | Only the tests that found one bug, to verify a fix. |
| `--baseline` | Compare against one recorded run instead of last-known outcomes. |
| `--strict` | Fail on any failure, not only on regressions. |

```
Test      Name                              Before  Now
TEST-003  Unauthenticated access to /posts  passed  failed  regressed

Regression detected.

Previously passing, now failing
  TEST-003 Unauthenticated access to /posts
        passed in 20260825-140812, now failed
        the guard on /posts did not stop an anonymous visitor
```

Exit code is `1` when something regressed. A pre-existing failure is reported
but does not fail the command — a gate that cannot go green while a known bug
is open is a gate nobody keeps. A test with no history cannot regress, and a
skipped test is never read as a fix. See
[docs/regression.md](docs/regression.md).

### `webqa fix`

Off by default: it is the only command that writes to your source.

```yaml
security:
  allow_ai_fixes: true
```

| Flag | Meaning |
|------|---------|
| `--dry-run` | Show the proposed change and stop. Nothing is written. |
| `--revert` | Undo the last fix applied for this bug. |
| `--revert-on-failure` | Undo automatically if the bug still reproduces. |
| `--no-verify` / `--no-regression` | Skip re-running the bug's tests, or the side-effect check. |
| `--yes` / `-y` | Apply without prompting, after a reviewed `--dry-run`. |

The model is never asked for a patch file — malformed diffs are how a tool
destroys a working tree. It returns **anchored edits**: the exact text to
replace and its replacement. WebQA checks the anchor appears in the file
exactly once and refuses otherwise, whole proposal at a time:

```
No fix proposed: no usable edit was produced
  edit 1 (server.mjs): the text to replace appears 6 times, so the edit is ambiguous
  Nothing was applied: a proposal is applied whole or not at all.
```

Every touched file is backed up first, nothing is ever committed, and the
verdict comes from re-running the tests:

```
✓ BUG-004 no longer reproduces: TEST-014 passed, TEST-018 failed

⚠ 1 of its test(s) still fail, for a different reason than the bug being fixed:
  TEST-018 /dashboard finishes loading and logs no errors

Checking for side effects (32 previously-passing test(s))
✓ No regressions in 32 re-run test(s).
```

The bug is judged by whether it **still reproduces**, not by whether every test
that found it now passes — fixing a crash can reveal a slow request it was
hiding, and reverting a working fix over that would be wrong. See
[docs/ai-fixing.md](docs/ai-fixing.md).

### `webqa history`

Every run is recorded in `.webqa/database.sqlite`, so WebQA can answer what
changed. At the end of a run:

```
Since the previous run
  FIXED TEST-006 Admin API /api/admin/users requires authentication (was failed)
```

| Flag | Meaning |
|------|---------|
| `--test` / `-t` | One test's outcomes over time, with the cause recorded at the time. |
| `--bug` / `-b` | When a bug was seen, and the run it stopped reproducing in. |
| `--limit` / `-n` | How many entries to show. |
| `--json` | Machine-readable. |

```
Run              When              Pass  Fail  Error  Skip  Commit
20260825-134715  2026-08-25 13:47     4     1      0     0  a406d7e7
20260825-134629  2026-08-25 13:46     3     2      0     0  a406d7e7
```

Only tests present in both runs are compared: a test that did not run last
time has nothing to be compared against. Evidence is not copied into the
database — history records where each bundle is. Set `WEBQA_DATABASE_URL` to
use PostgreSQL instead. See [docs/history.md](docs/history.md).

---

## AI providers

WebQA works fully without an AI provider. Scanning, deterministic test
generation, browser execution and assertions never need one; the AI proposes
additional tests and explains failures.

| Provider | `ai.provider` | Key env var |
|----------|---------------|-------------|
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` |
| OpenAI | `openai` | `OPENAI_API_KEY` |
| Azure OpenAI | `azure` | `AZURE_OPENAI_API_KEY` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |
| Claude Code (Pro/Max subscription) | `claude-code` | none — uses your `claude login` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` |
| Groq | `groq` | `GROQ_API_KEY` |
| Mistral | `mistral` | `MISTRAL_API_KEY` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` |
| Together AI | `together` | `TOGETHER_API_KEY` |
| xAI (Grok) | `xai` | `XAI_API_KEY` |
| Ollama (local) | `ollama` | none |
| Any other OpenAI-compatible gateway | `custom` | whatever you name |

```bash
export NVIDIA_API_KEY=nvapi-...
webqa plan --ai
```

**No API key?** A Claude Pro or Max subscription is not API access, but it does
include the Claude Code CLI. `ai.provider: claude-code` drives that CLI, so
Claude works with your existing login and no key at all — see
[docs/ai-providers.md](docs/ai-providers.md#claude-with-a-pro-or-max-subscription-and-no-api-key).

Each provider's endpoint and starting model are already known, so naming the
provider is usually the whole configuration. The two exceptions are `azure` and
`custom`, which address a deployment you named: both require `base_url` and
`model`, and neither has a default, because guessing one would send your
application's structure to a host you never chose.

WebQA never sends your repository to a model — it sends the structured
analysis (about 3 KB for the demo app), redacted and capped. Every proposed
test is validated against a fixed action vocabulary before it enters a plan;
proposals using unknown actions, literal credentials or unknown placeholders
are rejected with the reason recorded. See
[docs/ai-providers.md](docs/ai-providers.md).

---

## Supported frameworks

**Frontend (analysed in depth):**

| Framework | Components | Routing | Forms & elements |
|-----------|-----------|---------|------------------|
| React | JSX / TSX | React Router (`<Route>` and `createBrowserRouter`) | JSX |
| Next.js | JSX / TSX | file-based, `pages/` and `app/` | JSX |
| Vue 3 | `.vue` SFCs, Options and `<script setup>` | Vue Router (`createRouter`, `children`, `meta`) | templates |
| Nuxt | `.vue` SFCs | file-based, `pages/` | templates |
| Svelte | `.svelte` components | — | templates |
| SvelteKit | `.svelte` components | file-based, `src/routes/` `+page` | templates |

TypeScript and JavaScript throughout; Vite, Webpack, Parcel and Rsbuild are
detected as build tools.

A single-file component is two languages in one file. WebQA masks one region
while it parses the other, byte for byte, so the script is read by the
TypeScript grammar and the markup by a template scanner — and a line number
from either still points at the right line of the `.vue` file. See
[docs/frameworks.md](docs/frameworks.md).

**Backend (endpoints, methods, auth and status codes detected):**

| Framework | Language | Parser | Confidence |
|-----------|----------|--------|-----------|
| FastAPI | Python | `ast` | Confirmed |
| Flask | Python | `ast` | Confirmed |
| Django / DRF | Python | `ast` | Confirmed (router-generated CRUD: Likely) |
| Express | JS / TS | tree-sitter | Confirmed |
| Go net/http, gorilla/mux, chi, gin, echo, Fiber | Go | text matching | Likely |
| Rails | Ruby | text matching | Likely (`resources`: generated, so Likely) |
| Spring MVC | Java / Kotlin | text matching | Likely |
| Laravel | PHP | text matching | Possible |

Only Python and JavaScript have a bundled parser. The rest are matched against
the shape their routers actually use, and their confidence says so: a `Likely`
endpoint is a real registration WebQA read, not a proven one, and it is
labelled that way everywhere it appears.

Adding a backend framework means adding one `_scan_*` method and one entry in
`BACKEND_SCANNERS`. Nothing else changes. What each scanner deliberately does
*not* claim is listed in [docs/frameworks.md](docs/frameworks.md).

---

## Configuration

`.webqa/config.yaml` is safe to commit: it holds no secrets, only the *names*
of environment variables to read credentials from.

```yaml
project:
  name: my-app
  root: .

application:
  frontend_url: http://localhost:5173
  backend_url: http://localhost:8000

browser:
  browser: chromium
  headless: false
  slow_mo: 0
  trace: retain-on-failure
  screenshot: retain-on-failure

testing:
  timeout: 30000
  retries: 1

ai:
  provider: openai
  model: null

auth:
  test_user:
    email_env: WEBQA_TEST_EMAIL
    password_env: WEBQA_TEST_PASSWORD

security:
  allow_destructive_actions: false
  allow_ai_fixes: false
```

See [docs/configuration.md](docs/configuration.md) for every option.

---

## Security

Defaults are deliberately restrictive:

- Destructive actions are **blocked**.
- AI code fixes are **disabled**.
- Only `localhost` and `127.0.0.1` are treated as safe targets.
- Credentials come from environment variables and are never written to
  config, logs, reports, the database or AI prompts.

Passwords, tokens, cookies, JWTs and API keys are stripped from every piece of
evidence before it is stored or displayed. See
[docs/security.md](docs/security.md).

---

## Development

```bash
pip install -e ".[dev]"
playwright install chromium

pytest tests/unit             # fast, no browser
pytest tests/integration      # launches real Chromium
pytest                        # everything
ruff check webqa tests
```

The integration tests serve their own fixture app over real HTTP, so they need
no external services.

The demo app in `examples/demo-react-app/` is WebQA's reproducible test
target. It contains documented, intentional bugs (see its `BUGS.md`) that the
test suite asserts WebQA can find. **Do not fix them.**

Documentation:

- [Architecture](docs/architecture.md) — module layout and the scan pipeline
- [Frameworks](docs/frameworks.md) — what is read for React, Vue, Svelte and each backend
- [Configuration](docs/configuration.md) — every option
- [Test generation](docs/test-generation.md) — what gets generated and why
- [Browser testing](docs/browser-testing.md) — execution, selectors, isolation, evidence
- [Failure analysis](docs/failure-analysis.md) — signals, source mapping, confidence
- [Bug reports](docs/bug-reports.md) — grouping, severity, stable ids, report formats
- [Test history](docs/history.md) — what is remembered, and what it can answer
- [Regression testing](docs/regression.md) — baselines, verdicts, exit codes
- [AI fixing](docs/ai-fixing.md) — anchored edits, confirmation, verification
- [AI providers](docs/ai-providers.md) — setup and proposal validation
- [Security](docs/security.md) — defaults, credentials and redaction

---

## Limitations

Known and deliberate, as of phase 4:

- Deep analysis targets React. Vue, Svelte and Angular are detected but not
  analysed.
- Laravel endpoints are text-matched, so they are reported as `Possible`.
- URLs built entirely at runtime are recorded as `Unknown` rather than guessed.
- Import aliases (`@/components`) are not resolved; only relative imports are
  followed through the call graph.
- Cross-file API client wrappers are resolved within a file, not across files.
- AI-proposed tests are hypotheses (`POSSIBLE` confidence) until a browser
  runs them.
- An AI fix is only as good as the model behind it. Small models frequently
  produce anchors that do not match, or edits that apply cleanly and are still
  wrong — which is why every fix is verified by re-running the tests rather
  than trusted.
- Root-cause rules cover the failure shapes the analyzer can reason about.
  Anything else is reported as `unknown` rather than guessed at.
- A backend handler's body is read with text patterns, not a parser, so any
  claim resting on it is capped at `likely`.
- A stuck-loading defect can be masked by a crash on the same page: if the
  component throws during render, its fetch never starts.
- Everything from phase 5 onward is not built yet.

---

## Roadmap

Phase 10 in the table at the top is done: Vue, Nuxt, Svelte and SvelteKit on the
frontend, Go, Rails and Spring on the backend, and eight more AI providers.

Still open: Angular, whose templates live in separate files with their own
binding syntax; real parsers for Go, Ruby and Java, which would raise those
backends from `Likely` to `Confirmed`; and Go router groups.

## Contributing

Keep browser automation, AI reasoning and source analysis separate. Use typed
models. Never let a code path claim something it has not verified. Every module
needs tests; every CLI command needs documentation.

## License

MIT.
# WebQA
