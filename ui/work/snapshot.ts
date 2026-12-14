import type { Task } from "./tasks";

// History is an on-demand snapshot of summaries. Each explicit request adds
// one batch, and a snapshot never grows past these bounds.
export const batchPages = 5;
export const maxPages = 20;
export const maxTasks = 2000;
const pageSize = 100;

type Page = { tasks: Task[]; next_before?: string };
export type Snapshot = {
  tasks: Task[];
  pages: number;
  // Cursor for the next older page. Absent only when history is exhausted.
  next?: string;
  // More exists, but this snapshot may not load it.
  capped: boolean;
  loadedAt: number;
};

export class Rejected extends Error {}

// Starts from the newest page, or continues an earlier snapshot. The result
// is all or nothing: any rejected page discards the whole batch.
export async function extend(
  load: (before?: string) => Promise<Page>,
  from?: Snapshot,
): Promise<Snapshot> {
  if (from && (!from.next || from.capped))
    throw new Rejected("Nothing older to load");
  const tasks = from ? [...from.tasks] : [];
  const seen = new Set(tasks.map((t) => t.task_id));
  let pages = from?.pages ?? 0;
  let next = from?.next;
  for (let batch = 0; batch < batchPages; batch++) {
    if (pages >= maxPages || tasks.length >= maxTasks) break;
    const page = await load(next);
    if (
      page.tasks.length > pageSize ||
      tasks.length + page.tasks.length > maxTasks
    )
      throw new Rejected("Page overflow");
    for (const t of page.tasks) {
      if (seen.has(t.task_id)) throw new Rejected("Duplicate task");
      seen.add(t.task_id);
      tasks.push(t);
    }
    pages++;
    next = page.next_before;
    // The server continues from the last task of a page. Every ID is new, so
    // a cursor that passes this check can never repeat an earlier one.
    if (next !== undefined && next !== page.tasks.at(-1)?.task_id)
      throw new Rejected("Malformed cursor");
    if (!next) break;
  }
  return {
    tasks,
    pages,
    next,
    capped: Boolean(next) && (pages >= maxPages || tasks.length >= maxTasks),
    loadedAt: from?.loadedAt ?? Date.now(),
  };
}

const count = (n: number) =>
  `${n.toLocaleString()} ${n === 1 ? "task" : "tasks"}`;
const clock = (at: number) =>
  new Date(at).toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
  });
export const snapshotTime = (s: Snapshot) => clock(s.loadedAt);

// Only an exhausted snapshot may be described as everything.
export function describe(s: Snapshot) {
  const from = `History snapshot from ${clock(s.loadedAt)}. `;
  if (!s.next)
    return (
      from +
      (s.tasks.length
        ? `${count(s.tasks.length)} loaded. Nothing older exists.`
        : "No tasks found.")
    );
  const scope = `Showing the newest ${count(s.tasks.length)} from ${s.pages} ${s.pages === 1 ? "page" : "pages"}. `;
  return (
    from +
    scope +
    (s.capped
      ? "This is the most history loaded at once. Older tasks exist and aren’t searched."
      : "Older tasks aren’t loaded, so search, filters and counts cover only these.")
  );
}
