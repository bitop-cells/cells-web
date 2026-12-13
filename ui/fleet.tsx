import { useState } from "react";
import {
  Activity,
  ArrowRight,
  Box,
  Check,
  ChevronRight,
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
    <section className="capacity">
      <div className="art" aria-hidden="true" />
      <h2>
        <Layers3 />
        Available capacity
      </h2>
      <div className="resources">
        {resources.map(([k, label, Icon]) => {
          const t = total(hosts, k);
          return (
            <div key={k}>
              <div className="label">
                <Icon />
                {label}
              </div>
              <div className="numbers">
                {t ? (
                  <>
                    {format(t.free, k)}
                    <span>
                      {" "}
                      / {format(t.pool, k)} {k === "vcpu" ? "vCPU" : "GiB"}
                    </span>
                  </>
                ) : (
                  "—"
                )}
              </div>
              <div className="bar" aria-hidden="true">
                {Array.from({ length: 24 }, (_, i) => (
                  <i
                    key={i}
                    className={
                      t && i < Math.round((24 * t.free) / t.pool) ? "lit" : ""
                    }
                  />
                ))}
              </div>
            </div>
          );
        })}
      </div>
    </section>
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
    <div className="hosts">
      {hosts.map((h) => (
        <a key={h.host} className="card host" href={"#hosts/" + h.host}>
          <div className="row">
            <span className="glyph">
              <Server />
            </span>
            <div className="grow">
              <strong>{h.hostname || h.host}</strong>
              <small>
                {h.site
                  ? [h.site.region, h.site.zone, h.site.arch].join(" · ")
                  : "No site data"}
              </small>
            </div>
            <ChevronRight className="arrow" />
          </div>
          <div className="parts">
            {resources.map(([k, label, Icon]) => (
              <span key={k} title={label + " free"}>
                <Icon />
                {h.available ? format(h.available[k], k) : "—"}{" "}
                {k === "vcpu" ? "vCPU" : "GiB"}
              </span>
            ))}
          </div>
          <div className="row foot">
            <HostStatus host={h} />
            <span>
              {h.cells ?? "—"} {h.cells === 1 ? "Cell" : "Cells"}
            </span>
          </div>
        </a>
      ))}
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
    <div className="card list">
      {events.map((e) => {
        const [name, Icon] = verbs[e.verb] || [e.verb, Activity];
        return (
          <a
            className="event"
            key={e.request_id}
            href={"#activity/" + e.request_id}
          >
            <strong>
              <Icon />
              {name}
            </strong>
            <span className="target mono">{e.id?.slice(0, 10) ?? "—"}</span>
            <span className="by">{e.actor}</span>
            <span className={"result " + (e.state === "ok" ? "good" : "warn")}>
              {e.state === "ok" ? <Check /> : <Clock />}
              {e.state === "ok" ? "Success" : e.state}
            </span>
            <time
              dateTime={new Date(e.started_at * 1000).toISOString()}
              title={new Date(e.started_at * 1000).toLocaleString()}
            >
              {relative(e.started_at)}
            </time>
            <ChevronRight className="arrow" />
          </a>
        );
      })}
    </div>
  );
}
export function Cells({ cells }: { cells: Cell[] | null }) {
  if (!cells)
    return <p className="empty">Inventory incomplete. Cell count unknown.</p>;
  if (!cells.length) return <p className="empty">No Cells to show.</p>;
  return (
    <div className="card list">
      {cells.map((c) => (
        <a key={c.id} href={"#cells/" + c.id} className="cellrow">
          <strong>
            <Box />
            {c.name || c.id.slice(0, 10)}
          </strong>
          <Status good={c.state === "running"} label={c.state} />
          <span>{c.image}</span>
          <span>{c.host}</span>
          <span>
            <Clock /> {lease(c.expires_at, Date.now())}
          </span>
          <ChevronRight className="arrow" />
        </a>
      ))}
    </div>
  );
}
function Head({
  title,
  count,
  to,
}: {
  title: string;
  count?: number;
  to?: string;
}) {
  return (
    <div className="row section">
      <h2>
        {title}
        {count !== undefined && <span className="count">{count}</span>}
      </h2>
      {to && (
        <a href={"#" + to}>
          View all <ArrowRight />
        </a>
      )}
    </div>
  );
}
export function Home({ data }: { data: Fleet }) {
  return (
    <>
      <Capacity hosts={data.hosts} />
      <Head title="Hosts" count={data.hosts.length} to="hosts" />
      <Hosts hosts={data.hosts.slice(0, 3)} />
      {data.cells?.length ? (
        <>
          <Head title="Cells" count={data.cells.length} to="cells" />
          <Cells cells={data.cells.slice(0, 4)} />
        </>
      ) : null}
      <Head title="Recent activity" to="activity" />
      <Events events={data.events.slice(0, 5)} />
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
        {page !== "hosts" && (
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
      {page === "hosts" ? (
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
