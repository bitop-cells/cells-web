import { z } from "zod";
import { portalRequest } from "../session";

export const session = z.object({
  name: z.string().min(1),
  csrf: z.string().min(1),
  expires_in: z.int().positive().max(1800),
  admin: z.boolean(),
  fleet_role: z.enum(["operator", "admin"]).nullish(),
});
export type Session = z.infer<typeof session>;

const timestamp = z.int().nonnegative().max(8640000000000);
const task = z.object({
  cancel_requested: z.boolean().optional(),
  task_id: z.string().regex(/^[a-f0-9]{32}$/),
  project: z.string().min(1),
  revision: z.string(),
  agent: z.string(),
  state: z.enum([
    "queued",
    "running",
    "succeeded",
    "failed",
    "unconfirmed",
    "cancelled",
  ]),
  created_at: timestamp,
  updated_at: timestamp,
  step: z.string().nullable(),
  cleanup: z.enum(["pending", "verified", "unconfirmed", "not_needed"]),
});

export type Task = z.infer<typeof task>;
const report = z.object({
  cancelled: z.boolean().optional(),
  steps: z.array(
    z.object({
      script: z.string(),
      exit_code: z.int().nullable(),
      log: z.string(),
    }),
  ),
  artifacts: z.array(
    z.object({
      name: z.string(),
      size: z.int().nonnegative(),
      sha256: z.string().regex(/^[a-f0-9]{64}$/),
      text: z.string().nullable(),
    }),
  ),
  missing: z.array(z.object({ name: z.string(), reason: z.string() })),
  failure: z.string().nullable(),
  cleanup_error: z.string().nullable(),
  cell_id: z.string(),
  generation: z.int(),
});

const list = z.object({
  tasks: z.array(task).max(100),
  next_before: task.shape.task_id.optional(),
});
const event = task
  .pick({ state: true, step: true, cleanup: true })
  .extend({ at: timestamp, cancel_request: z.boolean().optional() });
const detail = task.extend({
  report: report.nullable(),
  live_log: z
    .string()
    .max(2048)
    .refine((s) => Array.from(s).length <= 1024)
    .optional(),
  events: z.array(event).optional(),
  report_expired: z.boolean().optional(),
});
export type Detail = z.infer<typeof detail>;
export type Report = z.infer<typeof report>;

export class Unavailable extends Error {
  constructor(public status: number) {
    super("Request unavailable");
  }
}

export async function loadTasks(
  csrf: string,
  signal: AbortSignal,
  before?: string,
) {
  const response = await portalRequest({ csrf, before }, signal);
  if (!response.ok) throw new Unavailable(response.status);
  return list.parse(await response.json());
}
export async function loadDetail(
  id: string,
  csrf: string,
  signal: AbortSignal,
) {
  const response = await portalRequest({ task: id, csrf }, signal);
  // Replace any cached output on a definitive loss of access to this ID.
  if (response.status === 404) return null;
  if (!response.ok) throw new Unavailable(response.status);
  const result = detail.parse(await response.json());
  if (result.task_id !== id) throw new Error("Task identity mismatch");
  if (result.state !== "running" || !result.step) delete result.live_log;
  return result;
}

export const groups = {
  all: "All",
  attention: "Needs attention",
  active: "In progress",
  finished: "Finished",
};
export type Filter = keyof typeof groups;
export const states = {
  queued: "Queued",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  unconfirmed: "Unconfirmed",
  cancelled: "Cancelled",
};
export function group(t: Task) {
  if (
    t.state === "unconfirmed" ||
    t.state === "failed" ||
    t.cleanup === "unconfirmed"
  )
    return "attention";
  if (t.state === "running" || t.state === "queued") return "active";
  return "finished";
}

export function matches(t: Task, search: string) {
  return [t.project, t.agent, t.step, t.revision, t.task_id].some((v) =>
    v?.toLowerCase().includes(search.trim().toLowerCase()),
  );
}
// Counts describe the current page or loaded history snapshot. Each
// facet ignores its own selection so a count is what choosing it would show.
export function facets(tasks: Task[], filter: Filter, project: string | null) {
  const views: Record<Filter, number> = {
    all: 0,
    attention: 0,
    active: 0,
    finished: 0,
  };
  const found = new Map<string, { count: number; attention: boolean }>();
  if (project) found.set(project, { count: 0, attention: false });
  let total = 0;
  for (const t of tasks) {
    const kind = group(t);
    if (!project || t.project === project) {
      views.all++;
      views[kind]++;
    }
    const entry = found.get(t.project) ?? { count: 0, attention: false };
    if (kind === "attention") entry.attention = true;
    if (filter === "all" || kind === filter) {
      entry.count++;
      total++;
    }
    found.set(t.project, entry);
  }
  const projects = [...found]
    .map(([name, entry]) => ({ name, ...entry }))
    .sort((a, b) =>
      a.name.localeCompare(b.name, undefined, {
        numeric: true,
        sensitivity: "base",
      }),
    );
  return { views, projects, total };
}

// Seconds keep repeated runs of one project apart.
export function submissionLabel(seconds: number) {
  const date = new Date(seconds * 1000);
  const today = date.toDateString() === new Date().toDateString();
  return date.toLocaleString(undefined, {
    ...(today ? {} : { month: "short", day: "numeric" }),
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
}
export const dateLabel = (seconds: number) =>
  new Date(seconds * 1000).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
export function elapsed(seconds: number) {
  const age = Math.floor(Date.now() / 1000) - seconds;
  if (age < 60) return "Just now";
  if (age < 3600) return Math.floor(age / 60) + "m ago";
  if (age < 86400) return Math.floor(age / 3600) + "h ago";
  if (age < 7 * 86400) return Math.floor(age / 86400) + "d ago";
  return new Date(seconds * 1000).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

export function duration(t: Task) {
  const end =
    t.state === "queued" || t.state === "running"
      ? Math.floor(Date.now() / 1000)
      : t.updated_at;
  const seconds = Math.max(0, end - t.created_at);
  if (seconds < 60) return seconds + "s";
  if (seconds < 3600)
    return Math.floor(seconds / 60) + "m " + (seconds % 60) + "s";
  return (
    Math.floor(seconds / 3600) + "h " + Math.floor((seconds % 3600) / 60) + "m"
  );
}

export const linkedTask = () =>
  /^#task\/([a-f0-9]{32})$/.exec(location.hash)?.[1];

// Only carry the requested task reference across the OIDC redirect. The
// API still authorizes it using the newly authenticated session.
const returnKey = "cells-return-task";
export function rememberLink() {
  try {
    const task = linkedTask();
    if (task) sessionStorage.setItem(returnKey, task + "." + Date.now());
    else sessionStorage.removeItem(returnKey);
  } catch {
    /* Private browsing may disable storage. */
  }
}
export function restoreLink() {
  try {
    const target = sessionStorage.getItem(returnKey);
    sessionStorage.removeItem(returnKey);
    if (!target || location.hash) return;
    const [task, at] = target.split(".");
    if (/^[a-f0-9]{32}$/.test(task) && Date.now() - Number(at) < 300000)
      history.replaceState(null, "", "/work#task/" + task);
  } catch {
    /* The list is available even without a return link. */
  }
}
