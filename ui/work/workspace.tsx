import { lazy, Suspense, useEffect, useState, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import {
  ArrowRight,
  X,
  ChevronRight,
  Workflow,
  List,
  Bot,
  Box,
  Boxes,
  Check,
  ChevronDown,
  CircleAlert,
  ClipboardList,
  Clock3,
  Copy,
  FolderOpen,
  HardDrive,
  Layers,
  LayoutGrid,
  Network,
  Pause,
  Play,
  RefreshCw,
  Search,
  Square,
  Terminal,
  Trash2,
} from "lucide-react";
import {
  LaunchCellWizard,
  ProjectsWorkspace,
  SelfServiceAgents,
  StorageWorkspace,
  TemplatesWorkspace,
} from "./cloudWork";
import { portalRequest } from "../session";
import {
  dateLabel,
  elapsed,
  group,
  loadTasks,
  states,
  Unavailable,
} from "./tasks";
import "./workspace.css";

const Insights =
  import.meta.env.VITE_CELLS_INSIGHTS === "1"
    ? lazy(() => import("./insights"))
    : null;

const Lifecycle =
  import.meta.env.VITE_CELLS_LIFECYCLE === "1"
    ? lazy(() => import("./lifecycle"))
    : null;

const MemberAccess =
  import.meta.env.VITE_CELLS_MEMBER === "1"
    ? lazy(() => import("./access"))
    : null;

const Previews =
  import.meta.env.VITE_CELLS_PREVIEWS === "1"
    ? lazy(() => import("./previews"))
    : null;

const sections = [
  ["overview", "Overview", LayoutGrid],
  ["cells", "Cells", Box],
  ["projects", "Projects", Network],
  ["storage", "Storage", HardDrive],
  ["templates", "Templates", Layers],
  ["agents", "Agents", Bot],
  ["tasks", "Tasks", ClipboardList],
] as const;
type Page = (typeof sections)[number][0];
export function section(): Page {
  if (location.hash.startsWith("#task/")) return "tasks";
  return sections.find(([id]) => location.hash === "#" + id)?.[0] ?? "overview";
}

export function Navigation({ page }: { page: Page }) {
  return (
    <nav className="personal-nav" aria-label="Personal workspace">
      {sections.map(([id, title, Icon]) => (
        <a
          key={id}
          href={"#" + id}
          aria-current={page === id ? "page" : undefined}
        >
          <Icon size={16} />
          {title}
        </a>
      ))}
    </nav>
  );
}

const epoch = z.int().positive().max(253402300799);
const observation = z.strictObject({
  state: z.enum(["running", "stopped"]),
  generation: z.int().positive(),
  expires_at: epoch,
  observed_at: epoch,
});
const cell = z.strictObject({
  id: z.string().regex(/^c-[a-f0-9]{32}$/),
  name: z.string().regex(/^sandbox-[a-f0-9]{12}$/),
  created_at: epoch,
  observation: observation.optional(),
});
const agent = z
  .strictObject({
    name: z.string().regex(/^[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?$/),
    quota: z.int().min(1).max(8),
    used: z.int().nonnegative(),
    cells: z.array(cell).max(8),
  })
  .refine((a) => a.used >= a.cells.length);
export const workspace = z
  .strictObject({ observed_at: epoch, agents: z.array(agent).max(32) })
  .refine((data) => {
    const names = new Set(data.agents.map((a) => a.name));
    const cells = data.agents.flatMap((a) => a.cells);
    return (
      names.size === data.agents.length &&
      new Set(cells.map((c) => c.id)).size === cells.length &&
      new Set(cells.map((c) => c.name)).size === cells.length &&
      cells.every((c) => c.created_at <= data.observed_at)
    );
  });

const project = z
  .strictObject({
    name: z.string().regex(/^[a-z](?:[a-z0-9-]{0,29}[a-z0-9])?$/),
    revision: z.int().positive(),
    expires_at: epoch,
    state: z.enum(["confirmed", "unconfirmed"]),
    open: z.int().min(0).max(16).nullable(),
  })
  .refine((p) => p.state === "confirmed" || p.open === null);
const streamAgent = z.strictObject({
  name: agent.shape.name,
  projects: z.array(project).max(8),
});
export const streams = z
  .strictObject({ observed_at: epoch, agents: z.array(streamAgent).max(32) })
  .refine(({ agents, observed_at }) => {
    const names = new Set(agents.map((a) => a.name));
    return (
      names.size === agents.length &&
      agents.every(
        ({ name, projects }, index) =>
          (index === 0 || agents[index - 1].name < name) &&
          projects.every(
            (p, i) =>
              (i === 0 || projects[i - 1].name < p.name) &&
              p.expires_at > observed_at &&
              p.expires_at <= observed_at + 300,
          ),
      )
    );
  });

const freshSeconds = 35;
const streamFreshSeconds = 20;
const skewSeconds = 5;
const expiringSoon = 10 * 60;

function observationAt(
  sample: z.infer<typeof observation> | undefined,
  snapshotAt: number,
  now: number,
) {
  // Check future skew against the original snapshot, even as the clock ticks.
  if (
    !sample ||
    sample.observed_at > snapshotAt + skewSeconds ||
    now - sample.observed_at > freshSeconds
  )
    return { live: undefined, remaining: undefined };
  if (sample.expires_at <= Math.max(now, sample.observed_at))
    return { live: undefined, remaining: 0 };
  return { live: sample, remaining: Math.ceil(sample.expires_at - now) };
}

function assignedAgents(data: z.infer<typeof workspace>, ageMs: number) {
  // Only elapsed time comes from the browser. Lease deadlines use server time.
  const now = data.observed_at + ageMs / 1000;
  return data.agents.map((a) => ({
    ...a,
    cells: a.cells.map(({ observation, ...assignment }) => ({
      ...assignment,
      agent: a.name,
      ...observationAt(observation, data.observed_at, now),
    })),
  }));
}
type Agent = ReturnType<typeof assignedAgents>[number];
export type Cell = Agent["cells"][number];

function leaseLeft(seconds: number) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const pad = (n: number) => String(n).padStart(2, "0");
  if (hours >= 24) return `${Math.floor(hours / 24)}d ${hours % 24}h`;
  if (hours) return `${hours}h ${pad(minutes)}m ${pad(seconds % 60)}s`;
  if (minutes) return `${minutes}m ${pad(seconds % 60)}s`;
  return `${seconds}s`;
}

const powerLabels = {
  running: "Running",
  stopped: "Stopped",
  unknown: "Power unknown",
};

function MachineStatus({ cell }: { cell: Cell }) {
  const { live, remaining } = cell;
  const power = live?.state ?? "unknown";
  return (
    <span className="machine-status">
      <span className="power-state" data-state={power}>
        {powerLabels[power]}
      </span>
      <span
        className="lease-left"
        data-soon={remaining !== undefined && remaining < expiringSoon}
      >
        <Clock3 size={14} aria-hidden="true" />
        {remaining === undefined
          ? "Lease unknown"
          : remaining === 0
            ? "Lease expired"
            : `Lease · ${leaseLeft(remaining)} left`}
      </span>
    </span>
  );
}

const timestamp = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "medium",
});

