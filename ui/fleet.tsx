import { useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Box,
  Check,
  ChevronDown,
  ChevronUp,
  ListChecks,
  Cpu,
  HardDrive,
  MemoryStick,
  Server,
  Terminal,
  Camera,
  Square,
  Play,
  Trash2,
  Copy,
  Clock,
  Layers3,
  Globe,
} from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import {
  total,
  lease,
  fetchData,
  stats,
  type Cell,
  type Fleet,
  type Host,
  type Operation,
  type Resource,
} from "./model";

const resources = [
  ["vcpu", "Compute", Cpu],
  ["memory_mib", "Memory", MemoryStick],
  ["scratch_gib", "Scratch disk", HardDrive],
] as const;
const format = (n: number, k: Resource) =>
  k === "memory_mib" ? +(n / 1024).toFixed(3) : n;
function Capacity({ hosts }: { hosts: Host[] }) {
  return (
    <div className="capacity">
      <div>
        <span>
          <Server />
          Accepting hosts
        </span>
        <strong>
          {hosts.filter((h) => h.accepting).length}
          <small> / {hosts.length}</small>
        </strong>
      </div>
      {resources.map(([key, name, Icon]) => {
        const t = total(hosts, key);
        return (
          <div key={key}>
            <span>
              <Icon />
              {name} available
            </span>
            <strong>
              {t ? (
                <>
                  {format(t.free, key)}
                  <small>
                    {" "}
                    / {format(t.pool, key)} {key === "vcpu" ? "vCPU" : "GiB"}
                  </small>
                </>
              ) : (
                "—"
              )}
            </strong>
          </div>
        );
      })}
    </div>
  );
}
export function Status({ good, label }: { good: boolean; label: string }) {
  return (
    <span className={good ? "good status" : "warn status"}>
      <i />
      {label}
    </span>
  );
}
function HostStatus({ host: h }: { host: Host }) {
  return (
    <Status
      good={h.accepting}
      label={
        h.error
          ? "Unavailable"
          : h.draining
            ? "Draining"
            : h.accepting
              ? "Accepting"
              : "Paused"
      }
    />
  );
}
function Hosts({ hosts }: { hosts: Host[] }) {
  return (
    <div className="scroll">
      <table aria-label="Compute hosts">
        <thead>
          <tr>
            <th>Host</th>
            <th>Admission</th>
            <th>Pool</th>
            <th>Cells</th>
            <th>vCPU free</th>
            <th>Memory free</th>
            <th>Disk free</th>
          </tr>
        </thead>
        <tbody>
          {hosts.map((h) => (
            <tr key={h.host}>
              <td>
                <a href={"#hosts/" + h.host}>
                  <Server />
                  {h.hostname || h.host}
                </a>
              </td>
              <td>
                <HostStatus host={h} />
              </td>
              <td>{h.site ? <a href={poolLink(h)}>{h.site.pool}</a> : "—"}</td>
              <td>{h.cells ?? "—"}</td>
              {resources.map(([key]) => (
                <td key={key}>
                  {h.available && h.pool ? (
                    <>
                      {format(h.available[key], key)}
                      <small>
                        {" "}
                        / {format(h.pool[key], key)}
                        {key === "vcpu" ? "" : " GiB"}
                      </small>
                    </>
                  ) : (
                    "—"
                  )}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
export const poolLink = (h: Host) =>
  "#pools/" +
  [h.site?.region, h.site?.zone, h.site?.pool]
    .map((v) => encodeURIComponent(v ?? ""))
    .join(":");
export function groupBy<T>(items: T[], key: (v: T) => string) {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const id = key(item);
    const list = groups.get(id) ?? [];
    list.push(item);
    groups.set(id, list);
  }
  return [...groups.entries()];
}
function Pools({ hosts }: { hosts: Host[] }) {
  const groups = groupBy(
    hosts.filter((h) => h.site),
    poolLink,
  );
  if (!groups.length)
    return <p className="empty">No matching pools reported.</p>;
  return (
    <div className="scroll">
      <table aria-label="Compute pools">
        <thead>
          <tr>
            <th>Pool</th>
            <th>Region</th>
            <th>Zone</th>
            <th>Hosts</th>
            <th>vCPU available</th>
            <th>Memory available</th>
            <th>Disk available</th>
          </tr>
        </thead>
        <tbody>
          {groups.map(([link, items]) => (
            <tr key={link}>
              <td>
                <a href={link}>
                  <Layers3 />
                  {items[0].site?.pool}
                </a>
              </td>
              <td>{items[0].site?.region}</td>
              <td>{items[0].site?.zone}</td>
              <td>{items.length}</td>
              {resources.map(([key]) => {
                const t = total(items, key);
                return (
                  <td key={key}>
                    {t
                      ? format(t.free, key) + (key === "vcpu" ? "" : " GiB")
                      : "—"}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function relative(start: number) {
  const s = Math.max(0, Math.floor(Date.now() / 1000) - start);
  return s < 60
    ? s + "s ago"
    : s < 3600
      ? Math.floor(s / 60) + "m ago"
      : s < 86400
        ? Math.floor(s / 3600) + "h ago"
        : Math.floor(s / 86400) + "d ago";
}
const verbs: Record<string, [string, typeof Activity]> = {
  snapshot: ["Snapshot", Camera],
  exec: ["Execute command", Terminal],
  tty: ["Terminal", Terminal],
  start: ["Start Cell", Play],
  stop: ["Stop Cell", Square],
  delete: ["Delete Cell", Trash2],
  clone: ["Clone Cell", Copy],
  create: ["Create Cell", Box],
  run: ["Run Cell", Play],
};
export function Events({ events }: { events: Operation[] }) {
  if (!events.length)
    return <p className="empty">No matching operations in recent history.</p>;
  return (
    <div className="scroll">
      <table aria-label="Operations">
        <thead>
          <tr>
            <th>Task</th>
            <th>Status</th>
            <th>Cell</th>
            <th>Host</th>
            <th>Requested by</th>
            <th>Duration</th>
            <th>Started</th>
          </tr>
        </thead>
        <tbody>
          {events.map((e) => {
            const [name, Icon] = verbs[e.verb] || [e.verb, Activity];
            return (
              <tr key={e.request_id}>
                <td>
                  <a href={"#activity/" + e.request_id}>
                    <Icon />
                    {name}
                  </a>
                </td>
                <td>
                  {e.state === "ok" ? (
                    <span className="good">
                      <Check />
                      Completed
                    </span>
                  ) : (
                    <span className="warn">
                      <Clock />
                      {e.state}
                    </span>
                  )}
                </td>
                <td className="mono" title={e.id ?? undefined}>
                  {e.id?.slice(0, 10) ?? "—"}
                </td>
                <td>
                  {e.host ? <a href={"#hosts/" + e.host}>{e.host}</a> : "—"}
                </td>
                <td>{e.actor}</td>
                <td>
                  {e.finished_at == null
                    ? "—"
                    : e.finished_at === e.started_at
                      ? "<1s"
                      : e.finished_at - e.started_at + "s"}
                </td>
                <td>
                  <time title={new Date(e.started_at * 1000).toLocaleString()}>
                    {relative(e.started_at)}
                  </time>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
export function Tasks({ events }: { events: Operation[] }) {
  const [expanded, setExpanded] = useState(
    () =>
      localStorage.getItem("tasks") === "open" ||
      (localStorage.getItem("tasks") !== "closed" &&
        window.innerHeight >= 680 &&
        window.innerWidth > 620),
  );
  function toggle() {
    localStorage.setItem("tasks", expanded ? "closed" : "open");
    setExpanded(!expanded);
  }
  return (
    <section className="tasks" aria-label="Recent tasks">
      <div className="row">
        <button onClick={toggle} aria-expanded={expanded}>
          <ListChecks />
          Recent tasks <small>{events.length}</small>
          {expanded ? <ChevronDown /> : <ChevronUp />}
        </button>
        <a href="#activity">
          Activity <ArrowUpRight />
        </a>
      </div>
      {expanded && <Events events={events} />}
    </section>
  );
}
export function Cells({ cells }: { cells: Cell[] | null }) {
  if (!cells)
    return <p className="empty">Inventory incomplete. Cell count unknown.</p>;
  return (
    <div className="scroll">
      <table aria-label="Cells">
        <thead>
          <tr>
            <th>Name</th>
            <th>State</th>
            <th>Host</th>
            <th>Image</th>
            <th>vCPU</th>
            <th>Memory</th>
            <th>Lease left</th>
          </tr>
        </thead>
        <tbody>
          {cells.map((c) => (
            <tr key={c.id}>
              <td>
                <a href={"#cells/" + c.id}>
                  <Box />
                  {c.name || c.id.slice(0, 10)}
                </a>
              </td>
              <td>
                <Status good={c.state === "running"} label={c.state} />
              </td>
              <td>
                <a href={"#hosts/" + c.host}>{c.host}</a>
              </td>
              <td>{c.image}</td>
              <td>{c.vcpu}</td>
              <td>{c.memory_mib} MiB</td>
              <td>{lease(c.expires_at, Date.now())}</td>
            </tr>
          ))}
          {!cells.length && (
            <tr>
              <td colSpan={7} className="empty">
                No Cells to show.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  );
}
function Head({ title }: { title: string }) {
  return <h2 className="section">{title}</h2>;
}
export function Home({
  data,
  children,
}: {
  data: Fleet;
  children: React.ReactNode;
}) {
  const [view, setView] = useState(data.cells?.length ? "cells" : "hosts");
  return (
    <>
      <Capacity hosts={data.hosts} />
      {children}
      <div className="switcher">
        {["cells", "hosts"].map((k) => (
          <button key={k} aria-pressed={view === k} onClick={() => setView(k)}>
            {k === "hosts" ? "Hosts" : "Cells"}{" "}
            <small>
              {k === "hosts" ? data.hosts.length : (data.cells?.length ?? "—")}
            </small>
          </button>
        ))}
        <a href={"#" + view}>
          View all <ArrowUpRight />
        </a>
      </div>
      {view === "hosts" ? (
        <Hosts hosts={data.hosts} />
      ) : (
        <Cells cells={data.cells} />
      )}
    </>
  );
}
export function Inventory({ page, data }: { page: string; data: Fleet }) {
  const [term, setTerm] = useState("");
  const [status, setStatus] = useState("");
  const [desc, setDesc] = useState(false);
  const match = (...fields: unknown[]) =>
    fields.join(" ").toLowerCase().includes(term.trim().toLowerCase());
  const items =
    page === "cells"
      ? (data.cells ?? [])
      : page === "activity"
        ? data.events
        : [];
  const statuses = Array.from(new Set(items.map((v) => v.state)));
  const hosts = data.hosts.filter((h) =>
    match(
      h.host,
      h.hostname,
      h.site?.region,
      h.site?.pool,
      h.site?.arch,
      h.site?.zone,
    ),
  );
  const cells =
    data.cells
      ?.filter(
        (c) =>
          (!status || c.state === status) &&
          match(c.name, c.id, c.host, c.image),
      )
      .sort((a, b) => (a.name ?? a.id).localeCompare(b.name ?? b.id)) ?? null;
  const events = data.events.filter(
    (e) =>
      (!status || e.state === status) &&
      match(e.actor, e.id, e.host, e.verb, e.request_id, verbs[e.verb]?.[0]),
  );
  if (desc) {
    hosts.reverse();
    cells?.reverse();
    events.reverse();
  }
  return (
    <>
      <div className="filters">
        <input
          type="search"
          value={term}
          onChange={(e) => setTerm(e.target.value)}
          aria-label="Filter"
          placeholder={"Filter " + page + "…"}
        />
        {(page === "activity" || page === "cells") && (
          <select
            value={status}
            onChange={(e) => setStatus(e.target.value)}
            aria-label="State"
          >
            <option value="">All states</option>
            {Array.from(
              new Set([...statuses, ...(status ? [status] : [])]),
            ).map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
        )}
        <button onClick={() => setDesc(!desc)}>
          {page === "activity"
            ? desc
              ? "Oldest first"
              : "Newest first"
            : desc
              ? "Name ↓"
              : "Name ↑"}
        </button>
      </div>
      {page === "pools" ? (
        <Pools hosts={hosts} />
      ) : page === "hosts" ? (
        hosts.length ? (
          <Hosts hosts={hosts} />
        ) : (
          <p className="empty">No matching hosts.</p>
        )
      ) : page === "cells" ? (
        <Cells cells={cells} />
      ) : (
        <>
          <p className="caption">
            Showing {events.length} of the {data.events.length} most recent
            operations.
          </p>
          <Events events={events} />
        </>
      )}
    </>
  );
}

function Fields({ values }: { values: Record<string, React.ReactNode> }) {
  return (
    <dl>
      {Object.entries(values).map(([name, v]) => (
        <div key={name}>
          <dt>{name}</dt>
          <dd>{v ?? "—"}</dd>
        </div>
      ))}
    </dl>
  );
}
function Metrics({ cell: c }: { cell: Cell }) {
  const m = useQuery({
    queryKey: ["metrics", c.id, c.generation],
    queryFn: ({ signal }) =>
      fetchData("cells/" + c.id + "/metrics", stats, signal),
    refetchInterval: 5000,
    retry: false,
  });
  if (m.isError || !m.data)
    return <p>{m.isError ? "Metrics unavailable" : "Reading metrics…"}</p>;
  const {
    cpu_usage_ns: cpu,
    host_memory_bytes: ram,
    host_tasks: tasks,
  } = m.data;
  return (
    <Fields
      values={{
        "CPU time": cpu != null ? (cpu / 1e9).toFixed(2) + " s" : null,
        "Host memory": ram != null ? Math.round(ram / 1048576) + " MiB" : null,
        "Host tasks": tasks,
      }}
    />
  );
}
export function Details({
  page,
  id,
  data,
}: {
  page: string;
  id: string;
  data: Fleet;
}) {
  const h = data.hosts.find((x) => x.host === id),
    c = data.cells?.find((x) => x.id === id),
    e = data.events.find((x) => x.request_id === id);
  const hostLink = (host: string | null) =>
    host && <a href={"#hosts/" + host}>{host}</a>;
  if (page === "pools") {
    const items = data.hosts.filter(
      (v) => v.site && poolLink(v) === "#pools/" + id,
    );
    if (!items.length)
      return <p className="empty">No reporting hosts in this pool.</p>;
    return (
      <>
        <div className="label">
          <Globe />
          {items[0].site?.region} / {items[0].site?.zone}
        </div>
        <Capacity hosts={items} />
        <Head title="Hosts" />
        <Hosts hosts={items} />
        <Head title="Assigned Cells" />
        <Cells
          cells={
            data.cells?.filter((v) => items.some((h) => h.host === v.host)) ??
            null
          }
        />
      </>
    );
  }
  if (page === "hosts" && h)
    return (
      <>
        <HostStatus host={h} />
        <Fields
          values={{
            Host: h.host,
            Runtime: h.runtime,
            Region: h.site?.region,
            Zone: h.site?.zone,
            Pool: h.site?.pool,
            Architecture: h.site?.arch,
            Trust: h.site?.trust,
            Transport: h.transport,
          }}
        />
        <Capacity hosts={[h]} />
        <Head title="Assigned Cells" />
        <Cells cells={data.cells?.filter((x) => x.host === id) ?? null} />
        <Head title="Recent activity" />
        <Events events={data.events.filter((x) => x.host === id)} />
      </>
    );
  if (page === "cells" && c)
    return (
      <>
        <Status good={c.state === "running"} label={c.state} />
        <Fields
          values={{
            ID: c.id,
            Host: hostLink(c.host),
            Image: c.image,
            Network: c.network,
            Generation: c.generation,
            "Lease left": lease(c.expires_at, Date.now()),
            Expires: c.expires_at
              ? new Date(c.expires_at * 1000).toLocaleString()
              : null,
            vCPU: c.vcpu,
            "Memory (MiB)": c.memory_mib,
            "Disk (MiB)": c.disk_mib,
          }}
        />
        {c.state === "running" && (
          <>
            <Head title="Runtime metrics" />
            <Metrics cell={c} />
          </>
        )}
        <Head title="Recent activity" />
        <Events events={data.events.filter((x) => x.id === id)} />
      </>
    );
  if (page === "activity" && e)
    return (
      <Fields
        values={{
          Operation: verbs[e.verb]?.[0] ?? e.verb,
          State: e.state,
          Actor: e.actor,
          Host: hostLink(e.host),
          Cell: data.cells?.some((x) => x.id === e.id) ? (
            <a href={"#cells/" + e.id}>{e.id}</a>
          ) : (
            e.id
          ),
          Request: e.request_id,
          Started: new Date(e.started_at * 1000).toLocaleString(),
          Finished: e.finished_at
            ? new Date(e.finished_at * 1000).toLocaleString()
            : null,
        }}
      />
    );
  return (
    <p className="empty">
      Resource not found in the current inventory or recent activity.
    </p>
  );
}
