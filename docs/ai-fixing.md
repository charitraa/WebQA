# AI fixing

`webqa fix BUG-004` asks the configured model for a fix, shows you the diff,
applies it only if you say so, and then **re-runs the tests to find out whether
it worked**.

It is off by default. It is the only part of WebQA that writes to your source.

```yaml
security:
  allow_ai_fixes: true
```

```bash
webqa fix BUG-004 --dry-run     # propose and show the diff; write nothing
webqa fix BUG-004               # propose, confirm, apply, verify
webqa fix BUG-004 --revert      # undo the last fix applied for this bug
webqa fix BUG-004 --revert-on-failure   # undo automatically if it did not work
webqa fix BUG-004 --no-regression       # skip the side-effect check
```

## Anchored edits, not patches

The model is never asked for a patch file. Diffs from language models are
routinely malformed, and a malformed diff applied to real source is how a tool
destroys a working tree.

Instead it returns **anchored edits**: for each change, the exact text to
replace and the text to replace it with. That form can be checked before
anything is written. WebQA verifies the anchor appears in the file **exactly
once** and refuses otherwise:

```
No fix proposed: no usable edit was produced
  edit 1 (server.mjs): the text to replace appears 6 times, so the edit is ambiguous
  Nothing was applied: a proposal is applied whole or not at all.
```

Every refusal is a real one seen in practice: a model quoting the source
inexactly, adding line numbers, or picking an anchor that is not unique.

An edit is refused when it names a file outside the project, a file inside
`.webqa/`, `.git/` or `node_modules/`, a file that does not exist, an anchor
that is empty, an anchor that matches zero or many times, or a replacement
identical to the original. **One bad edit rejects the whole proposal** — half a
fix leaves the source in a state nobody asked for.

If validation rejects everything, WebQA retries once, telling the model exactly
what did not fit. One retry distinguishes a model that quoted loosely from one
that cannot do the task.

The model may also decline. `cannot_fix` is a valid answer and is preferred
over a guess.

## Confirmation and backups

The unified diff is printed, then:

```
Apply this change to 1 file(s)? [y/N]
```

`--yes` skips the prompt, for automation after a reviewed `--dry-run`.
Uncommitted changes in a file about to be rewritten are called out first.

Before writing, every touched file is copied to
`.webqa/fixes/<bug>/<timestamp>/`. `--revert` restores from there byte for
byte. Anchors are re-validated immediately before writing, since the file may
have changed between the proposal and the confirmation, and a write that fails
partway restores what it had already written.

**Nothing is ever committed.** Git history is never modified.

## Verification

Applying a fix proves nothing. WebQA re-runs the tests that found the bug, in a
real browser, and judges from that.

The question it asks is **whether the bug still reproduces** — matched by the
same fingerprint that groups bug sightings across runs — not whether every test
that once found it now passes. Those differ more often than you would expect:

```
✓ BUG-004 no longer reproduces: TEST-014 passed, TEST-018 failed

⚠ 1 of its test(s) still fail, for a different reason than the bug being fixed:
  TEST-018 /dashboard finishes loading and logs no errors
        no root cause established for: No loading indicator remains after 3000ms
Those are separate findings; the next run files them as their own bugs.
```

Fixing the crash on that page revealed a slow request the crash had been
hiding. Reverting a working fix because of that would have been wrong.

A test that was **passing** before and fails now is a different matter: that is
the fix breaking something, and it is reported as such.

## Side effects

After the bug stops reproducing, WebQA re-runs every previously-passing test:

```
Checking for side effects (32 previously-passing test(s))
✓ No regressions in 32 re-run test(s).
```

`--no-regression` skips it, and says plainly that nothing is then claimed about
the rest of the application.

## Exit codes

| Code | When |
|------|------|
| `0` | The bug no longer reproduces and nothing else broke. |
| `1` | Still reproduces, the change broke a passing test, or no usable fix was produced. |
| `2` | Fixes are disabled, no provider is configured, or the bug is unknown. |

## What this is not

The model sees the bug report, the evidence and the implicated source — not
your repository. It proposes; WebQA validates, you confirm, and the browser
decides. A fix that "looks right" and fails verification is reported as a
failure, never as a success.

A fix built on a `possible` diagnosis is a suggestion, not a correction, and
WebQA says so before proposing one.
