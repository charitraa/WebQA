# Security

WebQA drives a real browser against a real application and reads your source
code. It is built so that the careless path is the safe one.

## Safe by default

| Behaviour | Default | Opt in with |
|-----------|---------|-------------|
| Destructive actions (delete, change password, send email, payments) | Blocked | `security.allow_destructive_actions: true` |
| AI code fixes | Disabled | `security.allow_ai_fixes: true` **and** explicit confirmation per patch |
| Non-local targets | Warn and confirm | `security.confirm_non_local: false` or add to `allowed_hosts` |
| Git history | Never modified | Nothing — WebQA never commits, branches or rewrites |

Targets on `localhost` and `127.0.0.1` are treated as safe. Anything else,
particularly a URL containing a production marker, triggers a confirmation
prompt before a test runs.

## Credentials

Credentials are **never** stored in `.webqa/config.yaml`, logs, reports,
screenshots metadata, the database, or AI prompts. The config records only the
*name* of an environment variable:

```yaml
auth:
  test_user:
    email_env: WEBQA_TEST_EMAIL
    password_env: WEBQA_TEST_PASSWORD
```

Values are read from the environment at run time and used only to fill a login
form. Use a dedicated test account on a non-production environment.

## Redaction

Everything leaving the browser toward a report, the database or a model passes
through `webqa/util/redaction.py` first.

**Removed by key** — the key is kept (which field was sent is useful evidence),
the value is replaced: `password`, `access_token`, `refresh_token`,
`authorization`, `cookie`, `set-cookie`, `api_key`, `x-api-key`, `csrf_token`,
`session`, `client_secret`, `private_key`, and anything containing `password`,
`secret`, `token`, `auth`, `cookie` or `credential`.

**Removed by shape**, wherever they appear in free text: JWTs, `Bearer`/`Basic`
authorization values, OpenAI (`sk-…`), Anthropic (`sk-ant-…`), GitHub
(`ghp_…`), Google (`AIza…`) and AWS (`AKIA…`) keys, and PEM private key blocks.

**Removed by value**: credentials resolved from your configured test accounts
are scrubbed literally, catching secrets with no recognisable shape.

Redaction covers URLs (query parameters and userinfo), request and response
bodies (JSON and form-encoded, parsed and re-serialised), headers, and log
records. When a sensitive key holds a container, the structure is preserved and
every scalar inside it is redacted — so evidence stays readable without leaking
a value whose own key would not have flagged it.

Redaction is conservative by design: it would rather blank an innocuous field
than leak one credential.

## Evidence on disk

Failure evidence bundles hold a screenshot, the page's DOM, the console log,
the full network record and a Playwright trace. Everything is redacted before
it is written: request and response bodies and headers by the recorders at
capture time, and the DOM, console text and storage values on the way into the
bundle.

Browser storage is captured for key *presence*, not content. A value whose key
looks like a credential holder — `authToken`, `refresh_token`, `sessionId` —
is replaced at the moment of capture, so it never reaches a result, a report
or a bundle. Cookies contribute names only; a cookie's value is a session
credential and is never recorded.

`.webqa/.gitignore` keeps `evidence/`, `screenshots/`, `traces/` and
`reports/` out of commits. A trace is a full browser recording, including
whatever was on screen: treat a bundle as sensitive even though credentials
have been stripped from it.

## Handling of AI output

- AI-generated actions are validated against a fixed tool schema before
  execution. The model chooses *which* action; Playwright performs it.
- The model cannot run shell commands.
- The model never receives credentials, and only receives the staged context
  a phase needs, capped by `ai.max_context_chars`.

## Source code

WebQA reads your source to understand it. It does not transmit your repository
to a model — it sends the structured analysis. It never modifies source without
showing a diff and receiving explicit confirmation, and only when
`allow_ai_fixes` is enabled.

## Reporting a vulnerability

Open an issue describing the impact and reproduction. Do not include real
credentials or unredacted evidence bundles.
