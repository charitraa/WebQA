# Frameworks

WebQA understands an application by parsing its source, so every framework it
supports is one whose conventions are written down somewhere in this codebase.
This page says exactly what is read for each, and what is not.

## Frontend

| Framework | Components | Routing | Forms & elements |
|-----------|-----------|---------|------------------|
| React | JSX / TSX | React Router `<Route>` and `createBrowserRouter` | JSX |
| Next.js | JSX / TSX | file-based, `pages/` and `app/` | JSX |
| Vue 3 | `.vue` SFCs, Options API and `<script setup>` | Vue Router | templates |
| Nuxt | `.vue` SFCs | file-based, `pages/` | templates |
| Svelte | `.svelte` components | — | templates |
| SvelteKit | `.svelte` components | file-based, `src/routes/` | templates |

## Single-file components

A `.vue` or `.svelte` file is not one language. It is a script in one region
and markup in another, and the two need different parsers.

WebQA hands each parser the **whole file with the other regions masked out**,
byte for byte:

```
<template>              ->  (spaces)
  <button>Go</button>   ->  (spaces)
</template>             ->  (spaces)
<script setup>          ->  (spaces)
const go = () => ...    ->  const go = () => ...
</script>               ->  (spaces)
```

Masking replaces every byte except the newline with a space. Offsets, lines and
columns in the masked buffer are therefore identical to the original file, and
nothing downstream needs to know it is looking at an SFC. An API call found in
a `.vue` script is reported at the line it occupies in the `.vue` file, and the
existing JavaScript analyzers work on it unchanged.

The masking is byte-wise rather than character-wise on purpose: replacing a
multi-byte character with a single space would shorten the buffer and shift
every position after it — exactly the silent off-by-N that makes a source
reference point at the wrong line.

## Directives

Both frameworks express the same three ideas differently, and WebQA normalises
them so the analyzers are written once:

| Idea | Vue | Svelte |
|------|-----|--------|
| event | `@click="save"`, `v-on:click="save"` | `on:click={save}` |
| bound value | `:href="url"`, `v-bind:href="url"` | `href={url}` |
| two-way bind | `v-model="email"` | `bind:value={email}` |

Modifiers survive the translation: `@submit.prevent` and
`on:submit|preventDefault` both record `prevent` / `preventDefault` against the
`submit` event.

### What a template scan will not claim

**An interpolated label is not a label.** `<button>{{ t('signIn') }}</button>`
renders text this scanner cannot know, so the element is recorded with **no**
label rather than one no browser would match. Tests then select it by role,
test id or handler.

**A `v-for` option list yields no options.** A `<select>` whose `<option>`s are
generated from a variable records an empty option list, not a guess.

**A handler is a name, not an expression.** `@click="save"` and
`@click="() => save()"` both record `save`; `@click="count++"` records no
handler, because there is no function to follow into the dependency graph.

## Routing

### Vue Router

`createRouter({ history, routes })` is read, including the near-universal form
where `routes` is a reference to a `const routes = [...]` declared above it.
Nested `children` inherit their parent's path and protection.

Protection comes from route `meta`:

```js
{ path: '/dashboard', component: Dashboard, meta: { requiresAuth: true } }
```

Only a literal `true` counts. `meta: { requiresAuth: someFlag }` is a value the
analyzer cannot evaluate, and it is left unprotected rather than guessed either
way.

A lazily imported component is named by its file, because that is what Vue and
Nuxt call it:

```js
{ path: '/posts', component: () => import('../views/Posts.vue') }   // -> Posts
```

Without this, most of a Vue application's routes would name no component at all.

### SvelteKit

`src/routes/**/+page.svelte` and `+layout.svelte` are addressable; `+server.ts`
endpoints, `+page.ts` loaders and ordinary components in the tree are not.

