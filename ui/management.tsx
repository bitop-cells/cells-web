import { useEffect, useState } from "react";
import {
  KeyRound,
  ShieldCheck,
  Play,
  Square,
  Trash2,
  Pause,
  Check,
} from "lucide-react";
import {
  connect,
  minutesLeft,
  remoteFleet,
  renewFleetSession,
} from "./session";
import { type Fleet, sizes, fits, type Cell } from "./model";

export function Pair({ done }: { done: () => void }) {
  const [failed, fail] = useState(false);
  const [busy, setBusy] = useState(false);
  return (
    <div className="pair">
      <form
        className="sheet"
        onSubmit={async (e) => {
          e.preventDefault();
          const input = e.currentTarget.elements.namedItem(
            "code",
          ) as HTMLInputElement;
          const code = input.value.trim();
          input.value = "";
          if (!/^[0-9a-f]{32}$/.test(code)) {
            fail(true);
            input.focus();
            return;
          }
          setBusy(true);
          try {
            await connect(code);
            done();
          } catch {
            fail(true);
            setBusy(false);
            input.focus();
          }
        }}
      >
        <div className="brand inline">
          <img src="/cells.svg" alt="" />
          Bitop Cells
        </div>
        <h1>Pair this tab</h1>
        <p>
          Enter the one-time code from the management terminal on this
          workstation. Press Enter in that terminal for a new code.
        </p>
        <label>
          Pairing code
          <input
            name="code"
            onChange={() => fail(false)}
            type="password"
            autoComplete="off"
            autoFocus
            required
            maxLength={64}
          />
        </label>
        {failed && (
          <p role="alert">
            Could not pair. Check the code or request a fresh one.
          </p>
        )}
        <button className="primary" disabled={busy}>
          <KeyRound />
          {busy ? "Pairing…" : "Connect"}
        </button>
        <p>
          Only this tab gets access. Refreshing or closing it locks the console.
          Sessions last 30 minutes.
        </p>
      </form>
    </div>
  );
}

export function SessionWarning() {
  const [minutes, set] = useState(minutesLeft);
  const [renewing, setRenewing] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  useEffect(() => {
    const t = setInterval(() => set(minutesLeft()), 10000);
    return () => clearInterval(t);
  }, []);
  const renew = async () => {
    setRenewing(true);
    setNotice(null);
    const res = await renewFleetSession();
    setRenewing(false);
    if (res.ok) {
      set(minutesLeft());
      setNotice("Session renewed.");
    } else if (res.error) {
      setNotice(res.error);
    }
  };
  return minutes <= 5 ? (
    <div role="alert" className="session-warning">
      <span>
        Session expires in {minutes} min.{" "}
        {remoteFleet
          ? "Renew in place to keep your work."
          : "Finish your review or pair again from the management terminal."}
      </span>
      {remoteFleet && (
        <button
          type="button"
          className="primary"
          disabled={renewing}
          onClick={() => void renew()}
        >
          {renewing ? "Renewing…" : "Renew Session"}
        </button>
      )}
      {notice && <span role="status">{notice}</span>}
    </div>
  ) : null;
}

export type Action =
  | {
      verb: "create";
      name: string;
      image: string;
      class: keyof typeof sizes;
      network: string;
      ttl: number;
      start: boolean;
    }
  | { verb: "stop" | "start" | "delete"; id: string; generation: number }
  | { verb: "drain" | "resume"; host: string };

export const labels = {
  start: [
    "Start Cell",
    "Starts a new generation. The lease deadline stays the same.",
    Play,
  ],
  stop: [
    "Stop Cell",
    "Running processes will end. The disk stays allocated and the lease clock keeps running.",
    Square,
  ],
  delete: [
    "Delete Cell",
    "Permanently removes this Cell and its writable disk. Independent snapshots and exports remain.",
    Trash2,
  ],
  drain: [
    "Drain host",
    "Blocks new placements and starts. Existing workloads keep running.",
    Pause,
  ],
  resume: [
    "Resume host",
    "Allows new placements and starts if capacity and health checks pass.",
    Play,
  ],
  create: [
    "Create Cell",
    "The lease begins at creation, even when stopped.",
    Check,
  ],
} as const;

