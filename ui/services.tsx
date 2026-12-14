import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Box, Lock } from "lucide-react";
import { z } from "zod";
import { api } from "./session";
import { lease, validName, type Account, type Fleet } from "./model";
import { Status } from "./fleet";
import { ServiceActivity, type RequestActivity } from "./serviceActivity";

const epoch = z.int().positive().max(253402300799);
// Reject anything beyond the documented shape so new fields are never shown
// or trusted by accident.
export const listing = z
  .strictObject({
    observed_at: epoch,
    services: z
      .array(
        z.strictObject({
          cell_id: z.string().regex(/^c-[0-9a-f]{32}$/),
          // Worker aliases follow the same label rule as Cell names.
          host: z.string().refine(validName),
          port: z.int().min(1024).max(65535),
          expires_at: epoch,
          access: z.enum(["unused", "consumed"]),
        }),
      )
      .max(256),
  })
  .refine(
    (v) =>
      new Set(v.services.map((s) => s.cell_id)).size === v.services.length &&
      v.services.every((s) => s.expires_at > v.observed_at),
  );
export type Listing = z.output<typeof listing>;

// Local paired managers and portal administrators only. Operators and
// read-only viewers never see or request the page.
export const mayViewServices = (me: Account) =>
  me.role === "manager" && me.fleet_role !== "operator";

// The page has no detail view. Anyone else lands on the overview.
export function route(path: string, allowed: boolean) {
  if (path.split("/")[0] !== "services") return path;
  return allowed ? "services" : "overview";
}

export class Unsupported extends Error {}
export class AccessDenied extends Error {}
export async function fetchServices(signal: AbortSignal) {
  const response = await api("services", { signal });
  if ([404, 405, 501].includes(response.status)) throw new Unsupported();
  if ([401, 403].includes(response.status)) throw new AccessDenied();
  if (!response.ok) throw new Error("Private API unavailable");
  return listing.parse(await response.json());
}

export const interval = 5000;
// Two missed refreshes. Covers a hidden tab and a return to the page.
export const staleAfter = 12000;

// Expiry follows the controller's clock, advanced by time elapsed locally
// since the response arrived, so a skewed workstation clock cannot extend it.
export function snapshot(
  data: Listing | undefined,
  received: number,
  failed: boolean,
  now: number,
) {
  if (!data) return null;
  const elapsed = Math.max(0, now - received);
  const clock = data.observed_at + elapsed / 1000;
  const fresh = !failed && now >= received && elapsed <= staleAfter;
  return {
    fresh,
    clock,
    observed: data.observed_at,
    rows: data.services
      .filter((s) => s.expires_at > clock)
      .sort(
        (a, b) =>
          a.expires_at - b.expires_at || a.cell_id.localeCompare(b.cell_id),
      )
      .map((s) => ({ ...s, access: fresh ? s.access : null })),
  };
}

export function useServices(open: boolean) {
  const query = useQuery({
    queryKey: ["services"],
    queryFn: ({ signal }) => fetchServices(signal),
    enabled: open,
    retry: false,
    refetchInterval: (q) =>
      q.state.error instanceof Unsupported ||
      q.state.error instanceof AccessDenied
        ? false
        : interval,
  });
  const [, setNow] = useState(Date.now);
  useEffect(() => {
    if (!open) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [open]);
  const unsupported = query.error instanceof Unsupported;
  const denied = query.error instanceof AccessDenied;
  const view =
    !open || unsupported || denied
      ? null
      : snapshot(
          query.data,
          query.dataUpdatedAt,
          query.isError || query.isPaused,
          Date.now(),
        );
  return {
    view,
    unsupported,
    denied,
    failed: query.isError && !unsupported,
    fetching: query.isFetching,
    refresh: (): void => {
      void query.refetch();
    },
    label: denied
      ? "Access denied"
      : unsupported
        ? "Not supported"
        : query.isError
          ? "Unavailable"
          : !view
            ? "Connecting"
            : view.fresh
              ? "Live data"
              : "Stale",
  };
}
export type ServicesState = ReturnType<typeof useServices>;

const time = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString();

export function Services({
  state: { view, unsupported, denied, failed, refresh },
  fleet,
  activity,
}: {
  state: ServicesState;
  fleet?: Fleet;
  activity: RequestActivity;
}) {
  if (denied) return <p role="alert">This session cannot read services.</p>;
  if (unsupported)
    return (
      <p className="empty">
        This console’s private API does not report services.
      </p>
    );
  return (
    <>
      <p className="caption">
        Each task allows one private GET on the port approved by its plan.
        Viewing this list never contacts the service.
      </p>
      {failed && (
        <div role="alert">
          Could not refresh services.{" "}
          {view
            ? "Showing the last known list."
            : "Check the console and private API connection."}{" "}
          <button onClick={refresh}>Retry</button>
        </div>
      )}
      {!view && !failed && <p className="empty">Reading services…</p>}
      {view && (
        <>
          <p className="caption">
            {view.fresh ? (
              <>
                <span className="observed">
                  Observed {time(view.observed)} ·{" "}
                </span>
                Refreshes every 5 s
              </>
            ) : (
              <>
                <span className="observed">
                  Last observed {time(view.observed)} ·{" "}
                </span>
                Access state hidden until the next refresh
              </>
            )}
          </p>
          <div className="scroll">
            <table className="services" aria-label="Authorized services">
              <thead>
                <tr>
                  <th>Cell</th>
                  <th>Host</th>
                  <th>Request</th>
                  <th>Scope</th>
                  <th>Access</th>
                  <th>Expires in</th>
                </tr>
              </thead>
              <tbody>
                {view.rows.map((s) => (
                  <tr key={s.cell_id}>
                    <td>
                      <a href={"#cells/" + s.cell_id} title={s.cell_id}>
                        <Box />
                        {fleet?.cells?.find((c) => c.id === s.cell_id)
                          ?.name || (
                          <>
                            <span className="shortCell">
                              {s.cell_id.slice(0, 10)}
                            </span>
                            <span className="fullCell">{s.cell_id}</span>
                          </>
                        )}
                      </a>
                    </td>
                    <td>
                      {fleet?.hosts.some((h) => h.host === s.host) ? (
                        <a href={"#hosts/" + s.host}>{s.host}</a>
                      ) : (
                        s.host
                      )}
                    </td>
                    <td className="mono">GET / · {s.port}</td>
                    <td>
                      <span>
                        <Lock />
                        Private
                      </span>
                    </td>
                    <td className="requestState">
                      {s.access ? (
                        s.access === "unused" ? (
                          <Status good label="One request left" />
                        ) : (
                          <span className="consumed">Consumed</span>
                        )
                      ) : (
                        "Unknown"
                      )}
                    </td>
                    <td className="expiry">
                      <time
                        title={new Date(s.expires_at * 1000).toLocaleString()}
                      >
                        {lease(s.expires_at, view.clock * 1000)}
                      </time>
                    </td>
                  </tr>
                ))}
                {!view.rows.length && (
                  <tr>
                    <td colSpan={6} className="empty">
                      {view.fresh
                        ? "No services are authorized."
                        : "Current services are unknown."}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          <ServiceActivity activity={activity} />
        </>
      )}
    </>
  );
}
