const BASE_URL = "/api";

export class ApiError extends Error {
  status: number;
  payload: unknown;

  constructor(status: number, message: string, payload: unknown) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}

function authHeaders(): Record<string, string> {
  const token = localStorage.getItem("authToken");
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`${BASE_URL}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...authHeaders(),
      ...(options.headers || {}),
    },
  });

  const text = await response.text();
  const payload = text ? JSON.parse(text) : null;

  if (!response.ok) {
    throw new ApiError(response.status, payload?.detail || response.statusText, payload);
  }
  return payload as T;
}

export function login(email: string, password: string) {
  return request<{ token: string; user: User }>("/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export function register(email: string, password: string, name: string) {
  return request<{ token: string; user: User }>("/auth/register", {
    method: "POST",
    body: JSON.stringify({ email, password, name }),
  });
}

export function logout() {
  return request<{ ok: boolean }>("/auth/logout", { method: "POST" });
}

// BUG-B: the backend contract is `{ email }`, but this sends `{ userEmail }`.
// The server dereferences the missing field and returns HTTP 500.
export function requestPasswordReset(email: string) {
  return request<{ ok: boolean }>("/auth/forgot-password", {
    method: "POST",
    body: JSON.stringify({ userEmail: email }),
  });
}

export function resetPassword(token: string, password: string) {
  return request<{ ok: boolean }>("/auth/reset-password", {
    method: "POST",
    body: JSON.stringify({ token, password }),
  });
}

export function getStats() {
  return request<Stats>("/stats");
}

export function listPosts() {
  return request<Post[]>("/posts");
}

export function createPost(title: string, body: string) {
  return request<Post>("/posts", {
    method: "POST",
    body: JSON.stringify({ title, body }),
  });
}

export function deletePost(id: number) {
  return request<{ ok: boolean }>(`/posts/${id}`, { method: "DELETE" });
}

export function getProfile() {
  return request<User>("/profile");
}

// BUG-D: the backend only implements PATCH /api/profile. This sends PUT,
// which the server rejects with HTTP 405.
export function updateProfile(name: string, email: string) {
  return request<User>("/profile", {
    method: "PUT",
    body: JSON.stringify({ name, email }),
  });
}

export function listAdminUsers() {
  return request<User[]>("/admin/users");
}

export interface User {
  id: number;
  email: string;
  name: string;
  role: string;
}

export interface Post {
  id: number;
  title: string;
  body: string;
  authorId: number;
}

export interface Stats {
  posts: number;
  users: number;
  visitsToday: number;
}
