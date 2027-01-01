# Architecture

WebQA separates four concerns that are usually tangled together in "AI browser
agent" tools:

| Concern | Owner | Never does |
|---------|-------|-----------|
| Understanding source | `webqa/analyzer/` | Touch a browser |
| Driving the browser | `webqa/browser/` | Make decisions |
| Reasoning | `webqa/agent/`, `webqa/providers/` | Execute anything directly |
| Deciding pass/fail | `webqa/tests/` | Ask a model for permission |

Keeping these apart is what makes results reproducible: the same analysis and
the same test plan produce the same browser actions whether or not an AI
provider is configured.

## Module layout

```
webqa/
├── cli/            Typer commands; presentation only
│   ├── main.py         entry point and command registration
│   ├── context.py      shared config/analysis loading
│   └── commands/       one module per command
├── analyzer/       source understanding (no browser, no AI)
│   ├── context.py      one filesystem walk, one parse per file
│   ├── tsparse.py      tree-sitter facade for JS/TS/JSX
│   ├── sfc.py          .vue / .svelte block splitting, positions preserved
│   ├── markup.py       Vue and Svelte template scanner
│   ├── templates.py    components, forms and elements inside SFCs
│   ├── framework.py    stack detection from manifests
│   ├── routes.py       React Router, Vue Router + file-based routing
│   ├── components.py   components, hooks, props, handlers
│   ├── forms.py        forms, fields, labels, validation
│   ├── elements.py     buttons and links
│   ├── api.py          fetch / axios / custom clients
│   ├── backend.py      FastAPI, Flask, Django, Express, Laravel
│   ├── auth.py         authentication flow correlation
│   ├── workflows.py    candidate user journeys
│   ├── dependencies.py the UI → handler → API → endpoint graph
│   ├── models.py       typed analysis results
│   └── project.py      scan orchestration
├── browser/        the hands: one browser call per action
│   ├── manager.py      process, context, page and per-test trace chunks
│   ├── selenium_manager.py  the same contract, on an installed browser
│   ├── selenium_page.py     Selenium behind the page interface used here
│   ├── bidi.py         network and console events for the Selenium engine
│   ├── actions.py      the complete action vocabulary; nothing executes code
│   ├── dom.py          compact page inventory and selector resolution
│   ├── network.py      request/response capture, redacted at capture time
│   ├── console.py      console messages and uncaught exceptions
│   ├── storage.py      web storage keys and cookie names, values redacted
│   ├── screenshots.py  PNG capture and the retention policy
│   └── observer.py     assembles one Observation from all of the above
├── tests/          the judge: plans, execution and verdicts
│   ├── models.py       test cases, steps, expectations
│   ├── generator.py    deterministic test generation from an analysis
│   ├── data.py         seeded test data; placeholders resolved at run time
│   ├── executor.py     runs a plan, decides outcomes, stores evidence
│   ├── assertions.py   expectation checks against an Observation
│   ├── regression.py   baselines and verdicts against recorded history
│   └── results.py      typed results and run summaries
├── debugger/       why a failure happened
│   ├── evidence.py     failure bundles: manifest, DOM, console, network, trace
│   ├── error_analyzer.py  observations, structured as signals
│   ├── source_mapper.py   browser locations -> project files
│   ├── sourcemaps.py      minimal source-map reader
│   ├── root_cause.py      the rules, and the confidence each earns
│   └── models.py          signals, causes, confidence
├── reports/        the durable output
│   ├── models.py       bug reports, severity, fingerprints
│   ├── bugs.py         building and grouping bugs from a run
│   └── markdown.py · html.py · json.py   renderers
├── storage/        history, in SQLite
│   ├── database.py     engine, sessions, schema version
│   ├── models.py       runs, results, bugs, sightings
│   ├── history.py      the facade everything else uses
│   └── repositories/   the only code that talks to the database
├── agent/          planning, staged AI context, and fixes
│   ├── planner.py      AI-proposed tests, validated before they enter a plan
│   ├── context.py      staged context: planning, execution, debugging
│   └── fixer.py        anchored edits, validation, backups, revert
├── providers/      interchangeable AI providers
│   ├── base.py         the two-method interface; redaction and capping
│   ├── openai.py       the OpenAI wire format and everyone who copied it
│   ├── azure.py        Azure OpenAI: deployment in the path, api-key header
│   └── anthropic.py · gemini.py   the two that speak their own format
├── config/         typed configuration and YAML loading
└── util/           console, logging, paths, git, redaction
```

