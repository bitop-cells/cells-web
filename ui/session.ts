import { z } from "zod";

// Both portals prohibit dynamic code. Skip Zod's new Function capability
// probe before constructing schemas so validation never trips the CSP.
z.config({ jitless: true });

declare global {
  interface ImportMetaEnv {
    readonly VITE_CELLS_INSIGHTS?: string;
    readonly VITE_CELLS_POLICY?: string;
    readonly VITE_CELLS_LIFECYCLE?: string;
    readonly VITE_CELLS_PREVIEWS?: string;
    readonly VITE_CELLS_MEMBER?: string;
  }
  interface ImportMeta {
    readonly env: ImportMetaEnv;
  }
}

export const remoteFleet =
  typeof location !== "undefined" && location.pathname === "/admin";
let csrf = "";
let token = "";
let notifications: BroadcastChannel | undefined;
let fleetTimer: number | undefined;
const fleetSession = z.object({
  csrf: z.string().regex(/^[a-f0-9]{64}$/),
  fleet_role: z.enum(["operator", "admin"]),
  expires_in: z.number().int().min(1).max(1800),
});
function scheduleFleetExpiry(seconds: number) {
  if (fleetTimer !== undefined) window.clearTimeout(fleetTimer);
  expires = Date.now() + seconds * 1000;
  fleetTimer = window.setTimeout(() => lock("expired"), seconds * 1000);
}
export async function beginFleet(signal: AbortSignal) {
  const r = await portalRequest("session", signal);
  if (!r.ok && ![401, 403].includes(r.status))
    throw new Error("Cannot check session");
  const s = r.ok ? fleetSession.safeParse(await r.json()) : null;
  if (!s?.success) {
    lock("expired");
    throw new Error("Sign in required");
  }
  csrf = s.data.csrf;
  scheduleFleetExpiry(s.data.expires_in);
  notifications = new BroadcastChannel("cells-session");
  notifications.onmessage = () => lock();
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) lock();
  });
}
export async function renewFleetSession(): Promise<{
  ok: boolean;
  expiresIn?: number;
  error?: string;
}> {
  if (!remoteFleet || !csrf)
    return { ok: false, error: "Active portal session required." };
  try {
    const r = await portalRequest({ renew: csrf });
    if (r.status === 401 || r.status === 403) {
      lock("expired");
      return { ok: false, error: "Session expired. Please sign in again." };
    }
    if (!r.ok) return { ok: false, error: `Renewal failed (${r.status}).` };
    const parsed = fleetSession.safeParse(await r.json());
    if (!parsed.success) return { ok: false, error: "Invalid renewal reply." };
    csrf = parsed.data.csrf;
    scheduleFleetExpiry(parsed.data.expires_in);
    return { ok: true, expiresIn: parsed.data.expires_in };
  } catch {
    return { ok: false, error: "Network unavailable while renewing session." };
  }
}
let expires = 0;
export const minutesLeft = () =>
  Math.max(0, Math.ceil((expires - Date.now()) / 60000));
const pairing = z.object({
  token: z.string().regex(/^[0-9a-f]{32}$/),
  expires_in: z.number().int().positive().max(1800),
});

export async function api(path: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers);
  if (remoteFleet) {
    if (!csrf) throw new Error("Missing session");
    headers.set("X-Cells-CSRF", csrf);
    const r = await fetch("/api/admin/" + path, {
      ...options,
      headers,
      redirect: "error",
      credentials: "same-origin",
      cache: "no-store",
    });
    if ((r.status === 401 || r.status === 403) && path !== "actions")
      lock("expired");
    return r;
  }
  headers.set("X-Cells-Console", "1");
  if (token) headers.set("Authorization", "Bearer " + token);
  const response = await fetch("/api/" + path, {
    ...options,
    headers,
    redirect: "error",
    credentials: "omit",
    cache: "no-store",
  });
  if (response.status === 401 && token && path !== "actions") lock();
  return response;
}
export function lock(reason?: "expired") {
  token = "";
  if (remoteFleet) {
    csrf = "";
    document.getElementById("root")?.replaceChildren();
    location.replace(reason === "expired" ? "/work?error=expired" : "/work");
    return;
  }
  location.reload();
}
export async function connect(code: string) {
  const response = await api("session", {
    method: "POST",
    headers: { Authorization: "Pair " + code },
  });
  if (!response.ok) throw new Error("Pairing failed");
  const session = pairing.parse(await response.json());
  token = session.token;
  expires = Date.now() + session.expires_in * 1000;
  window.setTimeout(lock, session.expires_in * 1000);
}
export async function signOut() {
  if (remoteFleet) {
    try {
      const r = await portalRequest({ logout: csrf });
      if (!r.ok && r.status !== 401) throw new Error();
      notifications?.postMessage("signed-out");
      lock();
    } catch {
      window.alert(
        "Sign-out wasn’t confirmed. Your session may still be active. Try signing out again.",
      );
    }
    return;
  }
  try {
    await api("session", { method: "DELETE" });
  } finally {
    lock();
  }
}

