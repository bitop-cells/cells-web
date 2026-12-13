import { useState } from "react";
import {
  Activity,
  ArrowUpRight,
  Box,
  Check,
  ChevronDown,
  ChevronUp,
  ListChecks,
  Terminal,
  Camera,
  Square,
  Play,
  Pause,
  Trash2,
  Copy,
  Clock,
} from "lucide-react";
import type { Operation } from "./model";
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
export const verbs: Record<string, [string, typeof Activity]> = {
  drain: ["Drain host", Pause],
  resume: ["Resume host", Play],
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
