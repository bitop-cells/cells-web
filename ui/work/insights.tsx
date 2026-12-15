import { useQuery } from "@tanstack/react-query";
import { Activity, Cpu, MemoryStick, RefreshCw } from "lucide-react";
import { z } from "zod";
import { portalRequest } from "../session";
import { submissionLabel, Unavailable } from "./tasks";
import type { Cell } from "./workspace";
import "./insights.css";

const verbs = {
  run: "Launch",
  create: "Create",
  start: "Start",
  stop: "Stop",
  delete: "Delete",
  exec: "Command",
  put: "Upload",
  get: "Download",
} as const;
const states = {
  dispatched: "Sent",
  ok: "Confirmed",
  unconfirmed: "Unconfirmed",
} as const;
const time = z.int().min(1).max(253402300799);
const counter = z.int().nonnegative();
const stats = z.strictObject({
  generation: z.int().positive(),
  observed_at: time,
  expires_at: time,
  cpu_usage_ns: counter,
  host_memory_bytes: counter,
  host_tasks: counter,
});
const event = z.strictObject({
  verb: z.enum([
    "run",
    "create",
    "start",
    "stop",
    "delete",
    "exec",
    "put",
    "get",
  ]),
  state: z.enum(["dispatched", "ok", "unconfirmed"]),
  at: time,
});
const snapshot = z
  .strictObject({
    observed_at: time,
    agent: z.string(),
    cell_id: z.string(),
    name: z.string(),
    created_at: time,
    events: z.array(event).max(20),
    truncated: z.boolean(),
    metrics: stats.nullable(),
  })
  .refine(
    ({ observed_at: now, created_at, events, truncated, metrics: m }) =>
      created_at <= now &&
      (!truncated || events.length === 20) &&
      events.every((e) => e.at >= created_at && e.at <= now) &&
      (!m ||
        (created_at <= m.observed_at &&
          m.observed_at <= now &&
          now - m.observed_at <= 5 &&
          m.expires_at > now &&
          m.expires_at - m.observed_at <= 86405)),
  );

export type Target = { cell: Cell; csrf: string; offset: number };
const when = (at: number) => (
  <time dateTime={new Date(at * 1000).toISOString()}>
    {submissionLabel(at)}
  </time>
);

function quantity(value: number, unit: number) {
  if (!value) return "0";
  return value < unit / 100
    ? "<0.01"
    : (value / unit).toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function Reading({ sample }: { sample: z.infer<typeof stats> }) {
  return (
    <>
      <div className="resource-grid">
        <div>
          <Cpu size={16} aria-hidden="true" />
          <span>CPU time</span>
          <strong>{quantity(sample.cpu_usage_ns, 1e9)} s</strong>
        </div>
        <div>
          <MemoryStick size={16} aria-hidden="true" />
          <span>Memory</span>
          <strong>{quantity(sample.host_memory_bytes, 1048576)} MiB</strong>
        </div>
        <div>
          <Activity size={16} aria-hidden="true" />
          <span>Tasks</span>
          <strong>{sample.host_tasks.toLocaleString()}</strong>
        </div>
      </div>
      <p>
        Worker reading at {when(sample.observed_at)} · Generation{" "}
        {sample.generation}
      </p>
      <p>
        CPU time since start, memory in use and operating system tasks for this
        Cell on the worker.
      </p>
    </>
  );
}

export default function Insights({ cell, csrf, offset }: Target) {
  const { id, name, agent, created_at: created, live } = cell;
  const reading = useQuery({
    queryKey: [
      "cell-insights",
      id,
      name,
      agent,
      created,
      live?.state,
      live?.generation,
      live?.expires_at,
    ],
    gcTime: 0,
    networkMode: "always",
    retry: false,
    refetchInterval: 10000,
    queryFn: async ({ signal }) => {
      const started = performance.now();
      const response = await portalRequest({ csrf, insights: id }, signal);
      if (response.status !== 200) throw new Unavailable(response.status);
      const sample = snapshot.parse(await response.json());
      signal.throwIfAborted();
      const at = sample.observed_at * 1000;
      if (
        sample.cell_id !== id ||
        sample.name !== name ||
        sample.agent !== agent ||
        sample.created_at !== created ||
        at < started + offset - 5500 ||
        at > performance.now() + offset + 5500
      )
        throw Error();
      return { ...sample, offset: at - started };
    },
  });
  // Workspace ticks every second. Include transit time in the sample's
  // age and never use a later response to turn the inventory clock back.
  const data = reading.isSuccess ? reading.data : undefined;
  const now = Math.floor(
    (performance.now() + Math.max(offset, data?.offset ?? 0)) / 1000,
  );
  const current = data && now - data.observed_at < 25 ? data : undefined;
  const m = current?.metrics;
  const changed =
    m &&
    live &&
    (live.state !== "running" ||
      m.generation !== live.generation ||
      m.expires_at !== live.expires_at);
  const fresh =
    m && live && !changed && m.expires_at > now && now - m.observed_at < 15;
  return (
    <section className="cell-insights" aria-label="Cell activity">
      <header>
        <h4>Resource use</h4>
        <button
          disabled={reading.isFetching}
          onClick={() => void reading.refetch()}
          aria-label="Refresh activity"
        >
          <RefreshCw size={15} />
          Refresh
        </button>
      </header>
      {!current ? (
        reading.isPending ? (
          <p role="status">Checking activity…</p>
        ) : (
          <p role="alert">
            Activity unavailable. Refresh to check this assignment.
          </p>
        )
      ) : (
        <>
          {fresh ? (
            <Reading sample={m} />
          ) : (
            <p className="metrics-missing">
              {changed
                ? "The readings disagree. Refresh the workspace to check the current generation."
                : live?.state === "stopped"
                  ? "Cell stopped. No live measurements."
                  : "No recent measurement for this generation."}
            </p>
          )}
          <h4>Operation log</h4>
          <p>
            {current.truncated ? "Latest 20 operations" : "Agent operations"} ·
            Checked {when(current.observed_at)}
          </p>
          {current.events.length ? (
            <ol>
              {current.events.map((e, i) => (
                <li key={i} data-state={e.state}>
                  <strong>{verbs[e.verb]}</strong>
                  <span>{states[e.state]}</span>
                  {when(e.at)}
                </li>
              ))}
            </ol>
          ) : (
            <p>No operations recorded.</p>
          )}
          <p>
            Times show when the agent requested each operation. Confirmation
            records a worker reply. Check command results with the agent.
          </p>
        </>
      )}
    </section>
  );
}
