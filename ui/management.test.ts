import { it, expect, vi } from "vitest";
import { account, overview } from "./model";
import { actionsFor, current, type Action } from "./management";
import { pendingRequests, rejection } from "./requests";

const id = "c-" + "1".repeat(32);
const owner = {
  host: "local",
  accepting: true,
  draining: false,
  available: { vcpu: 1, memory_mib: 1280, scratch_gib: 4 },
  site: {
    trust: "private",
    arch: "amd64",
    region: "home",
    zone: "local",
    pool: "test",
  },
};
const cell = {
  id,
  name: "demo",
  generation: 0,
  state: "stopped",
  host: "local",
};
const fleet = overview.parse({
  hosts: [owner],
  cells: [cell],
  events: [],
  inventory_error: null,
});

it("accepts a known viewer or bounded human manager only", () => {
  for (const role of ["runner", "operator", "other"])
    expect(account.safeParse({ role, principal: "alice" }).success).toBe(false);
  const user = {
    role: "manager",
    principal: "alice",
    kind: "user",
    max_cells: 1,
  };
  expect(account.safeParse(user).success).toBe(true);
  expect(account.safeParse({ ...user, kind: "service" }).success).toBe(false);
  expect(account.safeParse({ ...user, max_cells: 0 }).success).toBe(false);
  expect(
    account.safeParse({ role: "viewer", principal: "fleet" }).success,
  ).toBe(true);
});

it("rechecks state and generation even at zero", () => {
  expect(actionsFor(fleet, "cells", id).map((a) => a.verb)).toEqual([
    "start",
    "delete",
  ]);
  const deletion: Action = { verb: "delete", id, generation: 0 };
  expect(current(deletion, fleet)).toBe(true);
  expect(
    current(deletion, { ...fleet, cells: [{ ...cell, generation: 1 }] }),
  ).toBe(false);
  expect(
    actionsFor(
      { ...fleet, cells: [{ ...cell, generation: undefined }] },
      "cells",
      id,
    ),
  ).toEqual([]);
  const running = { ...fleet, cells: [{ ...cell, state: "running" }] };
  expect(actionsFor(running, "cells", id).map((a) => a.verb)).toEqual(["stop"]);
  expect(current(deletion, running)).toBe(false);
  expect(
    current(
      { verb: "start", id, generation: 0 },
      { ...fleet, hosts: [{ ...owner, accepting: false }] },
    ),
  ).toBe(false);
});

it("checks only the selected host for admission and never assumes missing Cells are gone", () => {
  const partial = {
    ...fleet,
    cells: null,
    hosts: [owner, { host: "down", accepting: false, error: "offline" }],
  };
  expect(actionsFor(partial, "hosts", "local")).toEqual([
    { verb: "drain", host: "local" },
  ]);
  expect(actionsFor(partial, "hosts", "down")).toEqual([]);
  expect(actionsFor(partial, "cells", id)).toEqual([]);
  expect(current({ verb: "resume", host: "local" }, partial)).toBe(false);
});
it("invalidates a create review on collision, incomplete inventory or loss of fit", () => {
  const create: Action = {
    verb: "create",
    name: "new",
    image: "ubuntu",
    class: "micro",
    network: "none",
    ttl: 300,
    start: false,
  };
  expect(current(create, fleet)).toBe(true);
  expect(current({ ...create, name: cell.name }, fleet)).toBe(false);
  expect(current(create, { ...fleet, cells: null })).toBe(false);
  expect(
    current(create, { ...fleet, hosts: [{ ...owner, accepting: false }] }),
  ).toBe(false);
});
it("keeps a newer pending request and only settles known rejections", () => {
  const entries = new Map<string, string>();
  vi.stubGlobal("localStorage", {
    get length() {
      return entries.size;
    },
    key: (index: number) => [...entries.keys()][index],
    setItem: (k: string, v: string) => entries.set(k, v),
    removeItem: (k: string) => entries.delete(k),
  });
  try {
    const old = pendingRequests("alice"),
      active = pendingRequests("alice");
    const oldId = "0".repeat(32),
      newId = "a".repeat(32);
    active.add(newId);
    old.add(oldId);
    old.remove(oldId);
    expect(active.next()?.key).toBe(newId);
    expect(pendingRequests("alice").next()?.key).toBe(newId);
    expect(pendingRequests("bob").next()).toBeNull();
    active.remove(newId);
    expect(active.next()).toBeNull();
    for (const status of [409, 500, 502, 503, 504])
      expect(rejection[status]).toBeUndefined();
    for (const status of [412, 423, 424, 429, 507])
      expect(rejection[status]).toBeTruthy();
  } finally {
    vi.unstubAllGlobals();
  }
});
