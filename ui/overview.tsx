import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  Box,
  CheckCircle2,
  Clock,
  Cpu,
  HardDrive,
  Layers3,
  MemoryStick,
  Server,
} from "lucide-react";
import { describeVerb, relative } from "./activity";
import { groupBy, hostState, poolLink } from "./fleet";
import {
  lease,
  reserved,
  total,
  type Fleet,
  type Host,
  type Resource,
} from "./model";

const units: Record<Resource, string> = {
  vcpu: "vCPU",
  memory_mib: "GiB",
  scratch_gib: "GiB",
};
const amount = (n: number, key: Resource) =>
  key === "memory_mib" ? +(n / 1024).toFixed(1) : +n.toFixed(1);
// Leases this close to expiry are worth a look before they are reclaimed.
const SOON = 600;

function Panel({
  title,
  icon: Icon,
  more,
  count,
  className,
  children,
}: {
  title: string;
  icon: typeof Server;
  more?: [string, string];
  count?: React.ReactNode;
  className?: string;
  children: React.ReactNode;
}) {
  const id = "panel-" + title.toLowerCase().replace(/\W+/g, "-");
  return (
    <section className={"panel " + (className ?? "")} aria-labelledby={id}>
      <div className="panel-head">
        <h2>
          <Icon />
          <span id={id}>{title}</span>
          {count != null && <small>{count}</small>}
        </h2>
        {more && (
          <a href={more[0]}>
            {more[1]}
            <ArrowUpRight />
          </a>
        )}
      </div>
      {children}
    </section>
  );
}

function Meter({
  share,
  label,
  load = true,
}: {
  share: number | null;
  label: string;
  // A load meter warns when nearly full. Availability does not.
  load?: boolean;
}) {
  return (
    <span
      className={"meter" + (share == null ? " unknown" : "")}
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={share == null ? undefined : Math.round(share * 100)}
      aria-valuetext={share == null ? "Unknown" : undefined}
    >
      <i
        style={{ width: share == null ? 0 : Math.min(100, share * 100) + "%" }}
        className={load && share != null && share >= 0.85 ? "high" : ""}
      />
    </span>
  );
}

function Resources({ hosts }: { hosts: Host[] }) {
  return (
    <>
      {(
        [
          ["vcpu", "vCPU", Cpu],
          ["memory_mib", "Memory", MemoryStick],
          ["scratch_gib", "Scratch disk", HardDrive],
        ] as const
      ).map(([key, name, Icon]) => {
        const r = reserved(hosts, key);
        const t = total(hosts, key);
        return (
          <div className="kpi" key={key}>
            <span>
              <Icon />
              {name}
            </span>
            <strong>
              {t ? (
                <>
                  {amount(t.free, key)}
                  <small>
                    {" "}
                    / {amount(t.pool, key)} {units[key]} free
                  </small>
                </>
              ) : (
                "Unknown"
              )}
            </strong>
            <Meter share={r?.share ?? null} label={name + " reserved"} />
            <small>
              {r ? Math.round(r.share * 100) + "% reserved" : "Not reported"}
            </small>
          </div>
        );
      })}
    </>
  );
}

function Summary({ data }: { data: Fleet }) {
  const hosts = data.hosts;
  const accepting = hosts.filter((h) => h.accepting && !h.error).length;
  const down = hosts.filter((h) => h.error).length;
  const draining = hosts.filter((h) => !h.error && h.draining).length;
  const running = data.cells?.filter((c) => c.state === "running").length;
  return (
    <div className="kpis">
      <a className="kpi lead" href="#hosts">
        <span>
          <Server />
          Hosts accepting
        </span>
        <strong>
          {accepting}
          <small> / {hosts.length}</small>
        </strong>
        <Meter
          share={hosts.length ? accepting / hosts.length : null}
          label="Hosts accepting"
          load={false}
        />
        <small className={down || draining ? "warn" : ""}>
          {[down && down + " unavailable", draining && draining + " draining"]
            .filter(Boolean)
            .join(" · ") || "All hosts accepting"}
        </small>
      </a>
      <a className="kpi" href="#cells">
        <span>
          <Box />
          Active Cells
        </span>
        <strong>
          {data.cells ? running : "—"}
          {data.cells && <small> / {data.cells.length} allocated</small>}
        </strong>
        <Meter
          share={
            data.cells
              ? data.cells.length
                ? (running ?? 0) / data.cells.length
                : 0
              : null
          }
          label="Cells running"
          load={false}
        />
        <small>
          {data.cells
            ? data.cells.length - (running ?? 0) + " not running"
            : "Cell inventory incomplete"}
        </small>
      </a>
      <Resources hosts={hosts} />
    </div>
  );
}

