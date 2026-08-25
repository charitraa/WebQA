# Test history

Every `webqa test` run is recorded: what ran, how each test did, what the
debugger concluded, and which bugs were seen. That is what lets WebQA answer
questions no single run can — what changed, when a defect first appeared,
which commit it was last seen against.

```bash
webqa history                    # recent runs
webqa history --test TEST-006    # one test over time
webqa history --bug BUG-002      # when a bug was seen, and when it stopped
webqa history -n 50 --json
```

## Where it lives

SQLite, at `.webqa/database.sqlite`, reached only through SQLAlchemy and the
repositories in `webqa/storage/repositories/`. Nothing outside that package
writes SQL, and the URL comes from configuration:

```bash
WEBQA_DATABASE_URL=postgresql+psycopg://user@host/webqa webqa test
```

so moving off SQLite is a setting rather than a rewrite.

Four tables: `runs`, `test_results`, `bugs`, `bug_sightings`. Evidence is *not*
duplicated into the database — screenshots, DOM snapshots and traces stay in
their bundles on disk, and history records where they are. That keeps the
database small enough to keep for a long time.

The schema is stamped with a version. A database written by a newer WebQA is
refused rather than written to.

## What changed since last time

At the end of a run, WebQA compares it with the run before:

```
Since the previous run
  FIXED TEST-006 Admin API /api/admin/users requires authentication (was failed)
```

Only tests present in **both** runs are compared. A test that did not run last
time has nothing to be compared against, and reporting it as a transition
would be inventing one. This is a comparison, not a regression suite — running
history's tests deliberately is `webqa regression` in phase 8.

## A test over time

```
Admin API /api/admin/users requires authentication

  2026-08-25 13:47  PASSED   20260825-134715  a406d7e7
  2026-08-25 13:46  FAILED   20260825-134629  a406d7e7
      GET /api/admin/users has no authentication check (confirmed)

1 pass, 1 fail, 0 error across 2 recorded run(s).
```

The cause is stored alongside the outcome, so history shows *why* a test was
failing then, not just that it was.

## A bug over time

A bug is one row plus one sighting per run that reproduced it:

```
GET /api/admin/users has no authentication check

  Severity:  critical
  Status:    not_reproduced
  Seen in:   1 run(s)
  First run: 20260825-134629
  Stopped reproducing in 20260825-134715

Sightings
  2026-08-25 13:46  20260825-134629  a406d7e7  TEST-006
```

`webqa bugs` hides bugs the latest run did not reproduce; `webqa bugs --all`
shows them, and the count always describes the rows above it.

A bug that comes back is reopened, keeping its number and both sightings —
WebQA does not quietly file a returning defect as a new one.

## Identity without the JSON

Bug ids come from `.webqa/reports/bugs.json`, falling back to the history
database when that file is missing. Deleting the file does not renumber every
known defect.

## When history is unavailable

History is valuable, but a database problem must never lose a run that already
happened. Writes report whether they succeeded, and the CLI says so:

```
⚠ This run was not added to the history database.
```

Reads return "nothing is known", which the commands phrase as such rather than
as "nothing happened".
