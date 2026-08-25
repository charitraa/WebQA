# .webqa

This directory holds WebQA's project workspace.

- `config.yaml`   -- project configuration (safe to commit; contains no secrets)
- `database.sqlite` -- test history (generated)
- `tests/`        -- generated test plans
- `reports/`      -- generated reports
- `screenshots/`  -- captured evidence
- `traces/`       -- Playwright traces
- `evidence/`     -- per-run failure evidence bundles
- `memory/`       -- cached project analysis

Credentials are never stored here. Test accounts are referenced by environment
variable name in `config.yaml` and read from the environment at run time.