export type AccessCommand =
  | { action: "connect_files" | "resume" | "close" }
  | { action: "connect_terminal"; rows: number; cols: number }
  | { action: "read"; cursor: number }
  | { action: "input"; sequence: number; data: string }
  | { action: "resize"; sequence: number; rows: number; cols: number }
  | { action: "entries" | "file"; path: string };

export const lifecycleTarget = z.strictObject({
  approval_id: z.string().regex(/^[a-f0-9]{32}$/),
  cell_id: z.string().regex(/^c-[a-f0-9]{32}$/),
  generation: z.int().positive(),
  action: z.enum(["stop", "start", "delete"]),
});
const lifecycleRequest = z.strictObject({
  csrf: z.string().min(1),
  lifecycle: z.union([
    z.literal(true),
    z.strictObject({ op: z.literal("confirm"), ...lifecycleTarget.shape }),
  ]),
});

// The personal portal uses its own same-origin, HttpOnly session. Never
// forward the local console's pairing token or accept a caller-provided URL.
export function portalRequest(
  request:
    | "session"
    | {
        csrf: string;
        workspace: true;
        previews?: true | { preview_id: string };
        access?:
          true | (AccessCommand & { access_id: string; attachment: string });
      }
    | { csrf: string; streams: true }
    | { csrf: string; insights: string }
    | z.infer<typeof lifecycleRequest>
    | { csrf: string; task?: string; before?: string }
    | { renew: string }
    | { logout: string },
  signal?: AbortSignal,
) {
  const timeout = AbortSignal.timeout(20000);
  const options: RequestInit = {
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  };
  if (request === "session") return fetch("/api/session", options);
  if ("renew" in request) {
    return fetch("/api/session/renew", {
      ...options,
      method: "POST",
      headers: { "X-Cells-CSRF": request.renew },
    });
  }
  if ("lifecycle" in request) {
    if (import.meta.env.VITE_CELLS_LIFECYCLE !== "1")
      throw new Error("Cell actions disabled");
    const parsed = lifecycleRequest.safeParse(request);
    if (!parsed.success) throw new Error("Invalid Cell action request");
    options.headers = {
      "X-Cells-CSRF": parsed.data.csrf,
      "X-Cells-View": "lifecycle",
    };
    if (parsed.data.lifecycle !== true) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(parsed.data.lifecycle);
    }
    return fetch("/api/workspace", options);
  }
  if ("logout" in request) {
    return fetch("/auth/logout", {
      ...options,
      method: "POST",
      headers: { "X-Cells-CSRF": request.logout },
    });
  }
  // A new login in another tab must not switch the account under this page.
  options.headers = { "X-Cells-CSRF": request.csrf };
  if ("insights" in request) {
    if (
      import.meta.env.VITE_CELLS_INSIGHTS !== "1" ||
      "workspace" in request ||
      "streams" in request ||
      typeof request.insights !== "string" ||
      !/^c-[a-f0-9]{32}$/.test(request.insights)
    )
      throw new Error("Invalid Cell activity request");
    options.headers["X-Cells-View"] = "insights";
    options.headers["X-Cells-Cell"] = request.insights;
    return fetch("/api/workspace", options);
  }
  if ("workspace" in request || "streams" in request) {
    if ("streams" in request) options.headers["X-Cells-View"] = "streams";
    if (
      import.meta.env.VITE_CELLS_PREVIEWS === "1" &&
      "workspace" in request &&
      request.previews
    ) {
      options.headers["X-Cells-View"] = "previews";
      if (request.previews !== true) {
        const { preview_id } = request.previews;
        if (
          typeof preview_id !== "string" ||
          !/^[a-f0-9]{32}$/.test(preview_id)
        )
          throw new Error("Invalid preview ID");
        options.method = "POST";
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify({ preview_id });
      }
    }
    if (
      import.meta.env.VITE_CELLS_MEMBER === "1" &&
      "workspace" in request &&
      request.access
    ) {
      if (request.previews) throw new Error("Ambiguous workspace request");
      options.headers["X-Cells-View"] = "access";
      if (request.access !== true) {
        const { attachment, access_id } = request.access;
        if (
          ![access_id, attachment].every(
            (k) => typeof k === "string" && /^[a-f0-9]{32}$/.test(k),
          ) ||
          attachment === access_id
        )
          throw new Error("Invalid access identifiers");
        options.method = "POST";
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(request.access);
        if (new TextEncoder().encode(options.body).length > 8192)
          throw new Error("Request too large");
      }
    }
    return fetch("/api/workspace", options);
  }
  if (request.before !== undefined) {
    if (!/^[a-f0-9]{32}$/.test(request.before))
      throw new Error("Invalid history cursor");
    return fetch("/api/tasks/before/" + request.before, options);
  }
  if (request.task === undefined) return fetch("/api/tasks", options);
  if (!/^[a-f0-9]{32}$/.test(request.task)) {
    throw new Error("Invalid task ID");
  }
  return fetch("/api/tasks/" + request.task, options);
}