export function actionsFor(fleet: Fleet, page: string, id: string): Action[] {
  if (page === "hosts") {
    const host = fleet.hosts.find((h) => h.host === id);
    return host?.draining === undefined || host.error
      ? []
      : [{ verb: host.draining ? "resume" : "drain", host: id }];
  }
  if (!fleet.cells || page !== "cells") return [];
  const c = fleet.cells.find((c) => c.id === id);
  if (!c || c.generation === undefined || !Number.isSafeInteger(c.generation))
    return [];
  const owner = fleet.hosts.find((h) => h.host === c.host);
  if (!owner || owner.error) return [];
  const target = { id, generation: c.generation };
  if (c.expires_at !== undefined && c.expires_at * 1000 <= Date.now())
    return [];
  if (c.state === "running") return [{ verb: "stop", ...target }];
  if (c.state !== "stopped") return [];
  const actions: Action[] = [{ verb: "delete", ...target }];
  if (owner.accepting) actions.unshift({ verb: "start", ...target });
  return actions;
}

export function current(a: Action, fleet: Fleet) {
  if (a.verb === "create")
    return (
      !!fleet.cells &&
      !fleet.cells.some((c) => c.name === a.name) &&
      fleet.hosts.some((h) => fits(h, a.class))
    );
  return actionsFor(fleet, "host" in a ? "hosts" : "cells", target(a)).some(
    (candidate) =>
      candidate.verb === a.verb &&
      (!("generation" in a) ||
        ("generation" in candidate && a.generation === candidate.generation)),
  );
}

export function Controls({
  actions,
  review,
  disabled,
}: {
  actions: Action[];
  review: (a: Action) => void;
  disabled: boolean;
}) {
  if (!actions.length) return null;
  return (
    <div className="inline controls">
      {actions.map((a) => {
        const [label, , Icon] = labels[a.verb];
        return (
          <button
            key={a.verb}
            className={a.verb === "delete" ? "danger" : ""}
            disabled={disabled}
            onClick={() => review(a)}
          >
            <Icon />
            {label}
          </button>
        );
      })}
    </div>
  );
}

export function target(a: Action) {
  return "id" in a ? a.id : "host" in a ? a.host : a.name;
}
export function Confirm({
  action: a,
  actor,
  cell,
  cancel,
  send,
  disabled,
}: {
  action: Action;
  actor: string;
  cell?: Cell;
  cancel: () => void;
  send: (confirm: string) => void;
  disabled: boolean;
}) {
  const [value, set] = useState("");
  const [title, description, Icon] = labels[a.verb];
  const destructive = a.verb === "delete";
  const name = target(a);
  return (
    <>
      <h2>{title}</h2>
      <div className="inline">
        <ShieldCheck />
        Acting as {actor}
      </div>
      <p>{description}</p>
      <code>
        {cell && (
          <>
            {cell.name} · {cell.host}
            <br />
          </>
        )}
        <span className="identifier">{name}</span>
        {"generation" in a && (
          <>
            <br />
            Generation {a.generation}
          </>
        )}
        {a.verb === "create" && (
          <>
            <br />
            {sizes[a.class][0]} vCPU · {sizes[a.class][1]} MiB ·{" "}
            {sizes[a.class][2]} GiB
            <br />
            {a.class} · {a.image} · Network {a.network}
            <br />
            {a.ttl / 60} min · {a.start ? "Start immediately" : "Leave stopped"}
          </>
        )}
      </code>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (!disabled && (!destructive || value.trim() === name))
            send(destructive ? value.trim() : name);
        }}
      >
        {destructive && (
          <label>
            Type the full Cell ID to confirm deletion
            <input
              autoComplete="off"
              value={value}
              onChange={(e) => set(e.target.value)}
            />
          </label>
        )}
        {disabled && (
          <p role="alert">
            Inventory changed or is unavailable. Close and review the latest
            state.
          </p>
        )}
        <div className="confirm-buttons inline">
          <button type="button" onClick={cancel}>
            {a.verb === "create" ? "Back to edit" : "Cancel"}
          </button>
          <button
            className={destructive ? "danger" : "primary"}
            disabled={disabled || (destructive && value.trim() !== name)}
          >
            <Icon />
            {title}
          </button>
        </div>
      </form>
    </>
  );
}