Nothing is stubbed with a fake implementation: a capability either works or is
absent from the CLI.

## The execution pipeline

```mermaid
flowchart LR
    P[plan] --> S[select + partition]
    S -->|skipped, with reason| R[results]
    S --> E[ActionExecutor]
    E --> B[Playwright]
    B --> O[Observer]
    O --> A[assertions]
    A --> V{verdict}
    V -->|passed| R
    V -->|failed / errored| EV[evidence bundle]
    EV --> R
```

The one-way street matters: the browser layer produces an `Observation`, the
assertion layer judges it, and neither asks a model for permission. An
observation carries only what the browser reported, so "not observed" and
"observed as empty" stay distinguishable — they lead to different verdicts.

Evidence is written after the verdict, because retention depends on it. The
final screenshot is nonetheless *captured* before the verdict exists: the page
is gone by the time expectations have been judged, so a screenshot is taken
every time and deleted afterwards when the test passed.

## From failure to memory

```mermaid
flowchart LR
    F[failed result] --> S[signals]
    S --> R[root-cause rules]
    A[ProjectAnalysis<br/>+ dependency graph] --> R
    R --> C[cause + confidence]
    C --> EV[evidence bundle]
    C --> B[bug report]
    B --> DB[(history)]
    B --> RP[markdown · html · json]
    DB --> CH[what changed since last run]
```

Each arrow narrows what is claimed. A signal is an observation; a cause is a
claim with a confidence attached; a bug is that claim made durable, grouped by
fingerprint so one defect stays one defect across tests and across runs. The
database stores where evidence lives, never a second copy of it.

## The scan pipeline

```mermaid
flowchart LR
    W[walk_source_files] --> P[parse once per file]
    P --> F[framework]
    P --> R[routes]
    P --> C[components]
    P --> FO[forms]
    P --> E[elements]
    P --> A[api calls]
    P --> B[backend endpoints]
    R & C & FO & A --> CO[correlate]
    CO --> AU[auth flows]
    CO --> G[dependency graph]
    CO --> WF[workflows]
    AU & G & WF --> PA[ProjectAnalysis]
    PA --> J[.webqa/memory/analysis.json]
```

Every file is walked once and parsed once. Analyzers share the resulting
`SourceIndex` through an `AnalysisContext`, which is also where each analyzer
records what it *could not* determine — those become `warnings` on the
analysis rather than silent gaps.

## Confidence is a first-class value

`Confidence` (`confirmed` / `likely` / `possible` / `unknown`) appears
throughout the analysis models, because much of static analysis is inference.

- A `<Route path="/login">` in source is **confirmed**.
- A DRF router's generated `DELETE /posts/:pk` is **likely** — the router
  really does generate it, but no one wrote that line.
- A Laravel route matched with a regex is **possible** — no PHP parser ran.
- A URL built at runtime is **unknown** — the expression is recorded verbatim
  and never presented as a path.

Downstream consumers must respect these labels. A bug report may not claim a
root cause the evidence does not support.

## The dependency graph

Nodes are routes, components, forms, elements, handlers, API calls and
endpoints. Edges are `renders`, `routes_to`, `handles`, `submits`, `calls` and
`serves`.

Two hops are more than simple name matching:

**Cross-file calls.** An intra-project call graph is built from the parsed
trees, and relative imports are resolved to real files. That is how
`handleDelete()` reaches `deletePost()` in another module.

**Callback props.** `<PostCard onDelete={handleDelete} />` binds a child's prop
to the parent's handler. Without this hop, a button in a presentational
component is a dead end.

The graph is also how failure investigation works in reverse: from a failed
request, walk `serves` and `calls` edges backwards to reach the component and
handler responsible.

## Extension points

**A new frontend framework:** add an analyzer class with an `analyze()` method
and call it from `ProjectScanner.scan()`. Reuse `tsparse` for anything
JS-shaped.

**A new backend framework:** add a `_scan_*` method to `BackendAnalyzer` and
one entry in `BACKEND_SCANNERS`, keyed by file suffix. Set a `Confidence` that
matches how the detection actually works.

**A new AI provider:** implement the provider interface. No other module knows
which provider is in use.
