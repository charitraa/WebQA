/**
 * Demo API for WebQA.
 *
 * Zero dependencies: run it with `node server.mjs`. `createApp()` is a tiny
 * Express-shaped router so the file reads like a normal Node backend. It
 * deliberately contains the server half of the bugs documented in BUGS.md, so
 * WebQA has a reproducible target to find.
 */
import { createServer } from "node:http";

const PORT = Number(process.env.PORT || 8000);
const SLOW_STATS_MS = Number(process.env.DEMO_SLOW_STATS_MS ?? 6000);

// -- data ------------------------------------------------------------------

const users = [
  { id: 1, email: "test@example.com", password: "password123", name: "Test User", role: "user" },
  { id: 2, email: "admin@example.com", password: "admin12345", name: "Admin User", role: "admin" },
];

let posts = [
  { id: 1, title: "First post", body: "Hello from the demo API.", authorId: 1 },
  { id: 2, title: "Second post", body: "WebQA should be able to delete this.", authorId: 1 },
];
let nextPostId = 3;

const sessions = new Map();

// -- minimal Express-shaped router ----------------------------------------

function createApp() {
  const routes = [];
  const register = (method) => (path, ...handlers) => {
    const keys = [];
    const pattern = new RegExp(
      "^" +
        path.replace(/:[A-Za-z_]\w*/g, (segment) => {
          keys.push(segment.slice(1));
          return "([^/]+)";
        }) +
        "$"
    );
    routes.push({ method, path, pattern, keys, handlers });
  };
  return {
    routes,
    get: register("GET"),
    post: register("POST"),
    put: register("PUT"),
    patch: register("PATCH"),
    delete: register("DELETE"),
  };
}

const app = createApp();

// -- helpers ---------------------------------------------------------------

function send(res, status, body) {
  const payload = body === undefined ? "" : JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Content-Length": Buffer.byteLength(payload),
  });
  res.end(payload);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on("data", (chunk) => chunks.push(chunk));
    req.on("error", reject);
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new SyntaxError("invalid JSON body"));
      }
    });
  });
}

function currentUser(req) {
  const header = req.headers.authorization || "";
  const token = header.startsWith("Bearer ") ? header.slice(7) : null;
  return token ? sessions.get(token) || null : null;
}

function issueToken(user) {
  const token = `demo-${user.id}-${Math.random().toString(36).slice(2, 10)}`;
  sessions.set(token, user);
  return token;
}

function publicUser(user) {
  return { id: user.id, email: user.email, name: user.name, role: user.role };
}

/** Auth middleware. Returns the user, or answers 401 and returns null. */
function requireAuth(req, res) {
  const user = currentUser(req);
  if (!user) {
    send(res, 401, { detail: "Authentication required" });
    return null;
  }
  return user;
}

// -- authentication --------------------------------------------------------

app.post("/api/auth/login", async (req, res) => {
  const body = await readBody(req);
  if (!body.email || !body.password) {
    return send(res, 422, { detail: "Email and password are required" });
  }
  const user = users.find((u) => u.email === body.email && u.password === body.password);
  if (!user) {
    return send(res, 401, { detail: "Invalid email or password" });
  }
  return send(res, 200, { token: issueToken(user), user: publicUser(user) });
});

app.post("/api/auth/register", async (req, res) => {
  const body = await readBody(req);
  if (!body.email || !body.password) {
    return send(res, 422, { detail: "Email and password are required" });
  }
  if (users.some((u) => u.email === body.email)) {
    return send(res, 409, { detail: "That email is already registered" });
  }
  const user = {
    id: users.length + 1,
    email: body.email,
    password: body.password,
    name: body.name || "New User",
    role: "user",
  };
  users.push(user);
  return send(res, 201, { token: issueToken(user), user: publicUser(user) });
});

app.post("/api/auth/logout", async (req, res) => {
  const header = req.headers.authorization || "";
  if (header.startsWith("Bearer ")) sessions.delete(header.slice(7));
  return send(res, 200, { ok: true });
});

app.post("/api/auth/forgot-password", async (req, res) => {
  const body = await readBody(req);
  // BUG-B (server half): this reads `email`, which the client never sends,
  // then calls a string method on undefined and throws, producing a 500.
  const normalised = body.email.trim().toLowerCase();
  return send(res, 200, { ok: true, sentTo: normalised });
});

app.post("/api/auth/reset-password", async (req, res) => {
  const body = await readBody(req);
  if (!body.token) return send(res, 400, { detail: "A reset token is required" });
  if (!body.password || body.password.length < 8) {
    return send(res, 422, { detail: "Password must be at least 8 characters" });
  }
  return send(res, 200, { ok: true });
});

// -- application data ------------------------------------------------------

app.get("/api/stats", async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  // BUG-H (server half): an artificial delay keeps the UI spinner up.
  await new Promise((resolve) => setTimeout(resolve, SLOW_STATS_MS));
  return send(res, 200, { posts: posts.length, users: users.length, visitsToday: 42 });
});

app.get("/api/posts", async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  return send(res, 200, posts);
});

app.post("/api/posts", async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  const body = await readBody(req);
  if (!body.title) return send(res, 422, { detail: "A title is required" });
  const post = { id: nextPostId++, title: body.title, body: body.body || "", authorId: user.id };
  posts.push(post);
  return send(res, 201, post);
});

app.delete("/api/posts/:id", async (req, res, params) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  const id = Number(params.id);
  const before = posts.length;
  posts = posts.filter((p) => p.id !== id);
  if (posts.length === before) return send(res, 404, { detail: "Post not found" });
  return send(res, 200, { ok: true });
});

app.get("/api/profile", async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  return send(res, 200, publicUser(user));
});

// BUG-D (server half): only PATCH exists. The client sends PUT and gets 405.
app.patch("/api/profile", async (req, res) => {
  const user = requireAuth(req, res);
  if (!user) return undefined;
  const body = await readBody(req);
  if (body.name) user.name = body.name;
  if (body.email) user.email = body.email;
  return send(res, 200, publicUser(user));
});

app.get("/api/admin/users", async (req, res) => {
  // BUG-E (server half): no authentication or role check at all, so the full
  // user list is readable by anyone.
  return send(res, 200, users.map(publicUser));
});

app.get("/api/health", async (req, res) => send(res, 200, { ok: true }));

// -- dispatch --------------------------------------------------------------

const server = createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`);
  const path = url.pathname.replace(/\/+$/, "") || "/";

  if (req.method === "OPTIONS") return send(res, 204);

  const pathMatches = [];
  for (const route of app.routes) {
    const match = route.pattern.exec(path);
    if (!match) continue;
    pathMatches.push(route);
    if (route.method !== req.method) continue;

    const params = {};
    route.keys.forEach((key, index) => {
      params[key] = match[index + 1];
    });
    try {
      return await route.handlers[route.handlers.length - 1](req, res, params);
    } catch (error) {
      console.error(`${req.method} ${path} failed:`, error);
      return send(res, 500, { detail: "Internal server error" });
    }
  }

  if (pathMatches.length > 0) {
    res.setHeader("Allow", pathMatches.map((r) => r.method).join(", "));
    return send(res, 405, { detail: `${req.method} is not allowed on ${path}` });
  }
  return send(res, 404, { detail: "Not found" });
});

server.listen(PORT, () => {
  console.log(`demo API listening on http://localhost:${PORT}`);
});
