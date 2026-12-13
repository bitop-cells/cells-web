import { z } from "zod";

let token = "";
let expires = 0;
export const minutesLeft = () =>
  Math.max(0, Math.ceil((expires - Date.now()) / 60000));
const pairing = z.object({
  token: z.string().regex(/^[0-9a-f]{32}$/),
  expires_in: z.number().int().positive().max(1800),
});

export async function api(path: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers);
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
export function lock() {
  token = "";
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
  try {
    await api("session", { method: "DELETE" });
  } finally {
    lock();
  }
}
