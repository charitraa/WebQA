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
│   ├── framework.py    stack detection from manifests
│   ├── routes.py       React Router + file-based routing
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
├── config/         typed configuration and YAML loading
└── util/           console, logging, paths, git, redaction
```

Modules planned for later phases (`agent/`, `browser/`, `tests/`, `debugger/`,
`reports/`, `providers/`, `storage/`) exist as packages but are empty until
their phase lands.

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
