import { it, expect } from "vitest";
import {
  total,
  reserved,
  overview,
  fits,
  lease,
  validName,
  type Host,
} from "./model";
const pool = { vcpu: 2, memory_mib: 6144, scratch_gib: 48 };
const h: Host = {
  host: "abc",
  pool,
  available: pool,
  accepting: true,
  site: {
    region: "test",
    arch: "amd64",
    pool: "test",
    zone: "local",
    trust: "private",
  },
};
it("does not advertise drained or missing resources", () => {
  expect(total([h, { ...h, accepting: false }], "vcpu")).toEqual({
    free: 2,
    pool: 4,
  });
  expect(
    total([h, { host: "xyz", accepting: false, error: "offline" }], "vcpu"),
  ).toBeNull();
  expect(
    overview.parse({ hosts: [h], cells: [], inventory_error: {}, events: [] })
      .cells,
  ).toBeNull();
});
it("checks overhead, disk and default trust", () => {
  expect(fits(h, "large")).toBe(true);
  expect(
    fits({ ...h, available: { ...pool, memory_mib: 5120 } }, "large"),
  ).toBe(false);
  expect(fits({ ...h, available: { ...pool, scratch_gib: 1 } }, "micro")).toBe(
    false,
  );
  expect(fits({ ...h, site: undefined }, "nano")).toBe(false);
});
it("keeps user input a single safe CLI label", () => {
  for (const s of [
    "foo;id",
    "a b",
    "-d",
    "bar-",
    "$(id)",
    "app\n",
    "x".repeat(33),
  ])
    expect(validName(s)).toBe(false);
  expect(validName("foo-1")).toBe(true);
});
it("does not infer deletion from the client clock", () => {
  expect(lease(2, 3000)).toBe("Due for expiry");
  expect(lease(64, 4000)).toBe("1m");
});
it("reports reservations only when every host reports", () => {
  const busy = { ...h, available: { ...pool, vcpu: 0.5 } };
  expect(reserved([h, busy], "vcpu")).toEqual({
    used: 1.5,
    pool: 4,
    share: 0.375,
  });
  // Paused hosts still hold their reservations.
  expect(reserved([{ ...busy, accepting: false }], "vcpu")?.used).toBe(1.5);
  expect(
    reserved([h, { host: "x", accepting: false, error: "offline" }], "vcpu"),
  ).toBeNull();
  expect(reserved([], "vcpu")).toBeNull();
});
