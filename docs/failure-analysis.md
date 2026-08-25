# Failure analysis

When a test does not pass, WebQA investigates it. The investigation runs
during `webqa test`, immediately after the verdict, so its conclusions land in
the result and in the evidence bundle.

It happens in two stages, kept apart deliberately.

## Stage 1 — signals

A **signal** is an observation, derived mechanically from the result. No
judgement is involved:

| Signal | Means |
|--------|-------|
| `http_error` | A request came back 4xx/5xx where success was expected. |
| `request_failed` | The request never completed — offline, DNS, reset. |
| `request_missing` | An expected request was never sent at all. |
| `unexpected_success` | A request succeeded that should have been refused. Authorization holes look like this: the 200 *is* the failure. |
| `uncaught_exception` | The page threw. |
| `console_error` | The page logged an error. |
| `element_not_found` | A step could not find the element it needed. |
| `element_missing` / `element_unexpected` | An element expectation did not hold. |
| `wrong_location` | The browser ended up somewhere it should not have — or stayed where it should not have. |
| `text_missing` / `text_unexpected` | A visible-text expectation did not hold. |
| `storage_missing` / `storage_unexpected` | A session key was or was not there. |
| `slow_response` | A response took longer than the test allowed. |

Signals carry where they came from, and that ordering matters more than it
looks:

1. **a step that could not run** — nothing after it happened, so it explains
   the rest;
2. **an expectation that failed** — the reason for the verdict;
3. **anything else recorded during the test** — real evidence, but not why
   this test failed.

A `TypeError` logged while a validation test was running is true, and is kept.
It is not presented as the reason that test failed.

## Stage 2 — root cause

Each of the top signals goes through a set of rules. A rule either explains
the signal using the source and the dependency graph, or returns nothing —
in which case the analysis says `unknown`, which is a real answer.

| Category | Reached when |
|----------|--------------|
| `client_exception` | A stack frame resolved to a project file. |
| `method_not_implemented` | A 405, and the analysis shows that path implemented for other verbs. |
| `missing_auth_check` | A request was served without a session and the handler enforces none. |
| `unguarded_route` / `guard_ineffective` | A page rendered for a signed-out browser. |
| `contract_mismatch` | The body sent shares no field with what the handler reads. |
| `server_error` / `request_rejected` | The endpoint is known; what it did with the input is not. |
| `missing_request` | The interaction ran, nothing left the browser. |
| `render_cascade` | A control is missing and the page threw. |
| `element_missing` / `element_not_rendered` | The control is absent from the page — and from source, or not. |
| `validation_not_enforced` | A form accepted input the test made invalid. |
| `unknown` | No rule reached a conclusion. |

## Confidence

Every claim carries the strength of its evidence, and the ladder is applied
the same way everywhere:

**Confirmed** — the browser observed it *and* source says the same thing.

```text
src/pages/Dashboard.tsx:46 threw: Cannot read properties of undefined (reading 'theme')
  Observed: an uncaught exception — TypeError: Cannot read properties of undefined
  The browser placed it at src/pages/Dashboard.tsx:46.
  That line reads: const theme = user.preferences.theme;
```

**Likely** — an observation plus one inferential step. A handler's body is
read with a text pattern rather than a parser, so a contract mismatch stops
here:

```text
the request body does not match the handler: client sends {userEmail}, the handler reads {email}
  Observed: POST /api/auth/forgot-password returned 500.
  Observed: the request body carried {userEmail}.
  Source: the handler at server.mjs:153 reads {email}.
```

**Possible** — a lead consistent with what was seen, not established. A form
that accepted invalid input is here: WebQA can see the submission was
accepted, not which check should have rejected it.

**Unknown** — nothing matched. The analysis says what was observed, what was
expected, and that no rule tied it to the source.

`webqa scan` must have run for any source claim to be possible. Without an
analysis every cause is `unknown`, and says so.

## Source mapping

A stack frame is a URL the dev server handed out, not a file:

```text
at Dashboard (http://localhost:5173/src/pages/Dashboard.tsx:46:29)
```

The mapper strips the origin and cache-busting query, resolves the path
against the project, and reads the line. Frames resolve to one of three
things, and only the first is ever used as a place to look:

- **project** — a file that exists in the project;
- **dependency** — `node_modules`, a pre-bundled dep: real, but not yours;
- **unmapped** — nothing matched, reported as-is rather than approximated.

When a frame points at generated code with a `.map` beside it, the source map
is read and the original position replaces the generated one.

## The dependency graph in reverse

The graph built during `webqa scan` runs backwards here. A request that never
left the browser is explained by whatever should have sent it:

```text
DELETE /api/posts/:id   never observed
  └─ called from        src/api/client.ts:88 (deletePost)
      └─ reached through handleDelete()      src/pages/Posts.tsx
```

That is why a missing request points at the page's handler rather than the API
client: the client did not misbehave, something before it never reached the
client at all.

## Where the analysis goes

- On the result, as `analysis` — so `--json` and `.webqa/reports/last-run.json`
  carry it.
- In the evidence bundle's `evidence.json`, under `analysis`.
- On the terminal, as one line per failure with its confidence, and the
  strongest claim expanded under the test that produced it.
