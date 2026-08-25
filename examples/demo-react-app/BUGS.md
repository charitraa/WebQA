# Intentional bugs in the demo app

This application is deliberately broken. It exists so WebQA has a reproducible
target: every bug below is real, reachable through the UI, and observable in the
browser (network status, console error, DOM state or missing behaviour).

Do not "fix" these — WebQA's own test suite asserts that it finds them.

| ID | Area | Symptom in the browser | Where it lives |
|----|------|------------------------|----------------|
| BUG-B | Forgot password | `POST /api/auth/forgot-password` returns **500**; no success message | Client sends `{ userEmail }` (`src/api/client.ts`), server reads `body.email` (`server.mjs`) |
| BUG-C | Register validation | Mismatched and short passwords submit with no validation message | `src/pages/Register.tsx` never compares `password`/`confirm` and sets no `minLength` |
| BUG-D | Profile update | `PUT /api/profile` returns **405**; "Could not save your profile" | Client sends `PUT` (`src/api/client.ts`), server only implements `PATCH` (`server.mjs`) |
| BUG-E | Authorization | `/admin` renders for signed-out visitors and lists every user | Route has no `ProtectedRoute` (`src/App.tsx`); `GET /api/admin/users` has no auth check (`server.mjs`) |
| BUG-F | Delete button | Clicking **Delete** on a post does nothing; console shows a `ReferenceError` | `handleDelete` references undefined `selectedPost` (`src/pages/Posts.tsx`) |
| BUG-G | Console error | Dashboard throws `TypeError: Cannot read properties of undefined (reading 'theme')` | `src/pages/Dashboard.tsx` reads `user.preferences.theme` |
| BUG-H | Slow loading | Dashboard spinner stays up for ~6 seconds | `GET /api/stats` sleeps `DEMO_SLOW_STATS_MS` (`server.mjs`) |

## Working behaviour (control cases)

These must keep passing, so a regression is visible when something breaks:

- **Login** with `test@example.com` / `password123` succeeds and lands on `/dashboard`.
- **Invalid login** returns **401** and shows "Invalid email or password".
- **Protected routes** (`/dashboard`, `/profile`, `/posts`) redirect to `/login` when signed out.
- **Create post** succeeds and the new post appears in the list.
- **Reset password** with a token and an 8+ character password returns **200**.

## Test accounts

| Role | Email | Password |
|------|-------|----------|
| user | `test@example.com` | `password123` |
| admin | `admin@example.com` | `admin12345` |

These are fictional credentials for a local, in-memory demo server. Export them
for WebQA with:

```bash
export WEBQA_TEST_EMAIL=test@example.com
export WEBQA_TEST_PASSWORD=password123
export WEBQA_ADMIN_EMAIL=admin@example.com
export WEBQA_ADMIN_PASSWORD=admin12345
```

## Running

```bash
npm install
npm run api     # http://localhost:8000  (zero dependencies, plain node)
npm run dev     # http://localhost:5173  (Vite proxies /api to :8000)
```

`DEMO_SLOW_STATS_MS=0 npm run api` removes the artificial delay if you want to
isolate BUG-H from the others.

## Testing it with WebQA

```bash
webqa init && webqa scan && webqa plan
webqa test --all --headless
```

This app's `.webqa/config.yaml` sets `allow_destructive_actions: true`, which
is normally off. That is safe here because the API keeps everything in memory
and forgets it on restart — do not copy that setting to a real project.

Expect roughly `32 passed, 8 failed, 1 errored, 1 skipped`. The failures are
BUG-B through BUG-G; the error is the logout test, which cannot find the
"Sign out" control because BUG-G crashes the app and unmounts the navbar; the
skip is the password reset happy path, which needs a token delivered by email.

Two notes on interaction between the bugs:

- **BUG-H is masked by BUG-G.** The dashboard throws during render, so its
  `/api/stats` fetch never starts and the six-second delay never appears. Fix
  BUG-G first if you want to observe BUG-H.
- **BUG-G cascades.** Because the app has no error boundary, the crash unmounts
  the whole tree, including the navigation bar.
