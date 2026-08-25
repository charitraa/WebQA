# Configuration

WebQA reads `.webqa/config.yaml` from the nearest ancestor directory that has
one. The file contains **no secrets** — only the names of environment
variables to read credentials from — so it is safe to commit.

## `project`

| Key | Default | Meaning |
|-----|---------|---------|
| `name` | folder or `package.json` name | Label used in output and reports. |
| `root` | `.` | Project root, relative to the config file. |

## `application`

| Key | Default | Meaning |
|-----|---------|---------|
| `frontend_url` | detected from `vite.config.*` | Where the app under test is served. |
| `backend_url` | detected when obvious | Backend API base URL. |
| `api_prefixes` | `["/api"]` | Path prefixes that identify API traffic when the backend shares the frontend's origin (a Vite proxy, for example). |

## `browser`

| Key | Default | Meaning |
|-----|---------|---------|
| `browser` | `chromium` | `chromium`, `firefox` or `webkit`. |
| `headless` | `false` | Run without a visible window. |
| `slow_mo` | `0` | Milliseconds to pause between actions; useful when watching a run. |
| `viewport_width` / `viewport_height` | `1280` / `800` | Browser viewport. |
| `trace` | `retain-on-failure` | `off`, `on`, or `retain-on-failure`. A retained trace opens with `playwright show-trace`. |
| `screenshot` | `retain-on-failure` | Same three settings. `retain-on-failure` keeps a test's final screenshot only when it did not pass; a screenshot an explicit `screenshot` step asked for is always kept. |
| `full_page_screenshots` | `true` | Capture the whole scrollable page rather than just the viewport. |

## `testing`

| Key | Default | Meaning |
|-----|---------|---------|
| `timeout` | `30000` | Per-action timeout in milliseconds. |
| `retries` | `1` | Retries for a failing test. |
| `max_steps` | `40` | Hard ceiling on agent steps per test, so a loop cannot run forever. |

## `ai`

| Key | Default | Meaning |
|-----|---------|---------|
| `provider` | `null` | `openai`, `anthropic`, `gemini`, `ollama`, or `null` for none. |
| `model` | `null` | Model identifier for that provider. |
| `api_key_env` | provider default | Environment variable holding the key. Defaults: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`. |
| `base_url` | `null` | Override the API endpoint (self-hosted or Ollama). |
| `temperature` | `0.0` | Deterministic by default. |
| `max_tokens` | `4096` | Response cap. |
| `max_context_chars` | `60000` | Hard ceiling on context handed to the model. |

With `provider: null`, scanning and deterministic test generation still work.
AI-assisted planning and diagnosis do not, and say so.

## `auth`

Credentials are referenced by environment variable name and read at run time.

```yaml
auth:
  test_user:
    email_env: WEBQA_TEST_EMAIL
    password_env: WEBQA_TEST_PASSWORD
  admin_user:
    email_env: WEBQA_ADMIN_EMAIL
    password_env: WEBQA_ADMIN_PASSWORD
```

`webqa status` reports which of these resolve, without printing their values.

## `security`

| Key | Default | Meaning |
|-----|---------|---------|
| `allow_destructive_actions` | `false` | Permit deletes, password changes, outbound email and similar. |
| `allow_ai_fixes` | `false` | Permit the AI fixer to propose patches. Applying one always needs explicit confirmation as well. |
| `allowed_hosts` | `localhost`, `127.0.0.1`, `0.0.0.0`, `[::1]` | Targets that need no extra confirmation. |
| `production_markers` | `prod`, `www.` | Substrings that mark a URL as production. |
| `confirm_non_local` | `true` | Prompt before testing a host that is not allow-listed. |

## `scan`

| Key | Default | Meaning |
|-----|---------|---------|
| `exclude_dirs` | `node_modules`, `.git`, `dist`, `build`, `.next`, `.venv`, … | Directories never walked. |
| `max_file_bytes` | `1000000` | Files larger than this are skipped; minified bundles carry no signal. |
| `source_dirs` | `[]` | Limit the walk to these subdirectories. Empty means the whole project. |

## Environment variables

| Variable | Effect |
|----------|--------|
| `WEBQA_DATABASE_URL` | Override the SQLite URL, e.g. to use PostgreSQL. |
| `WEBQA_NO_BANNER` | Suppress the header panel. |
| `WEBQA_TEST_EMAIL` etc. | Whatever names `auth` refers to. |