| On disk | URL |
|---------|-----|
| `src/routes/+page.svelte` | `/` |
| `src/routes/login/+page.svelte` | `/login` |
| `src/routes/posts/[id]/+page.svelte` | `/posts/:id` |
| `src/routes/blog/[...rest]/+page.svelte` | `/blog/*` |
| `src/routes/[id=integer]/+page.svelte` | `/:id` — the matcher is not part of the URL |
| `src/routes/(app)/profile/+page.svelte` | `/profile` — a group is not a segment |

Every route file is called `+page`, so the directories are what name the
component: `src/routes/posts/[id]/+page.svelte` is `PostsIdPage`.

### Nuxt

`pages/**/*.vue`, with `index.vue` at the directory root, `[id].vue` as a
dynamic segment and `[...slug].vue` as a catch-all.

### File-based routing is gated on the framework

A React Router SPA also keeps components in `src/pages/`. Treating those
filenames as URLs would invent routes the application does not serve, so
file-based routing only runs when a framework that routes by filename was
actually detected — and each framework's convention is applied only to its own
directories.

## Import aliases

The dependency graph follows imports, so an alias it cannot resolve breaks the
chain from a button to the endpoint it reaches. WebQA resolves:

- **`$lib/...`** — SvelteKit defines this itself, so it is a fact about the
  framework.
- **`compilerOptions.paths`** from `tsconfig.json` or `jsconfig.json` —
  including `@/*` → `src/*`, the usual Vite and Vue setting. Comments and
  trailing commas are tolerated, since tsconfig allows both.

An alias the project does not declare is **not** guessed. `@/` means `src/` in
most Vite starters and something else in others, and inventing a mapping would
attach a call to a file that never imported it.

## Backend

| Framework | Language | Parser | Confidence |
|-----------|----------|--------|-----------|
| FastAPI | Python | `ast` | Confirmed |
| Flask | Python | `ast` | Confirmed |
| Django / DRF | Python | `ast` | Confirmed (router-generated CRUD: Likely) |
| Express | JS / TS | tree-sitter | Confirmed |
| Go net/http, gorilla/mux, chi, gin, echo, Fiber | Go | text matching | Likely |
| Rails | Ruby | text matching | Likely (`resources`: generated, so Likely) |
| Spring MVC | Java / Kotlin | text matching | Likely |
| Laravel | PHP | text matching | Possible |

Only Python and JavaScript have a bundled parser. The rest are matched against
the shape their routers actually use, and their confidence says so: a `Likely`
endpoint is a real registration WebQA read, not a proven one, and it is
labelled that way everywhere it appears.

Adding one means adding a `_scan_*` method and an entry in `BACKEND_SCANNERS`.
Nothing else changes.

### What the text-matched scanners do not do

**Go router groups.** `v1 := r.Group("/api/v1")` puts the prefix in a variable,
so routes registered on `v1` are recorded relative to the group rather than to
the site root. Check the paths for a project that groups heavily.

**Rails `only:` and `except:`.** `resources :posts, only: [:index, :show]`
still records the full RESTful surface. The extra routes are reported as
`Likely`, and a test against one that does not exist fails loudly rather than
quietly passing.

**A multi-line registration.** Each scanner reads one statement — the line a
route is registered on — because a wider window attributes one route's
middleware or handler to its neighbours. A registration split across lines
loses its handler, not its path.

Each of these is a place the scanner reports less than the truth rather than
more, which is the direction that keeps a plan honest.

## What is detected but not yet analysed

These are recognised by `webqa scan` and reported in the framework list, but
their components and routes are not read:

- **Angular** — templates are separate `.html` files with their own binding
  syntax, and its router is a `Routes` array of decorated classes.
- **SolidJS / Preact** — JSX-shaped, so the React analyzers cover much of them
  already, but their routers are not read.
- **Remix / Gatsby** — file-based routing is applied; their loaders and data
  conventions are not.

`webqa scan --warnings` lists everything the analyzer could not determine for
your project specifically, which is a better guide than this list.
