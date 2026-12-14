import { api } from "./session";
import { z } from "zod";
const num = z.number().nonnegative();
const capacity = z.object({ vcpu: num, memory_mib: num, scratch_gib: num });
const hardware = z.object({
  online_cpus: z.number().int().positive(),
  memory_mib: z.number().int().positive(),
  nvme_bytes: z.number().int().positive(),
});
const host = z.object({
  // A missing or malformed optional reading must not obscure admission.
  hardware: hardware.optional().catch(undefined),
  host: z.string(),
  accepting: z.boolean(),
  hostname: z.string().optional(),
  error: z.string().optional(),
  draining: z.boolean().optional(),
  available: capacity.optional(),
  pool: capacity.optional(),
  cells: num.optional(),
  site: z
    .object({
      arch: z.string(),
      region: z.string(),
      zone: z.string(),
      trust: z.string(),
      pool: z.string(),
    })
    .optional(),
  transport: z.string().optional(),
  runtime: z.string().optional(),
});
export const cell = z.object({
  id: z.string().regex(/^c-[0-9a-f]{32}$/),
  host: z.string(),
  state: z.string(),
  name: z.string().optional(),
  image: z.string().optional(),
  network: z.string().optional(),
  generation: num.optional(),
  expires_at: num.optional(),
  vcpu: num.optional(),
  memory_mib: num.optional(),
  disk_mib: num.optional(),
});
export const operation = z.object({
  seq: num,
  request_id: z.string(),
  actor: z.string(),
  state: z.string(),
  verb: z.string(),
  id: z.string().nullable(),
  host: z.string().nullable(),
  started_at: num,
  finished_at: num.nullable(),
});
export const overview = z
  .object({
    hosts: z.array(host),
    cells: z.array(cell).nullable(),
    events: z.array(operation),
    inventory_error: z.unknown(),
  })
  .transform((v) => ({
    ...v,
    cells: v.inventory_error ? null : v.cells,
    hosts: v.hosts.sort((a, b) => a.host.localeCompare(b.host)),
    events: v.events.sort((a, b) => b.seq - a.seq),
  }));
export const account = z.discriminatedUnion("role", [
  z.object({ principal: z.string(), role: z.literal("viewer") }),
  z.object({
    principal: z.string(),
    role: z.literal("manager"),
    fleet_role: z.enum(["operator", "admin"]).optional(),
    kind: z.literal("user"),
    max_cells: z.number().int().min(1).max(8),
  }),
]);
export type Account = z.output<typeof account>;
export const stats = z.object({
  host_memory_bytes: num.nullish(),
  cpu_usage_ns: num.nullish(),
  host_tasks: num.nullish(),
});
export type Fleet = z.output<typeof overview>;
export type Host = z.output<typeof host>;
export type Cell = z.output<typeof cell>;
export type Operation = z.output<typeof operation>;
export type Resource = keyof z.output<typeof capacity>;
export async function fetchData<T>(
  path: string,
  schema: z.ZodType<T>,
  signal: AbortSignal,
) {
  const response = await api(path, { signal });
  if (!response.ok) throw new Error("Private API unavailable");
  return schema.parse(await response.json());
}
export function total(hosts: Host[], key: Resource) {
  if (!hosts.length || hosts.some((h) => !h.pool || !h.available || h.error))
    return null;
  return {
    free: hosts.reduce((a, h) => a + (h.accepting ? h.available![key] : 0), 0),
    pool: hosts.reduce((a, h) => a + h.pool![key], 0),
  };
}
// Reserved share of the reported pool. Unknown when any host cannot report,
// because a missing reading does not mean the resources are free.
export function reserved(hosts: Host[], key: Resource) {
  if (!hosts.length || hosts.some((h) => !h.pool || !h.available || h.error))
    return null;
  const pool = hosts.reduce((a, h) => a + h.pool![key], 0);
  const used = hosts.reduce(
    (a, h) => a + Math.max(0, h.pool![key] - h.available![key]),
    0,
  );
  return { used, pool, share: pool ? used / pool : 0 };
}
export const sizes = {
  nano: [1, 512, 1],
  micro: [1, 1024, 4],
  small: [1, 2048, 8],
  medium: [2, 4096, 20],
  large: [2, 5120, 32],
} as const;
export function fits(h: Host, size: keyof typeof sizes) {
  const [cpu, ram, disk] = sizes[size];
  return !!(
    h.accepting &&
    !h.error &&
    h.site?.trust === "private" &&
    h.available &&
    h.available.vcpu >= cpu &&
    h.available.memory_mib >= ram + 256 &&
    h.available.scratch_gib >= disk
  );
}
export const validName = (name: string) =>
  /^[a-z][a-z0-9-]{0,31}$/.test(name) && !name.endsWith("-");
export function lease(expires: number | undefined, now: number) {
  if (!expires) return "—";
  const s = Math.ceil(expires - now / 1000);
  if (s <= 0) return "Due for expiry";
  if (s < 60) return s + "s";
  return (
    (s >= 3600 ? Math.floor(s / 3600) + "h " : "") +
    Math.floor((s % 3600) / 60) +
    "m"
  );
}