function Hosts({ data }: { data: Fleet }) {
  // Hosts that need a decision come first.
  const rank = (h: Host) => (h.error ? 0 : !h.accepting ? 1 : 2);
  const hosts = [...data.hosts].sort((a, b) => rank(a) - rank(b));
  return (
    <Panel
      title="Host availability"
      icon={Server}
      count={data.hosts.length}
      more={["#hosts", "All hosts"]}
      className="hostsPanel"
    >
      {hosts.length ? (
        <ul className="list">
          {hosts.slice(0, 8).map((h) => {
            const cpu = reserved([h], "vcpu");
            const state = hostState(h);
            return (
              <li key={h.host}>
                <span className={"dot " + (h.accepting ? "good" : "warn")} />
                <div className="grow">
                  <a href={"#hosts/" + h.host}>{h.hostname || h.host}</a>
                  <small>
                    {h.site
                      ? h.site.pool + " · " + h.site.zone
                      : (h.error ?? "No site reported")}
                  </small>
                </div>
                <div className="usage">
                  <Meter share={cpu?.share ?? null} label="vCPU reserved" />
                  <small>
                    {cpu
                      ? amount(cpu.used, "vcpu") +
                        " / " +
                        amount(cpu.pool, "vcpu") +
                        " vCPU reserved"
                      : "Not reported"}
                  </small>
                </div>
                <span className="cellCount" title="Assigned Cells">
                  <Box />
                  {h.cells ?? "—"}
                </span>
                <span className={"tag " + (h.accepting ? "good" : "warn")}>
                  {state}
                </span>
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="empty">No hosts reported.</p>
      )}
      {hosts.length > 8 && (
        <a className="more" href="#hosts">
          {hosts.length - 8} more hosts
        </a>
      )}
    </Panel>
  );
}

function Pools({ data }: { data: Fleet }) {
  const groups = groupBy(
    data.hosts.filter((h) => h.site),
    poolLink,
  );
  return (
    <Panel
      title="Capacity by pool"
      icon={Layers3}
      count={groups.length}
      more={["#pools", "All pools"]}
    >
      {groups.length ? (
        <ul className="list pools">
          {groups.map(([link, items]) => {
            const site = items[0].site!;
            const ready = items.filter((h) => h.accepting && !h.error).length;
            return (
              <li key={link}>
                <div className="grow">
                  <a href={link}>{site.pool}</a>
                  <small>
                    {site.region} / {site.zone} · {ready} of {items.length}{" "}
                    {items.length === 1 ? "host" : "hosts"} accepting
                  </small>
                </div>
                {(["vcpu", "memory_mib", "scratch_gib"] as const).map((key) => {
                  const r = reserved(items, key);
                  const t = total(items, key);
                  const name =
                    key === "vcpu"
                      ? "vCPU"
                      : key === "memory_mib"
                        ? "Memory"
                        : "Disk";
                  return (
                    <div className="usage" key={key}>
                      <small>
                        <b>{name}</b>
                        {r
                          ? Math.round(r.share * 100) + "% reserved"
                          : "Unknown"}
                      </small>
                      <Meter
                        share={r?.share ?? null}
                        label={site.pool + " " + name + " reserved"}
                      />
                      <small>
                        {t
                          ? amount(t.free, key) +
                            " of " +
                            amount(t.pool, key) +
                            " " +
                            units[key] +
                            " free"
                          : "Not reported"}
                      </small>
                    </div>
                  );
                })}
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="empty">No pools reported.</p>
      )}
    </Panel>
  );
}

function Attention({ data, now }: { data: Fleet; now: number }) {
  type Item = [string, string, React.ReactNode, string];
  const items: Item[] = [];
  for (const h of data.hosts) {
    const name = h.hostname || h.host;
    if (h.error)
      items.push([
        "h" + h.host,
        "#hosts/" + h.host,
        name,
        "Unavailable: " + h.error,
      ]);
    else if (h.draining)
      items.push([
        "h" + h.host,
        "#hosts/" + h.host,
        name,
        "Draining" +
          (h.cells
            ? " with " +
              h.cells +
              (h.cells === 1 ? " Cell" : " Cells") +
              " assigned"
            : ""),
      ]);
    else if (!h.accepting)
      items.push([
        "h" + h.host,
        "#hosts/" + h.host,
        name,
        "Not accepting new Cells",
      ]);
  }
  for (const c of data.cells ?? [])
    if (c.expires_at && c.expires_at - now / 1000 < SOON)
      items.push([
        "c" + c.id,
        "#cells/" + c.id,
        c.name || c.id.slice(0, 12),
        "Lease: " + lease(c.expires_at, now),
      ]);
  for (const e of data.events)
    if (e.state !== "ok" && e.state !== "dispatched")
      items.push([
        "e" + e.request_id,
        "#activity/" + e.request_id,
        (() => {
          const [label, , refused] = describeVerb(e.verb);
          return label + " " + (refused ? "refused" : e.state);
        })(),
        [e.actor, e.host, relative(e.started_at)].filter(Boolean).join(" · "),
      ]);
  return (
    <Panel
      title="Needs attention"
      icon={AlertTriangle}
      count={items.length || undefined}
      className={"attention" + (items.length ? " active" : "")}
    >
      {items.length ? (
        <ul className="list">
          {items.slice(0, 8).map(([key, href, name, detail]) => (
            <li key={key}>
              <span className="dot warn" />
              <div className="grow">
                <a href={href}>{name}</a>
                <small>{detail}</small>
              </div>
            </li>
          ))}
          {items.length > 8 && (
            <li>
              <small>
                {items.length - 8} more in Hosts, Cells and Activity
              </small>
            </li>
          )}
        </ul>
      ) : (
        <p className="clear">
          <CheckCircle2 />
          No hosts, leases or recent operations need attention.
        </p>
      )}
    </Panel>
  );
}

function ActiveCells({ data, now }: { data: Fleet; now: number }) {
  const running = data.cells
    ?.filter((c) => c.state === "running")
    .sort((a, b) => (a.expires_at ?? Infinity) - (b.expires_at ?? Infinity));
  const hostname = (id: string) =>
    data.hosts.find((h) => h.host === id)?.hostname || id;
  return (
    <Panel
      title="Active Cells"
      icon={Box}
      count={running?.length ?? "—"}
      more={["#cells", "All Cells"]}
    >
      {!running ? (
        <p className="empty">Inventory incomplete. Cell count unknown.</p>
      ) : running.length ? (
        <ul className="list">
          {running.slice(0, 6).map((c) => (
            <li key={c.id}>
              <span className="dot good" />
              <div className="grow">
                <a href={"#cells/" + c.id}>{c.name || c.id.slice(0, 12)}</a>
                <small>
                  {hostname(c.host)}
                  {c.vcpu != null && " · " + c.vcpu + " vCPU"}
                  {c.memory_mib != null &&
                    " · " + amount(c.memory_mib, "memory_mib") + " GiB"}
                </small>
              </div>
              <small className="lease">
                <Clock />
                {lease(c.expires_at, now)}
              </small>
            </li>
          ))}
        </ul>
      ) : (
        <p className="empty">No Cells are running.</p>
      )}
      {running && running.length > 6 && (
        <a className="more" href="#cells">
          {running.length - 6} more running
        </a>
      )}
    </Panel>
  );
}

function Recent({ data }: { data: Fleet }) {
  const cell = (id: string | null) =>
    id && (data.cells?.find((c) => c.id === id)?.name || id.slice(0, 12));
  return (
    <Panel
      title="Recent activity"
      icon={Activity}
      more={["#activity", "All activity"]}
    >
      {data.events.length ? (
        <ol className="list feed">
          {data.events.slice(0, 6).map((e) => {
            const [name, Icon, refused] = describeVerb(e.verb);
            return (
              <li key={e.request_id}>
                <Icon />
                <div className="grow">
                  <a href={"#activity/" + e.request_id}>
                    {name}
                    {cell(e.id) && <span> · {cell(e.id)}</span>}
                  </a>
                  <small>
                    {[e.actor, e.host].filter(Boolean).join(" on ")} ·{" "}
                    <time
                      title={new Date(e.started_at * 1000).toLocaleString()}
                    >
                      {relative(e.started_at)}
                    </time>
                  </small>
                </div>
                <span
                  className={
                    "tag " +
                    (refused
                      ? "bad"
                      : e.state === "ok"
                        ? "good"
                        : e.state === "dispatched"
                          ? "info"
                          : "warn")
                  }
                >
                  {refused
                    ? "Refused"
                    : e.state === "ok"
                      ? "Completed"
                      : e.state === "dispatched"
                        ? "In progress"
                        : e.state}
                </span>
              </li>
            );
          })}
        </ol>
      ) : (
        <p className="empty">No operations in recent history.</p>
      )}
    </Panel>
  );
}

export function Overview({
  data,
  policy,
  children,
}: {
  data: Fleet;
  policy?: React.ReactNode;
  children: React.ReactNode;
}) {
  const now = Date.now();
  return (
    <div className="overview">
      <Summary data={data} />
      <div className="board">
        <div className="column">
          <Hosts data={data} />
          <Pools data={data} />
          <div className="panel trends">{children}</div>
        </div>
        <div className="column">
          <Attention data={data} now={now} />
          <ActiveCells data={data} now={now} />
          <Recent data={data} />
          {policy}
        </div>
      </div>
    </div>
  );
}
