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
| NVIDIA NIM | `nvidia` | `NVIDIA_API_KEY` | `https://integrate.api.nvidia.com/v1` | `nvidia/nemotron-3-nano-30b-a3b` |
| OpenAI | `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1` | `gpt-4o-mini` |
| Azure OpenAI | `azure` | `AZURE_OPENAI_API_KEY` | *your resource* | *your deployment* |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com/v1` | `claude-sonnet-4-5` |
| Claude Code (subscription) | `claude-code` | none — uses your login | the `claude` CLI | `sonnet` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` | `https://generativelanguage.googleapis.com/v1beta` | `gemini-2.0-flash` |
| Groq | `groq` | `GROQ_API_KEY` | `https://api.groq.com/openai/v1` | `openai/gpt-oss-20b` |
| Mistral | `mistral` | `MISTRAL_API_KEY` | `https://api.mistral.ai/v1` | `mistral-small-latest` |
| DeepSeek | `deepseek` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` | `deepseek-chat` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` |
| Together AI | `together` | `TOGETHER_API_KEY` | `https://api.together.xyz/v1` | `meta-llama/Llama-3.3-70B-Instruct-Turbo` |
| xAI (Grok) | `xai` | `XAI_API_KEY` | `https://api.x.ai/v1` | `grok-2-latest` |
| Ollama (local) | `ollama` | none | `http://localhost:11434/v1` | `llama3.1` |
| Any other gateway | `custom` | *whatever you name* | *required* | *required* |

Everything except Anthropic and Gemini speaks the OpenAI chat-completions wire
format, so they share one implementation and differ only in defaults. Adding
the next one is a subclass and two dictionary entries.