function MachineFacts({ cell }: { cell: Cell }) {
  const { live } = cell;
  return (
    <dl className="machine-facts">
      <div>
        <dt>Created</dt>
        <dd>{dateLabel(cell.created_at)}</dd>
      </div>
      {live && (
        <>
          <div>
            <dt>Generation</dt>
            <dd>{live.generation}</dd>
          </div>
          <div>
            <dt>Lease expires</dt>
            <dd>{timestamp.format(live.expires_at * 1000)}</dd>
          </div>
          <div>
            <dt>Last observed</dt>
            <dd>{timestamp.format(live.observed_at * 1000)}</dd>
          </div>
        </>
      )}
    </dl>
  );
}

function CopyId({ id }: { id: string }) {
  const [label, setLabel] = useState("Copy ID");
  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(id);
          setLabel("Copied");
        } catch {
          setLabel("Select the ID to copy");
        }
      }}
    >
      {label === "Copied" ? <Check size={14} /> : <Copy size={14} />}
      {label}
    </button>
  );
}

type PickCell = { inspect: (cell: Cell) => void };

function MemberCellControls({
  cell,
  onNavigate,
}: {
  cell: Cell;
  onNavigate: () => void;
}) {
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [typedId, setTypedId] = useState("");
  const [actionNote, setActionNote] = useState<string | null>(null);
  const running = cell.live?.state === "running";
  const stopped = cell.live?.state === "stopped";

  const copyCommand = async (cmd: string, label: string) => {
    try {
      await navigator.clipboard.writeText(cmd);
      setActionNote(`Copied ${label} command: ${cmd}`);
    } catch {
      setActionNote(
        `Run ${cmd} via cells-ctl or your linked agent (${cell.agent}).`,
      );
    }
  };

  return (
    <section className="wk-cell-controls" aria-label="Cell controls and access">
      <h4>Lifecycle &amp; interactive access</h4>
      <div className="wk-presets">
        <button
          type="button"
          className="wk-btn"
          disabled={!stopped}
          title={
            stopped
              ? "Start this stopped Cell"
              : "Start is available when the Cell is stopped"
          }
          onClick={() =>
            void copyCommand(`cells-ctl start ${cell.id}`, "Start Cell")
          }
        >
          <Play size={14} /> Start
        </button>
        <button
          type="button"
          className="wk-btn"
          disabled={!running}
          title={
            running
              ? "Stop this running Cell"
              : "Stop is available when the Cell is running"
          }
          onClick={() =>
            void copyCommand(`cells-ctl stop ${cell.id}`, "Stop Cell")
          }
        >
          <Square size={14} /> Stop
        </button>
        <button
          type="button"
          className="wk-btn"
          disabled={!running && !stopped}
          title="Suspend or wake when host snapshot-suspend is enabled"
          onClick={() =>
            void copyCommand(
              running
                ? `cells-ctl suspend ${cell.id}`
                : `cells-ctl wake ${cell.id}`,
              running ? "Suspend Cell" : "Wake Cell",
            )
          }
        >
          <Pause size={14} /> {stopped ? "Wake" : "Suspend"}
        </button>
        <button
          type="button"
          className="wk-btn danger"
          onClick={() => {
            setConfirmDelete((v) => !v);
            setTypedId("");
            setActionNote(null);
          }}
        >
          <Trash2 size={14} /> Delete
        </button>
      </div>
      {confirmDelete && (
        <div
          className="wk-notice"
          role="region"
          aria-label="Confirm Cell deletion"
        >
          <p>
            Type <code>{cell.id}</code> to confirm permanent deletion of{" "}
            <strong>{cell.name}</strong>:
          </p>
          <div className="wk-form">
            <div className="wk-field">
              <label htmlFor={`del-${cell.id}`}>Confirm Cell ID</label>
              <input
                id={`del-${cell.id}`}
                value={typedId}
                placeholder={cell.id}
                onChange={(e) => setTypedId(e.target.value)}
              />
            </div>
            <button
              type="button"
              className="wk-btn danger"
              disabled={typedId.trim() !== cell.id}
              onClick={() => {
                setConfirmDelete(false);
                void copyCommand(`cells-ctl delete ${cell.id}`, "Delete Cell");
              }}
            >
              <Trash2 size={14} /> Confirm Delete
            </button>
          </div>
        </div>
      )}
      <div className="wk-presets">
        <a
          className="wk-btn"
          href="#cells"
          onClick={() => {
            onNavigate();
            void copyCommand(`cells-ctl shell ${cell.id}`, "Terminal");
          }}
        >
          <Terminal size={14} /> Open Terminal
        </a>
        <a
          className="wk-btn"
          href="#cells"
          onClick={() => {
            onNavigate();
            void copyCommand(`cells-ctl cp ${cell.id}:/ .`, "Files");
          }}
        >
          <FolderOpen size={14} /> Browse Files
        </a>
      </div>
      {actionNote && (
        <p className="wk-notice" role="status">
          {actionNote}
        </p>
      )}
    </section>
  );
}

