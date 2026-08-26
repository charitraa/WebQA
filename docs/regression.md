# Regression testing

`webqa regression` re-runs tests WebQA has run before and answers one
question: **did anything that used to work stop working?**

```bash
webqa regression                          # every test history knows an outcome for
webqa regression --passing                # only what was passing: the strict suite
webqa regression --failing                # only what was failing: did the fixes land?
webqa regression --all                    # every enabled test, compared where possible
webqa regression --bug BUG-003            # just the tests that found one bug
webqa regression --baseline 20260825-1408 # compare against one recorded run
webqa regression --strict                 # fail on any failure, not only regressions
```

It is an ordinary browser run with a baseline attached: the same execution, the
same evidence bundles, the same bug reports, recorded into history exactly like
`webqa test`. Only the question at the end differs.

## The baseline

By default the baseline is **the last thing observed about each test**, which
is not the same as the previous run. A test skipped last time may have failed
in the run before, and that is still what is known about it. `--baseline RUN_ID`
pins the comparison to one run instead — for "compare against what we shipped".

## Verdicts

| Verdict | Means |
|---------|-------|
| `regressed` | Was passing, now fails or errors. **This is what the command exists to find.** |
| `fixed` | Was failing or erroring, now passes. |
| `still failing` | Was failing, still is. Reported, not counted as a regression. |
| `still passing` | Working before and now. |
| `new` | Ran, but nothing was known about it before. |
| `not run` | Known before, not exercised this time. |

Two rules keep this honest:

**A test with no history cannot regress.** It is reported as `new`, never
measured against a past that was never observed.

**A skipped test is not evidence.** It is carried as `not run`, and a bug is
never declared fixed because nobody looked.

## Output

```
Test      Name                              Before  Now     
TEST-003  Unauthenticated access to /posts  passed  failed  regressed
TEST-004  Unauthenticated access to /profile passed passed  still passing

Regression detected.

Previously passing, now failing
  TEST-003 Unauthenticated access to /posts
        passed in 20260825-140812, now failed
        the guard on /posts did not stop an anonymous visitor
```

The root cause travels with the regression, so the report says *why* it broke,
not only that it did.

Tests left out of the suite are listed with the reason — a regression run never
silently drops anything:

```
10 test(s) left out of this suite:
  TEST-005 — was failed, not passing
  TEST-010 — was error, not passing
```

## Exit codes

| Code | When |
|------|------|
| `0` | No regressions. |
| `1` | A regression was detected — or, with `--strict`, any test failed. |
| `2` | Nothing to compare against, nothing to run, or a bad selection. |

A pre-existing failure does **not** fail the command by default. A gate that
cannot go green while a known bug is open is a gate nobody keeps; `--strict`
is there when you want the stricter contract.

Note what this means across consecutive runs: once a regression has been
recorded, it becomes the last known outcome, so the *next* run reports it as
`still failing` rather than as a new regression. Pin `--baseline` to the last
good run when you want the comparison to stay fixed while you work.

## Verifying a fix

```bash
webqa regression --bug BUG-005
```

runs only the tests that found `BUG-005`. If they pass, the bug's status
becomes `not_reproduced` and history records the run it stopped reproducing in
— which is what `webqa fix` will build on in phase 9.
