# Test generation

`webqa plan` turns the cached analysis into a structured, serializable test
plan at `.webqa/tests/plan.json`.

Generation is **deterministic**: the same analysis always produces the same
tests, in the same order, with the same ids. AI enrichment is opt-in and
additive.

## Running it

```bash
webqa plan                        # generate from the cached analysis
webqa plan --show                 # print each test with its rationale
webqa plan --steps                # print every step and expectation
webqa plan --category validation  # only one category
webqa plan --ai                   # also ask the AI for proposals
webqa plan --json                 # machine-readable output
webqa plan -o custom-plan.json    # write elsewhere
```

## What gets generated, and when

A test is only produced when the analysis contains the facts it needs. No
login form means no login test.

| Category | Generated from |
|----------|----------------|
| **Authentication** | Auth flows correlated across routes, client calls and backend endpoints: login, invalid credentials, register, forgot/reset/change password, logout |
| **Authorization** | Guarded routes (unauthenticated access), admin routes, admin endpoints with no detected auth check |
| **Functional** | Forms with write calls (create/update), routes that fetch on mount (read), controls traced through the dependency graph to a `DELETE` |
| **Validation** | Declared field rules: required, `minLength`, `type=email`, and password/confirmation pairs |
| **Error handling** | Unknown-route 404, client/server contract mismatches, and real network-failure simulation |
| **UI** | Navigation across public routes, and loading-state/console-error checks on routes that fetch on mount |

## Anatomy of a test

```json
{
  "id": "TEST-001",
  "name": "Login",
  "category": "authentication",
  "priority": "critical",
  "preconditions": [{ "kind": "signed_out" }],
  "steps": [
    { "action": "clear_session" },
    { "action": "navigate", "target": "/login" },
    {
      "action": "fill",
      "target": "Email",
      "value": "{{test_email}}",
      "selector": { "role": "textbox", "label": "Email", "css": "[name=\"email\"]" }
    },
    { "action": "click", "target": "Sign in" }
  ],
  "expected": [
    { "kind": "network_status_range", "target": "POST /api/auth/login", "value": "2xx" },
    { "kind": "url_not_matches", "target": "/login" }
  ],
  "rationale": "A login route (/login) renders a form with 2 field(s) submitting to POST /api/auth/login.",
  "source_refs": [{ "file": "src/pages/Login.tsx", "line": 30 }],
  "generated_by": "deterministic",
  "confidence": "confirmed"
}
```

Three fields make a test auditable rather than magic:

- **`rationale`** — why WebQA thinks this test is worth running.
- **`source_refs`** — the exact source that justified it.
- **`confidence`** — `confirmed` when read straight from source, lower when
  inferred.

## Expectations

Assertions are structured so they can be checked deterministically against
browser observations, not judged by a model:

`url_matches`, `url_not_matches`, `text_visible`, `text_not_visible`,
`element_visible`, `element_absent`, `network_status`,
`network_status_range`, `network_request_made`, `no_console_errors`,
`no_failed_requests`, `storage_has`, `storage_lacks`,
`response_time_under`.

A **soft** expectation is reported but does not fail the test.

## Actions

The complete permitted vocabulary. Anything else — including anything an AI
proposes — is rejected before it reaches the browser. There is no shell action.

`navigate`, `click`, `fill`, `select`, `check`, `uncheck`, `upload`, `press`,
`hover`, `scroll`, `wait`, `screenshot`, `inspect_dom`, `inspect_network`,
`inspect_console`, `get_current_url`, `login_as`, `clear_session`,
`set_network`.

## Selectors

Every step carries a `selector` in the priority order from the spec:
accessible role and name, then label, placeholder, test id, and a CSS selector
only as a fallback. The executor tries each in turn and records which one
worked, so brittle selectors become visible instead of silently flaky.

## Test data

Field values are `{{placeholders}}`, resolved at run time — never at plan time.
A plan file therefore contains no credentials and is safe to commit.

Generated identities use the reserved `example.com` domain and the fictional
`+1-555` phone range, so no real person can ever be contacted. Values are
seeded, so a run is reproducible, and stable within a run so a value used at
registration matches the one used at sign-in.

See `{{test_email}}`, `{{random_email}}`, `{{random_password}}`,
`{{invalid_email}}`, `{{weak_password}}`, `{{long_string}}`, `{{test_file}}`
and others in `webqa/tests/data.py`.

## Safety flags

- **`destructive: true`** — the test changes server state. It is skipped
  unless `security.allow_destructive_actions` is enabled.
- **`requires_credentials: true`** — the test needs a configured test account
  and is skipped when one is not available.

## Staleness

Each plan records a fingerprint of the analysis facts it depends on. When the
source changes, `webqa plan` says the previous plan is out of date rather than
silently running against stale assumptions.