function Machines({ cells, inspect }: { cells: Cell[] } & PickCell) {
  const detailsLabel = Insights ? "View activity" : "View details";
  return (
    <div className="machine-list">
      {cells.map((c) => (
        <details key={c.id}>
          <summary>
            <span className="machine-glyph">
              <Box size={21} />
            </span>
            <span className="machine-name">
              <b>{c.name}</b>
              <span>
                <Bot size={14} aria-hidden="true" />
                Assigned to {c.agent}
              </span>
            </span>
            <MachineStatus cell={c} />
            <span className="created" title={dateLabel(c.created_at)}>
              <small>Created</small>
              {elapsed(c.created_at)}
            </span>
            <ChevronDown size={16} aria-hidden="true" />
          </summary>
          <div className="machine-info">
            <MachineFacts cell={c} />
            <div className="machine-id">
              <code>{c.id}</code>
              <CopyId id={c.id} />
            </div>
            <div className="wk-presets">
              <button
                type="button"
                className="view-activity"
                onClick={() => inspect(c)}
                aria-label={detailsLabel + " for " + c.name}
              >
                {detailsLabel}
                <ChevronRight size={15} />
              </button>
              {!Lifecycle && (
                <>
                  <button
                    type="button"
                    className="wk-btn"
                    onClick={() => inspect(c)}
                    aria-label={"Open terminal and files for " + c.name}
                  >
                    <Terminal size={14} /> Terminal &amp; Files
                  </button>
                </>
              )}
            </div>
            {!c.live && (
              <p>
                Ask {c.agent} to check the current state and lease with{" "}
                <code>sandbox_status</code>.
              </p>
            )}
          </div>
        </details>
      ))}
    </div>
  );
}

