import { it, expect, vi, afterEach } from "vitest";
import { account } from "./model";
import { pagesFor } from "./navigation";
import {
  listing,
  mayViewServices,
  route,
  snapshot,
  fetchServices,
  Unsupported,
  AccessDenied,
  staleAfter,
} from "./services";

const id = (digit: string) => "c-" + digit.repeat(32);
const service = {
  cell_id: id("1"),
  host: "worker-a",
  port: 8080,
  expires_at: 1060,
  access: "unused",
};
const reply = { observed_at: 1000, services: [service] };
const signal = new AbortController().signal;
afterEach(() => vi.unstubAllGlobals());

it("shows services only to a local manager or portal administrator", () => {
  const manager = {
    role: "manager",
    principal: "alice",
    kind: "user",
    max_cells: 1,
  };
  const allowed = (v: unknown) => mayViewServices(account.parse(v));
  expect(allowed(manager)).toBe(true);
  expect(allowed({ ...manager, fleet_role: "admin" })).toBe(true);
  expect(allowed({ ...manager, fleet_role: "operator" })).toBe(false);
  expect(allowed({ role: "viewer", principal: "fleet" })).toBe(false);
  expect(pagesFor(false).map((p) => p[0])).not.toContain("services");
  expect(pagesFor(true).map((p) => p[0])).toContain("services");
});

it("guards deep links and has no detail view", () => {
  expect(route("services", false)).toBe("overview");
  expect(route("services/" + id("1"), false)).toBe("overview");
  expect(route("services", true)).toBe("services");
  expect(route("services/anything", true)).toBe("services");
  for (const path of ["", "cells/" + id("1"), "hosts/services", "activity"])
    for (const allowed of [true, false])
      expect(route(path, allowed)).toBe(path);
});

it("accepts only the exact response", () => {
  expect(listing.parse(reply)).toEqual(reply);
  expect(listing.parse({ observed_at: 1, services: [] }).services).toEqual([]);
  const bad = (change: object) =>
    listing.safeParse({ ...reply, services: [{ ...service, ...change }] })
      .success;
  for (const change of [
    { cell_id: "c-" + "A".repeat(32) },
    { cell_id: "demo" },
    { host: "" },
    { host: "a/b" },
    { host: "a b" },
    { host: "Worker" },
    { host: "worker.example" },
    { host: "w".repeat(33) },
    { port: 80 },
    { port: "8080" },
    { expires_at: 1060.5 },
    { expires_at: "1060" },
    { expires_at: -1 },
    { expires_at: 1000 },
    { expires_at: 253402300800 },
    { access: "open" },
    { access: null },
    { url: "http://worker-a:8080/" },
    { owner: "alice" },
    { task: "0".repeat(32) },
  ])
    expect(bad(change), JSON.stringify(change)).toBe(false);
  expect(listing.safeParse({ ...reply, observed_at: 1000.5 }).success).toBe(
    false,
  );
  expect(listing.safeParse({ ...reply, live: true }).success).toBe(false);
  expect(listing.safeParse({ services: [service] }).success).toBe(false);
  expect(listing.safeParse({ observed_at: 1000, services: null }).success).toBe(
    false,
  );
  expect(
    listing.safeParse({ ...reply, services: [service, service] }).success,
  ).toBe(false);
  expect(listing.safeParse([service]).success).toBe(false);
});

it("drops expired rows by the controller clock, not the workstation's", () => {
  const data = listing.parse({
    observed_at: 1000,
    services: [
      { ...service, cell_id: id("2"), expires_at: 1090, access: "consumed" },
      service,
    ],
  });
  // The workstation clock is years ahead of the controller.
  const received = 9e12;
  const fresh = snapshot(data, received, false, received + 1000)!;
  expect(fresh.fresh).toBe(true);
  expect(fresh.rows.map((r) => [r.cell_id, r.access])).toEqual([
    [id("1"), "unused"],
    [id("2"), "consumed"],
  ]);
  expect(fresh.clock).toBe(1001);
  const later = snapshot(data, received, false, received + 60000)!;
  expect(later.rows.map((r) => r.cell_id)).toEqual([id("2")]);
  expect(snapshot(data, received, false, received + 90000)!.rows).toEqual([]);
  expect(snapshot(data, received, false, received - 5000)!.fresh).toBe(false);
  expect(snapshot(undefined, 0, false, 1)).toBeNull();
});

it("hides access after a failed or missed refresh", () => {
  const data = listing.parse(reply);
  const hidden = (failed: boolean, elapsed: number) =>
    snapshot(data, 5000, failed, 5000 + elapsed)!;
  expect(hidden(false, staleAfter).rows[0].access).toBe("unused");
  const missed = hidden(false, staleAfter + 1);
  expect(missed.fresh).toBe(false);
  expect(missed.rows).toHaveLength(1);
  expect(missed.rows[0].access).toBeNull();
  const failed = hidden(true, 0);
  expect(failed.fresh).toBe(false);
  expect(failed.rows[0].access).toBeNull();
});

it("only reads the services path and fails closed", async () => {
  const respond = (status: number, body: unknown = reply) => {
    const fetch = vi.fn(async () => Response.json(body, { status }));
    vi.stubGlobal("fetch", fetch);
    return fetch;
  };
  const fetch = respond(200);
  await expect(fetchServices(signal)).resolves.toEqual(reply);
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, options] = fetch.mock.calls[0] as unknown as [
    string,
    RequestInit,
  ];
  expect(url).toBe("/api/services");
  expect(options.method).toBeUndefined();
  expect(options.body).toBeUndefined();
  for (const status of [404, 405, 501]) {
    respond(status);
    await expect(fetchServices(signal)).rejects.toBeInstanceOf(Unsupported);
  }
  for (const status of [401, 403]) {
    respond(status);
    await expect(fetchServices(signal)).rejects.toBeInstanceOf(AccessDenied);
  }
  for (const status of [500, 502]) {
    respond(status);
    const error = await fetchServices(signal).catch((e) => e);
    expect(error).toBeInstanceOf(Error);
    expect(error).not.toBeInstanceOf(Unsupported);
  }
  respond(200, { ...reply, services: [{ ...service, port: 22 }] });
  await expect(fetchServices(signal)).rejects.toThrow();
  respond(200, "<html>");
  await expect(fetchServices(signal)).rejects.toThrow();
});
