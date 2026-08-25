# Bug reports

Every test that does not pass becomes a bug report. The report is built from
the failure and its analysis — there is no field in it that is not backed by
something the browser did or the analyzer read.

Bugs are recorded automatically at the end of `webqa test`, into
`.webqa/reports/bugs.json`.

```bash
webqa bugs                     # what the last run found
webqa bugs --id BUG-003        # one bug in full
webqa bugs --severity critical # filter
webqa bugs --all               # include bugs the last run did not reproduce
webqa bugs --json              # machine-readable
```

## One defect, not one per test

Three tests failing because the same component throws is **one** bug seen
three times. Grouping is by a fingerprint derived from what the bug *is* —
its category, its normalised title, the files it implicates and its subject —
so line numbers shifting or a record id changing does not split one bug into
two:

```
BUG-004  high  src/pages/Dashboard.tsx:46 threw: Cannot read   confirmed
               properties of undefined (reading 'theme')
               found by TEST-014, TEST-018
```

## Identity across runs

A bug keeps its number. Ids are assigned from the stored collection, so
`BUG-004` means the same defect tomorrow, and `times_seen` counts the runs
that reproduced it.

A bug is marked `not_reproduced` only when a run actually re-ran a test that
found it. Not running a test is not evidence that its bug is gone, so bugs
from untouched tests are carried forward unchanged.

## Severity

Severity comes from the root-cause category, raised one level when the failing
test was an authorization test — whatever broke, that is a security finding.

| Severity | Categories |
|----------|-----------|
| critical | `missing_auth_check`, `unguarded_route`, `guard_ineffective` |
| high | `client_exception`, `contract_mismatch`, `method_not_implemented`, `server_error`, `missing_request` |
| medium | `request_rejected`, `validation_not_enforced`, `render_cascade`, `element_missing`, `unknown` |

An unexplained failure is still a bug — reported with confidence `unknown` and
the observations that produced it, never with a plausible-sounding cause
invented to fill the gap.

## What a report contains

```text
BUG-005  The request body does not match the handler:
         client sends {userEmail}, the handler reads {email}

  Severity:   high
  Confidence: likely
  Category:   contract_mismatch
  Found by:   TEST-009

Expected
  POST /api/auth/forgot-password succeeds

Observed
  POST /api/auth/forgot-password -> 500

Why
  Observed: POST /api/auth/forgot-password returned 500.
  Observed: the request body carried {userEmail}.
  Source: the handler at server.mjs:153 reads {email}.
  No field the client sends is one the handler reads.

Source
  → src/api/client.ts:59 (requestPasswordReset)
  → server.mjs:153

Evidence: .webqa/evidence/20260825-133405/test-009-forgot-password
Commit: a406d7e7 (main)
```

## Reports

```bash
webqa report                       # Markdown, HTML and JSON into .webqa/reports/
webqa report --format md           # one format
webqa report --format md --stdout  # print instead of writing
webqa report -o build/qa-report.html --format html
```

| Format | Contains |
|--------|----------|
| Markdown | Summary counts, every bug with its reasoning and sources, the full results table. |
| HTML | The same, as one self-contained file — no CDN, no external stylesheet — with screenshots linked relative to the report so it stays small and still opens offline. |
| JSON | The bug collection plus the whole run, so CI can assert on any field the terminal shows. |

The HTML report escapes everything it renders: page text, console output and
titles come from the application under test and are treated as data.

Credentials never reach a report. They were stripped from requests, console
messages and storage values at capture time, before any of it reached a
result.