type Grant = z.infer<typeof project> & { remaining: number };

function currentGrants(
  sample: z.infer<typeof streams> | undefined,
  agents: Agent[],
  now: number,
) {
  if (!sample || now - sample.observed_at > streamFreshSeconds) return;
  const grants = new Map<string, Grant[]>();
  for (const { name, projects } of sample.agents) {
    grants.set(
      name,
      projects
        .filter((p) => p.expires_at > now)
        .map((p) => ({ ...p, remaining: Math.ceil(p.expires_at - now) })),
    );
  }
  // Match the entire roster before applying the agent search. A missing
  // agent is an incomplete sample, never evidence of an empty grant list.
  if (grants.size === agents.length && agents.every((a) => grants.has(a.name)))
    return grants;
}

function ProjectConnections({
  agent,
  grants,
  pending,
}: {
  agent: string;
  grants: Grant[] | undefined;
  pending: boolean;
}) {
  return (
    <section
      className="project-connections"
      aria-label={`Project connections for ${agent}`}
      aria-busy={pending}
    >
      <h3>Project connections</h3>
      {pending ? (
        <p>Checking project connections…</p>
      ) : !grants ? (
        <p className="connections-unknown">
          Project connections unavailable. Stream counts unknown.
        </p>
      ) : !grants.length ? (
        <p>No active project grants</p>
      ) : (
        <ul role="list">
          {grants.map((p) => (
            <li key={p.name} data-project={p.name}>
              <div className="connection-project">
                <strong>{p.name}</strong>
                <span>Revision {p.revision}</span>
              </div>
              <span className="stream-count" data-known={p.open !== null}>
                {p.open === null
                  ? "Unknown stream count"
                  : `${p.open} established TCP stream${p.open === 1 ? "" : "s"}`}
              </span>
              <span className="open-receipt" data-state={p.state}>
                Open receipt {p.state}
              </span>
              <span className="grant-expiry">
                Grant expires in {leaseLeft(p.remaining)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function Agents({
  agents,
  grants,
  pending,
  inspect,
}: {
  agents: Agent[];
  grants: Map<string, Grant[]> | undefined;
  pending: boolean;
} & PickCell) {
  return (
    <div className="runner-list">
      {agents.map((a) => {
        const outstanding = a.used - a.cells.length;
        return (
          <article key={a.name} aria-label={a.name}>
            <div className="runner-title">
              <Bot size={19} />
              <b>{a.name}</b>
              <span>
                {a.used} / {a.quota} used
              </span>
            </div>
            <div className="slots" aria-hidden="true">
              {Array.from({ length: a.quota }, (_, i) => (
                <i key={i} className={i < a.used ? "taken" : ""} />
              ))}
            </div>
            {outstanding > 0 && (
              <p className="reserve">
                <CircleAlert size={14} />
                {outstanding} other reservation{outstanding === 1 ? "" : "s"}.
                Check with the runner before launching again.
              </p>
            )}
            {a.cells.length ? (
              <Machines cells={a.cells} inspect={inspect} />
            ) : (
              <p>No assigned Cells</p>
            )}
            <ProjectConnections
              agent={a.name}
              grants={grants?.get(a.name)}
              pending={pending}
            />
          </article>
        );
      })}
    </div>
  );
}

function Recent({ csrf }: { csrf: string }) {
  const tasks = useQuery({
    queryKey: ["tasks", undefined],
    queryFn: ({ signal }) => loadTasks(csrf, signal),
    networkMode: "always",
  });
  const recent = tasks.data?.tasks
    .slice()
    .sort((a, b) => b.updated_at - a.updated_at)
    .slice(0, 5);
  return (
    <section className="cloud-panel recent-work">
      <div className="panel-heading">
        <h2>Recent tasks</h2>
        <a href="#tasks">
          All tasks
          <ArrowRight size={15} />
        </a>
      </div>
      {tasks.isError ? (
        <p role="alert">Task updates unavailable.</p>
      ) : !recent ? (
        <p>Checking tasks…</p>
      ) : !recent.length ? (
        <p>No tasks yet</p>
      ) : (
        recent.map((t) => (
          <a
            className="task-shortcut"
            href={"#task/" + t.task_id}
            key={t.task_id}
          >
            <span className={"signal " + group(t) + " " + t.state} />
            <b>{t.project}</b>
            <span>{t.agent}</span>
            <span>{states[t.state]}</span>
            <time>{elapsed(t.updated_at)}</time>
            <ArrowRight size={15} />
          </a>
        ))
      )}
    </section>
  );
}

function Inspector({
  cell,
  close,
  csrf,
  offset,
  children,
}: {
  cell: Cell;
  close: () => void;
  csrf: string;
  offset: number;
  children?: React.ReactNode;
}) {
  const panel = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = panel.current!;
    dialog.showModal();
    return () => dialog.close();
  }, []);
  return (
    <dialog
      className="inspector"
      ref={panel}
      aria-label="Cell details"
      onCancel={close}
      onClick={(e) => {
        if (e.target === panel.current) close();
      }}
    >
      <div>
        <div className="panel-heading">
          <h2>Cell details</h2>
          <button aria-label="Close Cell details" onClick={close}>
            <X size={18} />
          </button>
        </div>
        <div className="inspect-body">
          <Box size={26} />
          <h3>{cell.name}</h3>
          <MachineStatus cell={cell} />
          <MachineFacts cell={cell} />
          <dl>
            <dt>Assigned to</dt>
            <dd>{cell.agent}</dd>
            <dt>Cell ID</dt>
            <dd>
              <code>{cell.id}</code>
            </dd>
          </dl>
          <CopyId id={cell.id} />
          {children}
          {!Lifecycle && <MemberCellControls cell={cell} onNavigate={close} />}
          {Insights && (
            <Suspense fallback={<p>Checking activity…</p>}>
              <Insights cell={cell} csrf={csrf} offset={offset} />
            </Suspense>
          )}
          <h4>Check this machine</h4>
          <p>
            Ask {cell.agent} to run <code>sandbox_status</code> to confirm the
            current state, generation and lease.
          </p>
          <pre>{JSON.stringify({ cell_id: cell.id }, null, 2)}</pre>
        </div>
      </div>
    </dialog>
  );
}

function Ownership({ agents, inspect }: { agents: Agent[] } & PickCell) {
  const [filter, setFilter] = useState("");
  const [mode, setMode] = useState<"map" | "list">("map");
  const filtered = agents.filter((a) => !filter || a.name === filter);
  const cells = filtered.flatMap((a) => a.cells);
  const used = filtered.reduce((n, a) => n + a.used, 0);
  const quota = filtered.reduce((n, a) => n + a.quota, 0);
  return (
    <section className="cloud-panel compute-map" aria-label="Cell ownership">
      <div className="panel-heading">
        <div className="choose-agent">
          <Bot size={17} />
          <select
            aria-label="Filter compute by agent"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          >
            <option value="">All agents</option>
            {filter && !filtered.length && (
              <option value={filter}>{filter} (unlinked)</option>
            )}
            {agents.map((a) => (
              <option value={a.name} key={a.name}>
                {a.name}
              </option>
            ))}
          </select>
        </div>
        <div
          className="map-controls"
          role="group"
          aria-label="View assignments"
        >
          <button aria-pressed={mode === "map"} onClick={() => setMode("map")}>
            <Workflow size={15} />
            Map
          </button>
          <button
            aria-pressed={mode === "list"}
            onClick={() => setMode("list")}
          >
            <List size={16} />
            List
          </button>
        </div>
      </div>
      {!filtered.length ? (
        <p>That agent is no longer linked.</p>
      ) : mode === "list" ? (
        cells.length ? (
          <Machines cells={cells} inspect={inspect} />
        ) : (
          <p>No assigned Cells</p>
        )
      ) : (
        <div className="ownership-canvas">
          {filtered.map((a) => (
            <div className="map-branch" key={a.name}>
              <div className="owner-node">
                <div className="runner-title">
                  <span className="node-icon">
                    <Bot size={21} />
                  </span>
                  <div>
                    <small>Compute agent</small>
                    <b>{a.name}</b>
                  </div>
                </div>
                <div className="slots" aria-hidden="true">
                  {Array.from({ length: a.quota }, (_, i) => (
                    <i key={i} className={i < a.used ? "taken" : ""} />
                  ))}
                </div>
                <span>
                  {a.used} of {a.quota} slots used
                </span>
                {a.used > a.cells.length && (
                  <p className="reserve">
                    {a.used - a.cells.length} other reservation
                    {a.used - a.cells.length === 1 ? "" : "s"}
                  </p>
                )}
              </div>
              <div className="owned">
                {a.cells.length ? (
                  a.cells.map((c) => (
                    <div key={c.id} className="destination">
                      <button className="cell-node" onClick={() => inspect(c)}>
                        <span className="node-icon">
                          <Box size={20} />
                        </span>
                        <span>
                          <b>{c.name}</b>
                          <small>
                            Assigned · Created{" "}
                            {elapsed(c.created_at).toLowerCase()}
                          </small>
                          <MachineStatus cell={c} />
                        </span>
                        <ChevronRight size={16} />
                      </button>
                    </div>
                  ))
                ) : (
                  <div className="destination empty-node">
                    <div>
                      <Terminal size={19} />
                      <b>No assigned Cells</b>
                      <p>
                        {a.used
                          ? "Check the runner before retrying a launch."
                          : "Ask your agent to launch a Linux VM when needed."}
                      </p>
                    </div>
                  </div>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
      <div className="map-caption">
        <span>
          {cells.length} assigned {cells.length === 1 ? "Cell" : "Cells"} ·{" "}
          {used} / {quota} slots used
        </span>
        {mode === "map" && <span>Lines show ownership</span>}
        <a href="#cells">
          Find a Cell
          <ArrowRight size={14} />
        </a>
      </div>
    </section>
  );
}

export function Workspace({
  csrf,
  owner,
  page,
  serverOffset,
  setServerOffset,
}: {
  csrf: string;
  owner: string;
  page: Exclude<Page, "tasks">;
  serverOffset: number;
  setServerOffset: React.Dispatch<React.SetStateAction<number>>;
}) {
  const [search, setSearch] = useState("");
  useEffect(() => setSearch(""), [page]);
  // An older reply must not revive a lease or a grant.
  function observe(seconds: number, atMs: number) {
    const next = seconds * 1000 - atMs;
    setServerOffset((previous) => Math.max(previous, next));
    return next;
  }
  const inventoryReads = useRef(0);
  const query = useQuery({
    queryKey: ["workspace"],
    networkMode: "always",
    retry: false,
    queryFn: async ({ signal }) => {
      const read = ++inventoryReads.current;
      const started = performance.now();
      const response = await portalRequest({ csrf, workspace: true }, signal);
      if (!response.ok) throw new Unavailable(response.status);
      const snapshot = workspace.parse(await response.json());
      signal.throwIfAborted();
      const receivedAt = performance.now();
      return {
        ...snapshot,
        read,
        receivedAt,
        offset: observe(snapshot.observed_at, started),
      };
    },
  });
  const showStreams = page === "agents";
  const connections = useQuery({
    // Switching keys detaches the observer and cancels an in-flight read.
    queryKey: ["workspace-streams", showStreams],
    // Inventory and stream sampling share the worker's idle slot. Query
    // streams after a workspace refresh, including the initial load.
    enabled: showStreams && query.isSuccess && !query.isFetching,
    networkMode: "always",
    retry: false,
    refetchInterval: 10000,
    queryFn: async ({ signal }) => {
      const started = performance.now();
      const response = await portalRequest({ csrf, streams: true }, signal);
      if (!response.ok) throw new Unavailable(response.status);
      const snapshot = streams.parse(await response.json());
      signal.throwIfAborted();
      // Count time in transit against the sample's freshness window.
      return { ...snapshot, offset: observe(snapshot.observed_at, started) };
    },
  });
  const sample =
    showStreams && connections.isSuccess ? connections.data : undefined;
  // A later clock from Agents remains valid after navigation or a failed
  // streams poll. Include newly arrived samples before React commits state.
  const offset = Math.max(
    serverOffset,
    query.data?.offset ?? 0,
    sample?.offset ?? 0,
  );
  const [, setClock] = useState(0);
  useEffect(() => {
    // Wake just after each server second, when a grant or sample can expire.
    let timer: number;
    const tick = () => {
      const now = performance.now();
      setClock(now);
      window.clearTimeout(timer);
      timer = window.setTimeout(tick, 1001 - ((now + offset) % 1000));
    };
    tick();
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [offset]);
  const clock = performance.now();
  const ageMs = query.data
    ? Math.max(0, clock + offset - query.data.observed_at * 1000)
    : 0;
  const view =
    query.isError || ageMs > freshSeconds * 1000 ? undefined : query.data;
  const home = page === "overview";
  const agents = view ? assignedAgents(view, ageMs) : [];
  const cells = agents
    .flatMap((a) => a.cells)
    .sort((a, b) => b.created_at - a.created_at);
  const term = search.toLowerCase().trim();
  const filtered = cells.filter((c) =>
    [c.name, c.agent, c.id].some((s) => s.includes(term)),
  );
  const matched = agents.filter((a) => a.name.includes(term));
  const grants = currentGrants(sample, agents, (clock + offset) / 1000);
  // Keep the affected Cell blocked across inspector closes, including when
  // an inventory read was already in flight as the action settled.
  const [refreshAfter, setRefreshAfter] = useState<Record<string, number>>({});
  const [notice, setNotice] = useState<{
    kind: "deleted" | "uncertain";
    name: string;
    agent: string;
  }>();
  const [selected, select] = useState<{
    page: Page;
    cell: Cell;
    csrf: string;
  }>();
  useEffect(() => setNotice(undefined), [page, csrf]);
  const inspect = (cell: Cell) => {
    setNotice(undefined);
    select({ page, cell, csrf });
  };
  const current =
    selected?.page === page &&
    selected.csrf === csrf &&
    cells.find(
      (c) =>
        c.id === selected.cell.id &&
        c.name === selected.cell.name &&
        c.agent === selected.cell.agent &&
        c.created_at === selected.cell.created_at,
    );
  useEffect(() => {
    if (!current) select(undefined);
  }, [!!current]);
  if (page === "projects") {
    const liveProjects = agents
      .filter((a) => a.cells.length > 0)
      .map((a) => ({
        id: a.name,
        name: a.name,
        agent: a.name,
        cells: a.cells.map((c) => ({
          id: c.id,
          name: c.name,
          state: c.live?.state,
        })),
      }));
    return (
      <div className="cloud">
        <ProjectsWorkspace
          csrf={csrf}
          owner={owner}
          liveProjects={liveProjects}
        />
      </div>
    );
  }
  if (page === "storage") {
    return (
      <div className="cloud">
        <StorageWorkspace
          csrf={csrf}
          owner={owner}
          liveCells={cells.map((c) => ({ id: c.id, name: c.name }))}
        />
      </div>
    );
  }
  if (page === "templates") {
    return (
      <div className="cloud">
        <TemplatesWorkspace csrf={csrf} owner={owner} />
      </div>
    );
  }
  return (
    <div className="cloud">
      <div className="cloud-top">
        <div>
          <h1>{home ? "My work" : page === "cells" ? "Cells" : "Agents"}</h1>
          <p>
            {home
              ? "Compute assigned to your agents."
              : page === "cells"
                ? "Recorded assignments across your compute agents."
                : "Dedicated compute runners linked to your account."}
          </p>
        </div>
        <div className="sync-line">
          {view && (
            <span>
              Updated {new Date(view.observed_at * 1000).toLocaleTimeString()}
            </span>
          )}
          <button
            aria-label="Refresh workspace"
            disabled={
              query.isFetching || (showStreams && connections.isFetching)
            }
            onClick={() => {
              void query.refetch();
            }}
          >
            <RefreshCw size={15} />
            Refresh
          </button>
        </div>
      </div>
      {Lifecycle &&
        !current &&
        notice &&
        (notice.kind === "deleted" ? (
          <p role="status" className="lifecycle-notice">
            {notice.name} was deleted.
          </p>
        ) : (
          <p role="alert" className="cloud-warning lifecycle-notice">
            The action on {notice.name} may have taken effect. Check with your
            agent, {notice.agent}, before continuing.
          </p>
        ))}
      {home && <LaunchCellWizard csrf={csrf} />}
      {!view ? (
        query.isPending ? (
          <p role="status">Checking assignments…</p>
        ) : (
          <p className="cloud-warning" role="alert">
            <CircleAlert size={17} />
            Compute inventory unavailable. Refresh to check your assignments.
          </p>
        )
      ) : !agents.length ? (
        <section className="cloud-panel connect">
          <Boxes size={34} />
          <div>
            <h2>No compute agents linked</h2>
            <p>
              Ask a platform administrator to link a dedicated runner to your
              account. You can still review approved tasks.
            </p>
          </div>
        </section>
      ) : home ? (
        <Ownership agents={agents} inspect={inspect} />
      ) : (
        <>
          <label className="search cloud-search">
            <Search size={17} />
            <input
              type="search"
              aria-label={"Search " + page}
              placeholder={
                page === "cells"
                  ? "Find a Cell by name, ID or agent"
                  : "Find an agent"
              }
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </label>
          {page === "cells" ? (
            <>
              <LaunchCellWizard csrf={csrf} />
              <section className="cloud-panel">
                <div className="panel-heading">
                  <h2>Assignments ({filtered.length})</h2>
                </div>
                {filtered.length ? (
                  <Machines cells={filtered} inspect={inspect} />
                ) : (
                  <p>
                    {cells.length ? "No matching Cells." : "No assigned Cells"}
                  </p>
                )}
              </section>
            </>
          ) : (
            <>
              <section className="cloud-panel">
                <div className="panel-heading">
                  <h2>Agent quotas</h2>
                </div>
                {matched.length ? (
                  <Agents
                    inspect={inspect}
                    agents={matched}
                    grants={grants}
                    pending={connections.isPending}
                  />
                ) : (
                  <p>No matching agents.</p>
                )}
              </section>
              <SelfServiceAgents csrf={csrf} owner={owner} />
            </>
          )}
          {MemberAccess && page === "cells" && (
            <Suspense fallback={null}>
              <MemberAccess
                csrf={csrf}
                offset={offset}
                cells={filtered}
                filter={search}
              />
            </Suspense>
          )}
          {Previews && page === "cells" && (
            <Suspense fallback={null}>
              <Previews
                csrf={csrf}
                inventory={{ ...view, offset }}
                refreshing={query.isFetching}
                cells={filtered}
                filter={search}
              />
            </Suspense>
          )}
        </>
      )}
      {home && <Recent csrf={csrf} />}
      {current && (
        <Inspector
          cell={current}
          close={() => select(undefined)}
          csrf={csrf}
          offset={offset}
        >
          {Lifecycle && view && (
            <Suspense fallback={<p role="status">Checking Cell actions…</p>}>
              <Lifecycle
                key={current.id}
                cell={current}
                csrf={csrf}
                offset={offset}
                observe={observe}
                freshUntil={
                  Math.min(view.observed_at, current.live?.observed_at ?? 0) +
                  freshSeconds
                }
                requiresInventory={
                  !query.isFetchedAfterMount ||
                  view.read <= (refreshAfter[current.id] ?? 0)
                }
                requireInventory={(kind) => {
                  const read = inventoryReads.current;
                  setRefreshAfter((previous) => ({
                    ...previous,
                    [current.id]: read,
                  }));
                  setNotice(
                    kind
                      ? { kind, name: current.name, agent: current.agent }
                      : undefined,
                  );
                }}
                refreshing={query.isFetching}
                refresh={() => void query.refetch()}
              />
            </Suspense>
          )}
        </Inspector>
      )}
    </div>
  );
}
