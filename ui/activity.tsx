import {
  Activity,
  Box,
  Check,
  Terminal,
  Camera,
  Square,
  Play,
  Pause,
  Trash2,
  Copy,
  Clock,
  Upload,
  Download,
  Network,
  Ban,
} from "lucide-react";
import type { Operation } from "./model";
export function relative(start: number) {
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
  terminal: ["Terminal", Terminal],
  start: ["Start Cell", Play],
  stop: ["Stop Cell", Square],
  delete: ["Delete Cell", Trash2],
  clone: ["Clone Cell", Copy],
  create: ["Create Cell", Box],
  run: ["Run Cell", Play],
  put: ["Upload file", Upload],
  get: ["Download file", Download],
  "project-set": ["Update project", Network],
  "project-delete": ["Delete project", Trash2],
  "project-connect": ["Connect project", Network],
  "project-disconnect": ["Disconnect project", Network],
  "process-start": ["Start process", Play],
  "process-stop": ["Stop process", Square],
  "wg-status": ["WireGuard status", Network],
  "wg-sync": ["WireGuard sync", Network],
};

export function describeVerb(verb: string): [string, typeof Activity, boolean] {
  if (verb.endsWith("-refused")) {
    const base = verb.slice(0, -"-refused".length);
    const [baseName] = verbs[base] || [base, Activity];
    return [`${baseName} (refused)`, Ban, true];
  }
  const [name, Icon] = verbs[verb] || [verb, Activity];
  return [name, Icon, false];
}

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
            const [name, Icon, refused] = describeVerb(e.verb);
            return (
              <tr key={e.request_id}>
                <td>
                  <a href={"#activity/" + e.request_id}>
                    <Icon />
                    {name}
                  </a>
                </td>
                <td>
                  {refused ? (
                    <span className="bad">
                      <Ban />
                      Refused
                    </span>
                  ) : e.state === "ok" ? (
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
