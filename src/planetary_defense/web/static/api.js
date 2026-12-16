// The only way the dashboard talks to the server: the REST API in openapi.yaml.
// Every failure becomes an ApiError carrying the contract's ErrorResponse fields.

export const BASE = "/api/v1";

export class ApiError extends Error {
  constructor(status, body, headers) {
    super(body?.message ?? `HTTP ${status}`);
    this.status = status;                       // 0 = the API could not be reached
    this.code = body?.code ?? "NETWORK";
    this.details = Array.isArray(body?.details) ? body.details : [];
    this.requestId = body?.request_id ?? headers?.get?.("X-Request-ID") ?? null;
    this.retryAfter = Number(headers?.get?.("Retry-After")) || null;
  }
  /** Field errors keyed by the form field name: "body.tags.1" -> "tags". */
  fieldErrors() {
    const out = {};
    for (const d of this.details) {
      const field = (d.field ?? "").replace(/^body\./, "").split(".")[0];
      if (field && !field.startsWith("header")) (out[field] ??= []).push(d.reason);
    }
    return out;
  }
}

/** fetch() against the API. Resolves { data, status, headers }; rejects with ApiError (or AbortError). */
export async function request(path, { method = "GET", params, body, headers = {}, signal } = {}) {
  const url = new URL(BASE + path, location.origin);
  for (const [k, v] of Object.entries(params ?? {})) {
    if (v !== undefined && v !== null && v !== "") url.searchParams.set(k, String(v));
  }
  let res;
  try {
    res = await fetch(url, {
      method, signal,
      headers: { Accept: "application/json", ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    if (err.name === "AbortError") throw err;
    throw new ApiError(0, { message: "Cannot reach the API. Is neo-api running?" });
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = null; }
  if (res.status === 401 && data?.code === "UNAUTHENTICATED" && !location.pathname.endsWith("/login.html")) {
    toLogin();  // the session expired: sign in again, then come back here
  }
  if (!res.ok) throw new ApiError(res.status, data ?? { message: `HTTP ${res.status}` }, res.headers);
  return { data, status: res.status, headers: res.headers };
}

/** The login page (ADR 0014), coming back to this page afterwards. */
export function toLogin() {
  location.assign(`/login.html?next=${encodeURIComponent(location.pathname + location.search)}`);
}

export const api = {
  logout: (opts) => request("/auth/logout", { ...opts, method: "POST" }),
  session: (opts) => request("/auth/session", opts),
  summary: (opts) => request("/summary", opts),
  objects: (params, opts) => request("/objects", { ...opts, params }),
  object: (id, opts) => request(`/objects/${encodeURIComponent(id)}`, opts),
  watchlist: (params, opts) => request("/watchlist", { ...opts, params }),
  watch: (body, idempotencyKey, opts) =>
    request("/watchlist", { ...opts, method: "POST", body, headers: { "Idempotency-Key": idempotencyKey } }),
  // Watchlist Analyst (ADR 0004): it proposes; only approve adds to the watchlist.
  proposals: (params, opts) => request("/watchlist-proposals", { ...opts, params }),
  analyze: (body, opts) => request("/watchlist-proposals/analyze", { ...opts, method: "POST", body }),
  approve: (id, body, idempotencyKey, opts) =>
    request(`/watchlist-proposals/${encodeURIComponent(id)}/approve`, { ...opts, method: "POST", body, headers: { "Idempotency-Key": idempotencyKey } }),
  reject: (id, opts) => request(`/watchlist-proposals/${encodeURIComponent(id)}/reject`, { ...opts, method: "POST" }),
  // Your MCP agents (ADR 0016).
  agents: (opts) => request("/agents", opts),
  disconnectAgent: (id, opts) => request(`/agents/${encodeURIComponent(id)}`, { ...opts, method: "DELETE" }),
  // Who has access (admins only, ADR 0014).
  users: (opts) => request("/users", opts),
  addUser: (body, opts) => request("/users", { ...opts, method: "POST", body }),
  changeUser: (id, body, opts) => request(`/users/${encodeURIComponent(id)}`, { ...opts, method: "PATCH", body }),
  removeUser: (id, opts) => request(`/users/${encodeURIComponent(id)}`, { ...opts, method: "DELETE" }),
};
