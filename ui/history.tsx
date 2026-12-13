import { useState, useEffect } from "react";
import { type Host } from "./model";

type Point = { at: number; cpu: number; ram: number };
export function sample(hosts: Host[], at: number): Point | null {
  if (!hosts.length || !at) return null;
  let cpu = 0,
    ram = 0;
  for (const h of hosts) {
    if (!h.pool || !h.available || h.error) return null;
    cpu += h.pool.vcpu - h.available.vcpu;
    ram += h.pool.memory_mib - h.available.memory_mib;
  }
  return { at, cpu, ram: ram / 1024 };
}
export function useHistory(hosts: Host[] | undefined, at: number) {
  const [history, setHistory] = useState<Point[]>([]);
  useEffect(() => {
    if (!hosts) return;
    const point = sample(hosts, at);
    if (point)
      setHistory((old) => [
        ...old.filter((p) => p.at < at && p.at > at - 900000),
        point,
      ]);
  }, [at, hosts]);
  return history;
}

function Plot({
  history,
  end,
  minutes,
  metric,
  limit,
}: {
  history: Point[];
  end: number;
  minutes: number;
  metric: "cpu" | "ram";
  limit: number;
}) {
  const range = Math.min(
    minutes * 60000,
    Math.max(10000, end - (history[0]?.at ?? end)),
  );
  const stamp = (time: number) =>
    new Date(time).toLocaleTimeString([], {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  const points = history.filter((p) => end - p.at <= range);
  const max = Math.max(limit, ...points.map((p) => p[metric]), 1);
  const current = points.at(-1);
  const x = (p: Point) => 100 * (1 - (end - p.at) / range);
  const y = (p: Point) => 100 * (1 - p[metric] / max);
  const path = points
    .map((p, i) =>
      i === 0 || p.at - points[i - 1].at > 20000
        ? "M" + x(p) + " " + y(p)
        : "H" + x(p) + "V" + y(p),
    )
    .join(" ");
  const areas = points
    .slice(1)
    .map((p, i) =>
      p.at - points[i].at > 20000
        ? ""
        : "M" + x(points[i]) + " 100V" + y(points[i]) + "H" + x(p) + "V100Z",
    )
    .join(" ");
  const title = metric === "cpu" ? "Reserved vCPU" : "Reserved memory";
  const unit = metric === "cpu" ? " vCPU" : " GiB";
  return (
    <section className={"plot " + metric}>
      <div className="row">
        <h3>{title}</h3>
        <span>
          {current && current.at === end
            ? +current[metric].toFixed(2) + unit
            : "—"}
        </span>
      </div>
      <div className="scale">
        <span>{max}</span>
        <span>{max / 2}</span>
        <span>0</span>
      </div>
      <div className="chart">
        <svg
          viewBox="0 0 100 100"
          preserveAspectRatio="none"
          role="img"
          aria-label={
            title +
            " over " +
            minutes +
            " minutes, " +
            points.length +
            " local samples"
          }
        >
          <path
            className="grid"
            d="M0 0H100M0 50H100M0 100H100 M25 0V100M50 0V100M75 0V100"
            vectorEffect="non-scaling-stroke"
          />
          <path d={areas} fill="currentColor" opacity=".12" />
          <path
            d={path}
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            vectorEffect="non-scaling-stroke"
          />
          <path
            d={current ? "M" + x(current) + " " + y(current) + "h.01" : ""}
            stroke="currentColor"
            strokeLinecap="round"
            strokeWidth="6"
            vectorEffect="non-scaling-stroke"
          />
        </svg>
        {points.length < 2 && <small>Collecting samples…</small>}
      </div>
      <div className="axis">
        <span>{stamp(end - range)}</span>
        <span>{stamp(end - range / 2)}</span>
        <span>{stamp(end)}</span>
      </div>
    </section>
  );
}
export function Charts({
  hosts,
  history,
  end,
}: {
  hosts: Host[];
  history: Point[];
  end: number;
}) {
  const [minutes, setMinutes] = useState(5);
  return (
    <section className="charts">
      <div className="row">
        <h2>Compute reservations</h2>
        <select
          value={minutes}
          onChange={(e) => setMinutes(Number(e.target.value))}
          aria-label="Sample window"
        >
          {[1, 5, 15].map((m) => (
            <option key={m} value={m}>
              Up to {m} min
            </option>
          ))}
        </select>
      </div>
      <div className="plots">
        {(["cpu", "ram"] as const).map((metric) => (
          <Plot
            key={metric}
            metric={metric}
            history={history}
            end={end}
            minutes={minutes}
            limit={hosts.reduce(
              (v, h) =>
                v +
                (metric === "cpu"
                  ? (h.pool?.vcpu ?? 0)
                  : (h.pool?.memory_mib ?? 0) / 1024),
              0,
            )}
          />
        ))}
      </div>
    </section>
  );
}
