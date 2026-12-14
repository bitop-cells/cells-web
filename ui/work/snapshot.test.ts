import { it, expect } from "vitest";
import type { Task } from "./tasks";
import { extend, describe, Rejected, type Snapshot } from "./snapshot";

const id = (n: number) => n.toString(16).padStart(32, "0");
const task = (n: number): Task => ({
  task_id: id(n),
  project: "p",
  revision: "r",
  agent: "a",
  state: "succeeded",
  created_at: 1,
  updated_at: 1,
  step: null,
  cleanup: "verified",
});
// Serves `total` tasks, newest first, the way the task API pages them.
function server(total: number, size = 100) {
  const calls: (string | undefined)[] = [];
  const load = async (before?: string) => {
    calls.push(before);
    const start = before ? parseInt(before, 16) + 1 : 0;
    const tasks = [];
    for (let n = start; n < Math.min(total, start + size); n++)
      tasks.push(task(n));
    return start + size < total
      ? { tasks, next_before: tasks.at(-1)!.task_id }
      : { tasks };
  };
  return { load, calls };
}

it("loads the newest five pages and stays partial", async () => {
  const { load, calls } = server(1234);
  const s = await extend(load);
  expect(calls).toEqual([undefined, id(99), id(199), id(299), id(399)]);
  expect(s).toMatchObject({ pages: 5, next: id(499), capped: false });
  expect(s.tasks).toHaveLength(500);
  expect(describe(s)).toContain("Showing the newest 500 tasks from 5 pages.");
  expect(describe(s)).toContain("Older tasks aren’t loaded");
  expect(describe(s)).not.toContain("Nothing older");
});

it("adds five pages per request until history is exhausted", async () => {
  const { load, calls } = server(1234);
  const first = await extend(load);
  const second = await extend(load, first);
  expect(second.tasks).toHaveLength(1000);
  expect(second.loadedAt).toBe(first.loadedAt);
  const third = await extend(load, second);
  expect(calls).toHaveLength(13);
  expect(third).toMatchObject({ pages: 13, next: undefined, capped: false });
  expect(new Set(third.tasks.map((t) => t.task_id)).size).toBe(1234);
  expect(describe(third)).toContain(
    "1,234 tasks loaded. Nothing older exists.",
  );
  expect(first.tasks).toHaveLength(500);
  await expect(extend(load, third)).rejects.toBeInstanceOf(Rejected);
  expect(calls).toHaveLength(13);
});

it("stops at the snapshot cap without implying completeness", async () => {
  const { load, calls } = server(2500);
  let s: Snapshot | undefined;
  for (let i = 0; i < 4; i++) s = await extend(load, s);
  expect(s).toMatchObject({ pages: 20, capped: true, next: id(1999) });
  expect(s!.tasks).toHaveLength(2000);
  expect(describe(s!)).toContain("Older tasks exist and aren’t searched.");
  expect(describe(s!)).not.toContain("Nothing older");
  await expect(extend(load, s)).rejects.toBeInstanceOf(Rejected);
  expect(calls).toHaveLength(20);
});

it("caps short pages by page count", async () => {
  const { load } = server(500, 10);
  let s: Snapshot | undefined;
  for (let i = 0; i < 4; i++) s = await extend(load, s);
  expect(s).toMatchObject({ pages: 20, capped: true });
  expect(s!.tasks).toHaveLength(200);
});

it("reports a short or empty history as complete", async () => {
  const one = await extend(server(3).load);
  expect(one).toMatchObject({ pages: 1, next: undefined, capped: false });
  expect(describe(one)).toContain("3 tasks loaded. Nothing older exists.");
  expect(describe(await extend(server(1).load))).toContain(
    "1 task loaded. Nothing older exists.",
  );
  expect(describe(await extend(server(0).load))).toContain("No tasks found.");
});

it("rejects duplicate tasks and repeated cursors", async () => {
  const page = { tasks: [task(1), task(2)], next_before: id(2) };
  await expect(extend(async () => page)).rejects.toThrow("Duplicate task");
  await expect(
    extend(async () => ({ tasks: [task(1), task(1)] })),
  ).rejects.toThrow("Duplicate task");
});

it("rejects a cursor that is not the last task of its page", async () => {
  await expect(
    extend(async () => ({ tasks: [task(1), task(2)], next_before: id(1) })),
  ).rejects.toThrow("Malformed cursor");
  await expect(
    extend(async () => ({ tasks: [], next_before: id(7) })),
  ).rejects.toThrow("Malformed cursor");
});

it("rejects an oversized page", async () => {
  const tasks = Array.from({ length: 101 }, (_, n) => task(n));
  await expect(extend(async () => ({ tasks }))).rejects.toThrow(
    "Page overflow",
  );
});

it("discards the batch when a later page fails", async () => {
  const { load } = server(1000);
  let n = 0;
  const failing = (before?: string) =>
    ++n === 3 ? Promise.reject(new Error("offline")) : load(before);
  await expect(extend(failing)).rejects.toThrow("offline");
});
