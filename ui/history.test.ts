import { it, expect } from "vitest";
import { sample } from "./history";
import { type Host } from "./model";

const pool = { vcpu: 2, memory_mib: 6144, scratch_gib: 48 };
const host: Host = {
  host: "coder",
  pool,
  available: pool,
  draining: true,
  accepting: false,
};
it("doesn't count idle drained capacity as reserved", () => {
  expect(sample([host], 1)).toEqual({ at: 1, cpu: 0, ram: 0 });
});
it("sums reservations including host overhead and rejects incomplete samples", () => {
  const active = { ...host, available: { ...pool, vcpu: 1, memory_mib: 4864 } };
  expect(sample([host, active], 2)).toEqual({ at: 2, cpu: 1, ram: 1.25 });
  expect(sample([active, { ...host, error: "unavailable" }], 2)).toBeNull();
  expect(sample([], 2)).toBeNull();
});
