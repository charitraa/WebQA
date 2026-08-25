# AI providers

WebQA treats the AI as one replaceable component. Everything outside
`webqa/providers/` calls two methods and never knows which provider is in use:

```python
class AIProvider:
    def generate(self, prompt, context=None, system=None) -> AIResponse: ...
    def structured_output(self, schema, prompt, context=None, system=None) -> BaseModel: ...
```

## What works without a provider

Scanning, deterministic test generation, browser execution, assertions and
reports all work with no AI configured. The AI adds proposals and explanations;
it is not on the critical path. With `ai.provider: null`, WebQA says so rather
than degrading into invented output.

## Supported providers

| Provider | `ai.provider` | Key env var | Default endpoint | Default model |
|----------|---------------|-------------|------------------|---------------|
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` | `https://integrate.api.nvidia.com/v1` | `meta/llama-3.1-8b-instruct` |
| OpenAI | `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1` | `gpt-4o-mini` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1` | `claude-sonnet-4-5` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` | `https://generativelanguage.googleapis.com/v1beta` | `gemini-2.0-flash` |
| Ollama (local) | `ollama` | none | `http://localhost:11434/v1` | `llama3.1` |

NVIDIA and Ollama speak the OpenAI wire format, so all three share one
implementation and differ only in defaults.

## NVIDIA setup

```bash
export NVIDIA_API_KEY=nvapi-...
```

```yaml
ai:
  provider: nvidia
  model: meta/llama-3.1-8b-instruct
  temperature: 0.0
  max_tokens: 4096
  timeout: 300
```

Any model id from build.nvidia.com works, for example
`meta/llama-3.3-70b-instruct`, `nvidia/llama-3.3-nemotron-super-49b-v1` or
`deepseek-ai/deepseek-r1`.

### Choose the model for latency, not size

Measured against the bundled demo app (a ~900-token prompt), on a standard
account:

| Model | Time to first full reply |
|-------|--------------------------|
| `meta/llama-3.1-8b-instruct` | under 1 second |
| `meta/llama-3.3-70b-instruct` | over 250 seconds, often timing out |

Large models on shared capacity queue heavily. The 8B default answers
immediately and is more than capable of proposing test cases, because the hard
work — understanding the application — was already done by the analyzer. Pick a
bigger model only if you find its proposals meaningfully better, and raise
`timeout` when you do.

If a request does time out, WebQA reports it and keeps the deterministic plan
rather than producing nothing.

## Overriding the endpoint

Any OpenAI-compatible gateway works by pointing `base_url` at it:

```yaml
ai:
  provider: openai
  base_url: https://my-gateway.internal/v1
  api_key_env: MY_GATEWAY_TOKEN
  model: my-model
```

## What is sent

Never your repository. WebQA sends the **structured analysis** — routes, form
fields, API paths, endpoint methods — built by the scanner, capped by
`ai.max_context_chars` (default 60,000). For the bundled demo app that summary
is about 3 KB.

Before anything leaves the process it passes through
[redaction](security.md#redaction): passwords, tokens, cookies, JWTs and API
keys are removed, along with any credential resolved from your configured test
accounts.

## Structured output

`structured_output` asks for JSON matching a Pydantic schema, then parses and
validates the reply here. Fenced blocks and surrounding prose are tolerated.
A reply that does not validate raises `ProviderError` — it is never coerced
into something that looks right.

## Validation of AI proposals

Every test the AI proposes is checked before it enters a plan. A proposal is
**rejected**, with the reason recorded, when it:

- uses an action outside the fixed vocabulary (there is no shell action);
- omits a required target or value;
- uses an unknown `{{placeholder}}`;
- contains a literal credential rather than a placeholder;
- is marked destructive while `security.allow_destructive_actions` is off;
- targets `login_as` at anything but a configured account;
- has no expectation, so it could never fail;
- duplicates an existing test.

Accepted proposals are marked `generated_by: ai` with `POSSIBLE` confidence,
because a model's belief about behaviour is a hypothesis until a browser
confirms it. Deterministic tests are never replaced or rewritten by the AI.

## Adding a provider

1. Subclass `AIProvider` (or `OpenAICompatibleProvider`) and implement
   `_complete`.
2. Add it to `PROVIDERS` in `webqa/providers/__init__.py`.
3. Add its defaults to `PROVIDER_BASE_URLS` and `PROVIDER_DEFAULT_MODELS`.

Nothing else changes.

## Cost control

- `temperature` defaults to `0.0` for reproducibility.
- `max_context_chars` caps every prompt.
- The analysis is cached in `.webqa/memory/analysis.json`, so the source is
  parsed once and reused.
- Token usage is reported after each AI-assisted command.
