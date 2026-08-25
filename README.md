# WebQA

**AI-powered autonomous web application testing.**

WebQA reads your application's source code, works out what it actually does,
generates a test plan from that understanding, drives a real Chromium browser
through those tests, and explains every failure with evidence tied back to the
line of code responsible.

```
AI       = reasoning          Playwright = browser execution
AST      = source understanding   SQLite  = memory
Git      = history            Reports    = evidence
```

The rule that shapes every part of it: **WebQA never claims something it did
not observe.** A test passes only when a real browser proved it. A root cause
is labelled `Confirmed`, `Likely`, `Possible` or `Unknown` based on the
evidence actually collected. Unimplemented functionality says
`NOT IMPLEMENTED` rather than returning a plausible-looking number.

---

## Status

WebQA is being built in phases. This is what works today.

| Phase | Capability | State |
|-------|-----------|-------|
| 1 | `webqa init`, `webqa scan`, `webqa status` — real React/Vite/TS source analysis | **Done** |
| 2 | `webqa plan` — structured test generation, AI provider abstraction | **Done** |
| 3 | `webqa test` — Playwright execution | Not started |
| 4 | Browser observation (DOM, console, network, screenshots) | Not started |
| 5 | Failure analysis | Not started |
| 6 | Bug reports | Not started |
| 7 | Test history | Not started |
| 8 | Regression testing | Not started |
| 9 | AI fixing | Not started |
| 10 | More frameworks and AI providers | Not started |

Commands from unbuilt phases are not registered and not faked.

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
    G --> H[Playwright / Chromium]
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

Requires **Python 3.12+**.

```bash
git clone <repository-url> webqa
cd webqa

python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Chromium, needed from phase 3 onward
playwright install chromium
```

Verify:

```bash
webqa --version
```

---

## Quick start

```bash
cd path/to/your-react-app

webqa init      # create .webqa/
webqa scan      # analyse the source
webqa status    # show project state
```

Try it against the bundled demo app, which is deliberately broken:

```bash
cd examples/demo-react-app
webqa init
webqa scan --routes --forms --apis
```

---

## CLI commands

| Command | Description |
|---------|-------------|
| `webqa init [DIR]` | Create the `.webqa/` workspace and a starter `config.yaml`. |
| `webqa scan` | Analyse the source and cache the result in `.webqa/memory/analysis.json`. |
| `webqa plan` | Generate a structured test plan into `.webqa/tests/plan.json`. |
| `webqa status` | Show configuration, credentials availability and analysis freshness. |

Global flags: `--verbose` for debug logging, `--version`, `-h/--help`.

### `webqa init`

Detects the project name from `package.json` and the dev-server port from
`vite.config.*`, then writes `.webqa/` with a `.gitignore` that keeps run
artefacts out of your commits.

| Flag | Meaning |
|------|---------|
| `--name` | Override the project name. |
| `--frontend-url` | URL of the app under test. |
| `--backend-url` | Backend API base URL. |
| `--ai-provider` | `openai`, `anthropic`, `gemini` or `ollama`. |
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
Buttons / links          19
Potential workflows      19

19 files scanned, 0 skipped, 0 parse errors in 0.14s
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

---

## AI providers

WebQA works fully without an AI provider. Scanning, deterministic test
generation, browser execution and assertions never need one; the AI proposes
additional tests and explains failures.

| Provider | `ai.provider` | Key env var |
|----------|---------------|-------------|
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` |
| OpenAI | `openai` | `OPENAI_API_KEY` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` |
| Ollama (local) | `ollama` | none |

```bash
export NVIDIA_API_KEY=nvapi-...
webqa plan --ai
```

WebQA never sends your repository to a model — it sends the structured
analysis (about 3 KB for the demo app), redacted and capped. Every proposed
test is validated against a fixed action vocabulary before it enters a plan;
proposals using unknown actions, literal credentials or unknown placeholders
are rejected with the reason recorded. See
[docs/ai-providers.md](docs/ai-providers.md).

---

## Supported frameworks

**Frontend (analysed in depth):** React with Vite, TypeScript and JavaScript.
Routing via React Router (both `<Route>` JSX and `createBrowserRouter`
objects), plus Next.js file-based routing.

**Backend (endpoints, methods, auth and status codes detected):**

| Framework | Parser | Confidence |
|-----------|--------|-----------|
| FastAPI | Python `ast` | Confirmed |
| Flask | Python `ast` | Confirmed |
| Django / DRF | Python `ast` | Confirmed (router-generated CRUD: Likely) |
| Express | tree-sitter | Confirmed |
| Laravel | text matching | Possible — no PHP parser is bundled |

Adding a backend framework means adding one `_scan_*` method and one entry in
`BACKEND_SCANNERS`. Nothing else changes.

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
pytest              # run the suite
pytest -m "not integration"   # skip anything needing a browser
ruff check webqa tests
```

The demo app in `examples/demo-react-app/` is WebQA's reproducible test
target. It contains documented, intentional bugs (see its `BUGS.md`) that the
test suite asserts WebQA can find. **Do not fix them.**

Documentation:

- [Architecture](docs/architecture.md) — module layout and the scan pipeline
- [Configuration](docs/configuration.md) — every option
- [Test generation](docs/test-generation.md) — what gets generated and why
- [AI providers](docs/ai-providers.md) — setup and proposal validation
- [Security](docs/security.md) — defaults, credentials and redaction

---

## Limitations

Known and deliberate, as of phase 1:

- Deep analysis targets React. Vue, Svelte and Angular are detected but not
  analysed.
- Laravel endpoints are text-matched, so they are reported as `Possible`.
- URLs built entirely at runtime are recorded as `Unknown` rather than guessed.
- Import aliases (`@/components`) are not resolved; only relative imports are
  followed through the call graph.
- Cross-file API client wrappers are resolved within a file, not across files.
- AI-proposed tests are hypotheses (`POSSIBLE` confidence) until a browser
  runs them.
- Everything from phase 3 onward is not built yet.

---

## Roadmap

Phases 3–10 in the table at the top, in order. Playwright execution next, then
browser observation, failure analysis and bug reports.

## Contributing

Keep browser automation, AI reasoning and source analysis separate. Use typed
models. Never let a code path claim something it has not verified. Every module
needs tests; every CLI command needs documentation.

## License

MIT.
# WebQA
