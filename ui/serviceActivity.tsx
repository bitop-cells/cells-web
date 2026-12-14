import { Status } from "./fleet";
import type { Operation } from "./model";

// The overview is sorted newest first. It has one row per operation, not
// one row per transition. Keep the window bounded before filtering by verb.
export function recentRequests(
  events: Operation[] | undefined,
  received: number,
  servicesFresh: boolean,
  now: number,
) {
  // The fleet refreshes every 10 s. Hide the slice after two missed reads.
  if (!servicesFresh || !events || now < received || now - received > 20_000)
    return null;
  const sample = events.slice(0, 20);
  const rows = sample.filter(
    (e) => e.verb === "task-service" || e.verb === "fetch",
  );
  return {
    received,
    sampled: sample.length,
    rows,
    task: rows.filter((e) => e.verb === "task-service").length,
    operator: rows.filter((e) => e.verb === "fetch").length,
    uncertain: rows.filter((e) => e.state === "unconfirmed").length,
  };
}

export type RequestActivity = ReturnType<typeof recentRequests>;

export function ServiceActivity({ activity }: { activity: RequestActivity }) {
  if (!activity)
    return (
      <p className="caption" role="status">
        Recent requests are hidden until both services and fleet data refresh.
      </p>
    );
  const { received, sampled, rows, task, operator, uncertain } = activity;
  return (
    <section className="serviceActivity" aria-labelledby="recent-requests">
      <h2 id="recent-requests">Recent requests</h2>
      <p className="caption">
        {sampled
          ? `From the latest ${sampled} fleet ${sampled === 1 ? "operation" : "operations"}`
          : "No recent fleet operations"}{" "}
        · Received {new Date(received).toLocaleTimeString()}
      </p>
      <div className="requestCounts">
        <span>
          Agent GETs <strong>{task}</strong>
        </span>
        <span>
          Operator fetches <strong>{operator}</strong>
        </span>
        <span className={uncertain ? "warn" : ""}>
          Unconfirmed <strong>{uncertain}</strong>
        </span>
      </div>
      {rows.length ? (
        <div className="scroll">
          <table aria-label="Recent private requests">
            <thead>
              <tr>
                <th>Request</th>
                <th>Status</th>
                <th>Cell</th>
                <th>Started</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((e) => (
                <tr key={e.request_id}>
                  <td>
                    <a href={"#activity/" + e.request_id}>
                      {e.verb === "task-service"
                        ? "Agent GET"
                        : "Operator fetch"}
                    </a>
                  </td>
                  <td>
                    <Status
                      good={e.state === "ok"}
                      label={
                        e.state === "ok"
                          ? "Completed"
                          : e.state === "dispatched"
                            ? "Dispatched"
                            : e.state === "unconfirmed"
                              ? "Unconfirmed"
                              : "Unknown"
                      }
                    />
                  </td>
                  <td className="mono" title={e.id ?? undefined}>
                    {e.id?.slice(0, 10) ?? "—"}
                  </td>
                  <td>
                    <time>
                      {new Date(e.started_at * 1000).toLocaleString()}
                    </time>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="caption">No service requests in this sample.</p>
      )}
      {uncertain > 0 && (
        <p className="caption">
          An unconfirmed request may have reached the Cell.
        </p>
      )}
    </section>
  );
}