The endpoints and key variables above are part of each provider's API. The
**default models are a starting point, not a guarantee** — see
[Model ids go stale](#model-ids-go-stale). The NVIDIA, Groq and Gemini defaults
were confirmed against a live account; the others were not, so check the error
message if a first request 404s.

### Two providers that guess nothing

`azure` and `custom` have no default endpoint and no default model, and that is
deliberate. Both address a deployment **you** named, and a default would mean
sending your application's structure to a host you never chose. WebQA refuses
the request and names the missing setting instead:

```
No Azure deployment configured. Set `ai.model` to the name of the deployment
you created in the Azure portal.
```

`webqa status` reports the same thing before you run anything.

## Claude with a Pro or Max subscription, and no API key

A Claude **Pro or Max subscription is not API access**. Those are billed
separately, and a chat subscription gives you no `ANTHROPIC_API_KEY` to put in
`ai.api_key_env`.

What a subscription *does* include is the Claude Code CLI, which signs in
against the same account and has a non-interactive mode. The `claude-code`
provider drives that:

```bash
claude login          # once, if you have not already
```

```yaml
ai:
  provider: claude-code
  model: sonnet         # or haiku, or opus
```

No key, no endpoint. WebQA never sees a credential — the CLI holds the session.
`ai.model` takes the CLI's aliases so it resolves to a current model itself,
rather than a pinned id that can reach end of life. `ai.base_url` is unused
except to name the executable if it is not simply `claude`.

### What to know before choosing it

**It spends your subscription's limits, not API credits.** Those limits exist
to bound bulk automated use. Planning a suite is well within normal developer
use; putting it in a loop is not. If you do hit the limit, the CLI says so and
WebQA reports the message verbatim rather than retrying.

**It is slower.** Every call starts a process and an agent session, so expect
roughly 5 seconds before the first token against about 0.9 seconds for a fast
HTTP provider. For `webqa plan --ai`, which makes one call, that is
irrelevant. It is the wrong choice for anything chatty.

**Its tools are switched off.** Claude Code is an agent that can read and edit
files; here it is wanted only as a text generator, so `Bash`, `Read`, `Write`,
`Edit` and the rest are disabled on every invocation. A prompt that happens to
mention a path cannot cause the CLI to go and read it. What WebQA sends is
what the analyzer chose to send — capped and redacted exactly as for every
other provider.

**Check your own terms.** Whether a given volume of automated use fits your
subscription is a question about your agreement with Anthropic, not something
this tool can answer for you.

Measured from this repository, planning against the bundled demo app:

| Provider | Proposed | Accepted |
|----------|----------|----------|
| `claude-code` (`haiku`) | 8 | 8 |
| `nvidia` (`nemotron-3-nano-30b-a3b`) | 6 | 4 |

## Azure OpenAI setup

Azure serves the same JSON as OpenAI but reaches it differently: the model is a
deployment name in the URL path, the key goes in an `api-key` header, and an
`api-version` query parameter is mandatory.

```bash
export AZURE_OPENAI_API_KEY=...
```

```yaml
ai:
  provider: azure
  base_url: https://my-resource.openai.azure.com   # no /openai suffix
  model: my-gpt-4o-deployment                      # the deployment, not "gpt-4o"
  api_version: "2024-10-21"
```

`api_version` defaults to `2024-10-21` and is ignored by every other provider.
A wrong deployment name returns HTTP 404, which reads like an outage; WebQA
names the deployment in the error so it reads like the misconfiguration it is.

Azure's content filter returns HTTP 200 with no choices. That is a refusal, not
a failure, and it is reported as one.

## Groq, Mistral, DeepSeek, Together, xAI

Export the key and name the provider — the endpoint and a starting model are
already known:

```bash
export GROQ_API_KEY=gsk_...
```

```yaml
ai:
  provider: groq
```

### Reasoning models

Many current models — DeepSeek's `deepseek-reasoner`, NVIDIA's Nemotron line —
emit a long chain of thought before their answer. `structured_output` still
finds the JSON afterwards, but if `max_tokens` runs out mid-thought the reply
is cut off before any JSON is written. WebQA reports that as truncation and
names the setting, rather than as a model that ignored the instruction:

```
nvidia was cut off at 4096 tokens before returning JSON. Raise `ai.max_tokens`
in .webqa/config.yaml, or choose a model that does not reason at length.
```

The default of 16,384 is set with that in mind. A cap the model never reaches
costs nothing.

## OpenRouter

One key, many vendors. Model ids are namespaced:

```yaml
ai:
  provider: openrouter
  model: anthropic/claude-sonnet-4-5
```

WebQA sends `X-Title: WebQA`, so runs are attributable in your OpenRouter
dashboard rather than anonymous.

## NVIDIA setup

```bash
export NVIDIA_API_KEY=nvapi-...
```

```yaml
ai:
  provider: nvidia
  model: nvidia/nemotron-3-nano-30b-a3b
  temperature: 0.0
  max_tokens: 16384
  timeout: 300
```

### Model ids go stale

NVIDIA retires models on a published end-of-life date and then answers with
HTTP 410; Groq rotates its catalogue and answers 404. **A default that worked
last month may not work today.** Both errors name the model, so the fix is
usually one line of config.

List what a provider serves right now:

```bash
curl -s https://integrate.api.nvidia.com/v1/models \
  -H "Authorization: Bearer $NVIDIA_API_KEY" | jq -r '.data[].id' | sort

curl -s https://api.groq.com/openai/v1/models \
  -H "Authorization: Bearer $GROQ_API_KEY" | jq -r '.data[].id' | sort
```

Note that NVIDIA lists more models than it will actually serve you: an id that
appears in that list can still return `404 Function not found`.

### Choose the model for latency, not size

Measured from this repository against NVIDIA, on a standard account:

| Model | Time to first full reply |
|-------|--------------------------|
| `nvidia/nemotron-3-nano-30b-a3b` | ~0.9 s |
| `nvidia/nemotron-3-super-120b-a12b` | ~3 s |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | ~37 s |

Large models on shared capacity queue heavily. The nano default answers
immediately and is more than capable of proposing test cases, because the hard
work — understanding the application — was already done by the analyzer. Pick a
bigger model only if you find its proposals meaningfully better, and raise
`timeout` when you do.

If a request does time out, WebQA reports it and keeps the deterministic plan
rather than producing nothing.

## Any other OpenAI-compatible endpoint

vLLM, LM Studio, LiteLLM, a corporate proxy — use `custom`, which assumes
nothing and requires `base_url` and `model`:

```yaml
ai:
  provider: custom
  base_url: https://my-gateway.internal/v1
  model: my-model
  api_key_env: MY_GATEWAY_TOKEN    # optional: omit for a keyless local gateway
```

Prefer `custom` over pointing `openai` at a private endpoint. If you set
`provider: openai` and forget `base_url`, the request silently goes to
`api.openai.com`; `custom` has no endpoint to fall back to, so a missing one is
an error rather than a request to somewhere you did not intend.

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

For anything speaking the OpenAI wire format:

1. Subclass `OpenAICompatibleProvider` in `webqa/providers/openai.py`, setting
   `name` (and `requires_api_key = False` if it needs no key, or
   `extra_headers` if the host wants any).
2. Add it to `PROVIDERS` in `webqa/providers/__init__.py`, and to
   `ProviderName` in `webqa/config/models.py`.
3. Add its defaults to `PROVIDER_BASE_URLS`, `PROVIDER_DEFAULT_MODELS` and
   `_default_key_env`.
4. Add a row to `CATALOGUE` in `tests/unit/test_providers.py`, which asserts
   that the defaults documented above are the ones that actually resolve.

A provider with a different URL or auth shape — as Azure has — gets its own
module and overrides `_complete`. Nothing outside `webqa/providers/` changes
either way.

## Cost control

- `temperature` defaults to `0.0` for reproducibility.
- `max_context_chars` caps every prompt.
- The analysis is cached in `.webqa/memory/analysis.json`, so the source is
  parsed once and reused.
- Token usage is reported after each AI-assisted command.