export type CloudResult<T = unknown> =
  | { ok: true; status: number; data: T }
  | { ok: false; status: number; error: string };

function idempotencyKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** Authenticated Admin Cloud Platform API helper (never forces logout on 404/503). */
export async function adminCloudRequest<T = Record<string, unknown>>(
  path: string,
  options: {
    method?: "GET" | "POST" | "PATCH" | "DELETE";
    body?: unknown;
    signal?: AbortSignal;
  } = {},
): Promise<CloudResult<T>> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {};
  const url = remoteFleet ? "/api/admin/cloud/" + path : "/api/cloud/" + path;
  if (remoteFleet) {
    if (!csrf) return { ok: false, status: 401, error: "Session unavailable" };
    headers["X-Cells-CSRF"] = csrf;
  } else {
    headers["X-Cells-Console"] = "1";
    if (token) headers["Authorization"] = "Bearer " + token;
  }
  if (method !== "GET" && !path.endsWith("/resolve")) {
    headers["Idempotency-Key"] = idempotencyKey();
  }
  let body: string | undefined;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  try {
    const r = await fetch(url, {
      method,
      headers,
      body,
      credentials: remoteFleet ? "same-origin" : "omit",
      redirect: "error",
      cache: "no-store",
      signal: options.signal,
    });
    const text = await r.text();
    let parsed: unknown = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = null;
      }
    }
    if (!r.ok) {
      const msg =
        parsed &&
        typeof parsed === "object" &&
        "error" in parsed &&
        typeof (parsed as { error: unknown }).error === "string"
          ? (parsed as { error: string }).error
          : r.status === 404 || r.status === 503
            ? "Endpoint not enabled on this controller build"
            : `Request failed (${r.status})`;
      return { ok: false, status: r.status, error: msg };
    }
    return { ok: true, status: r.status, data: parsed as T };
  } catch {
    return { ok: false, status: 0, error: "Network unavailable" };
  }
}

/** Authenticated Member Workspace Cloud API helper (same-origin CSRF-bound). */
export async function workspaceCloudRequest<T = Record<string, unknown>>(
  csrfToken: string,
  path: string,
  options: {
    method?: "GET" | "POST" | "PATCH" | "DELETE";
    body?: unknown;
    signal?: AbortSignal;
  } = {},
): Promise<CloudResult<T>> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { "X-Cells-CSRF": csrfToken };
  if (method !== "GET" && !path.endsWith("/resolve")) {
    headers["Idempotency-Key"] = idempotencyKey();
  }
  let body: string | undefined;
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  try {
    const r = await fetch("/api/workspace/cloud/" + path, {
      method,
      headers,
      body,
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
      signal: options.signal,
    });
    const text = await r.text();
    let parsed: unknown = null;
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = null;
      }
    }
    if (!r.ok) {
      const msg =
        parsed &&
        typeof parsed === "object" &&
        "error" in parsed &&
        typeof (parsed as { error: unknown }).error === "string"
          ? (parsed as { error: string }).error
          : r.status === 404 || r.status === 503
            ? "Feature not enabled on this controller build"
            : `Request failed (${r.status})`;
      return { ok: false, status: r.status, error: msg };
    }
    return { ok: true, status: r.status, data: parsed as T };
  } catch {
    return { ok: false, status: 0, error: "Network unavailable" };
  }
}
