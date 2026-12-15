import { useId, useLayoutEffect, useRef, useState } from "react";
import { Clock3, RefreshCw } from "lucide-react";
import { z } from "zod";
import { lifecycleTarget, portalRequest } from "../session";
import type { Cell } from "./workspace";
import "./lifecycle.css";

const epoch = z.int().positive().max(253402300799);
const offer = lifecycleTarget.extend({
  agent: z.string().regex(/^[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?$/),
  expires_at: epoch,
});
type Offer = z.infer<typeof offer>;
const inventory = z
  .strictObject({ observed_at: epoch, offers: z.array(offer).max(8) })
  .refine(
    ({ observed_at, offers }) =>
      new Set(offers.map((o) => o.cell_id)).size === offers.length &&
      offers.every(
        (o, i) =>
          (i === 0 || offers[i - 1].approval_id < o.approval_id) &&
          o.expires_at > observed_at &&
          o.expires_at <= observed_at + 120,
      ),
  );
const confirmation = z.strictObject({
  observed_at: epoch,
  offer,
  result: z.strictObject({
    state: z.enum(["stopped", "running", "deleted"]),
    generation: z.int().positive(),
  }),
});

const actions = {
  stop: {
    title: "Stop",
    label: "stop",
    result: "stopped",
    risk: "Running processes end and unsaved work may be lost. The Cell keeps its disk and quota slot while the lease runs.",
  },
  start: {
    title: "Start",
    label: "start",
    result: "running",
    risk: "A new generation boots from the saved disk and still uses a quota slot. Check the remaining lease before starting work.",
  },
  delete: {
    title: "Delete",
    label: "deletion",
    result: "deleted",
    risk: "Deletion permanently erases the disk and ends the lease. This cannot be undone. Check that the quota slot is free before launching another Cell.",
  },
} as const;

type Props = {
  cell: Cell;
  csrf: string;
  offset: number;
  observe: (seconds: number, started: number) => number;
  freshUntil: number;
  requiresInventory: boolean;
  requireInventory: (notice?: "deleted" | "uncertain") => void;
  refreshing: boolean;
  refresh: () => void;
};
type Approval = { offer: Offer; observedAt: number };
type Screen =
  | {
      kind:
        | "checking"
        | "missing"
        | "expired"
        | "stale"
        | "unavailable"
        | "uncertain";
    }
  | ({ kind: "ready" | "sending" } & Approval)
  | ({ kind: "review"; typed: string } & Approval)
  | { kind: "confirmed"; result: z.infer<typeof confirmation>["result"] };

function invalid({ cell, freshUntil }: Props, o: Offer, now: number) {
  if (o.expires_at <= now) return "expired";
  const { live } = cell;
  if (
    !live ||
    now > freshUntil ||
    live.expires_at <= now ||
    o.agent !== cell.agent ||
    o.cell_id !== cell.id ||
    o.generation !== live.generation ||
    (o.action === "start" && !Number.isSafeInteger(o.generation + 1)) ||
    live.state !== (o.action === "stop" ? "running" : "stopped")
  )
    return "stale";
}

// A restart can take longer than the five-second clock skew. The controller
// stamps a confirmation after the worker replies, so do not add boot time
// to the workspace clock. Keep enforcing the original lease and grant.
const skew = 5500;
const confirmationWindow = 18000;
function checkTime(
  ctx: Props,
  observedAt: number,
  started: number,
  confirm = false,
) {
  const received = performance.now();
  const at = observedAt * 1000;
  if (
    received - started > (confirm ? confirmationWindow : skew) ||
    Math.abs(at - (received + ctx.offset)) > skew
  )
    throw new Error();
  return (
    (received + Math.max(ctx.offset, at - (confirm ? received : started))) /
    1000
  );
}

function verify(reply: z.infer<typeof confirmation>, chosen: Approval) {
  const { offer: sent, observedAt } = chosen;
  const { offer: echoed, result } = reply;
  if (
    reply.observed_at < observedAt ||
    echoed.approval_id !== sent.approval_id ||
    echoed.agent !== sent.agent ||
    echoed.cell_id !== sent.cell_id ||
    echoed.generation !== sent.generation ||
    echoed.action !== sent.action ||
    echoed.expires_at !== sent.expires_at ||
    result.state !== actions[sent.action].result ||
    result.generation !== sent.generation + (sent.action === "start" ? 1 : 0)
  )
    throw new Error();
}

export default function Lifecycle(props: Props) {
  const { cell, offset, requiresInventory, refreshing, refresh } = props;
  const [screen, show] = useState<Screen>({
    kind: requiresInventory ? "stale" : "checking",
  });
  const latest = useRef(props);
  const pending = useRef<{
    controller: AbortController;
    sending: boolean;
  } | null>(null);
  const review = useRef<HTMLButtonElement>(null);
  const risk = useId();
  const now = (performance.now() + offset) / 1000;
  const reason = "offer" in screen && invalid(props, screen.offer, now);

  useLayoutEffect(() => {
    latest.current = props;
  });

  async function request(chosen?: Approval) {
    const ctx = latest.current;
    if (pending.current || ctx.requiresInventory) return;
    const started = performance.now();
    if (chosen) {
      const why = invalid(ctx, chosen.offer, (started + ctx.offset) / 1000);
      if (why) {
        show({ kind: why });
        return;
      }
    }
    const controller = new AbortController();
    pending.current = { controller, sending: !!chosen };
    show(chosen ? { kind: "sending", ...chosen } : { kind: "checking" });
    try {
      const o = chosen?.offer;
      const signal = AbortSignal.any([
        controller.signal,
        AbortSignal.timeout(chosen ? confirmationWindow : skew),
      ]);
      const response = await portalRequest(
        {
          csrf: ctx.csrf,
          lifecycle: o
            ? {
                op: "confirm",
                approval_id: o.approval_id,
                cell_id: o.cell_id,
                generation: o.generation,
                action: o.action,
              }
            : true,
        },
        signal,
      );
      if (response.status !== 200) throw new Error();
      const body: unknown = await response.json();
      signal.throwIfAborted();
      const current = latest.current;
      if (chosen) {
        const reply = confirmation.parse(body);
        verify(reply, chosen);
        const at = checkTime(current, reply.observed_at, started, true);
        if (invalid(current, chosen.offer, at)) throw new Error();
        current.observe(reply.observed_at, performance.now());
        current.requireInventory(
          reply.result.state === "deleted" ? "deleted" : undefined,
        );
        show({ kind: "confirmed", result: reply.result });
        current.refresh();
      } else {
        const sample = inventory.parse(body);
        const at = checkTime(current, sample.observed_at, started);
        current.observe(sample.observed_at, started);
        const match = sample.offers.find((o) => o.cell_id === current.cell.id);
        if (!match) {
          show({ kind: "missing" });
          return;
        }
        const why = invalid(current, match, at);
        show(
          why
            ? { kind: why }
            : { kind: "ready", offer: match, observedAt: sample.observed_at },
        );
      }
    } catch {
      if (controller.signal.aborted) return;
      latest.current.requireInventory(chosen ? "uncertain" : undefined);
      show({ kind: chosen ? "uncertain" : "unavailable" });
    } finally {
      if (pending.current?.controller === controller) pending.current = null;
    }
  }

  // One read per open. Clock ticks and inventory refreshes never fetch offers
  // or replay a confirmation. Discard pending work on close or session change.
  useLayoutEffect(() => {
    let closed = false;
    queueMicrotask(() => {
      if (!closed) void request();
    });
    return () => {
      closed = true;
      const active = pending.current;
      pending.current = null;
      active?.controller.abort();
      if (active?.sending) latest.current.requireInventory("uncertain");
    };
  }, [cell.id, props.csrf]);

  useLayoutEffect(() => {
    if (!reason) return;
    if (screen.kind === "sending") {
      pending.current?.controller.abort();
      pending.current = null;
      latest.current.requireInventory("uncertain");
      show({ kind: "uncertain" });
    } else {
      show({ kind: reason });
    }
  }, [reason, screen.kind]);

  const busy = screen.kind === "checking" || screen.kind === "sending";
  const active = screen.kind === "ready" || screen.kind === "review";
  const canConfirm =
    screen.kind === "review" &&
    (screen.offer.action !== "delete" || screen.typed === cell.name);
  const needsRefresh =
    requiresInventory || (screen.kind === "stale" && !cell.live);
  return (
    <section
      className="cell-lifecycle"
      aria-label="Cell actions"
      aria-busy={busy}
      data-state={screen.kind}
    >
      <div className="lifecycle-heading">
        <h4>Cell actions</h4>
        <button
          type="button"
          disabled={busy || (needsRefresh && refreshing)}
          onClick={() => (needsRefresh ? refresh() : void request())}
        >
          <RefreshCw size={14} aria-hidden="true" />
          {needsRefresh ? "Refresh inventory" : "Check for actions"}
        </button>
      </div>
      {screen.kind === "checking" && <p role="status">Checking approvals…</p>}
      {screen.kind === "missing" && (
        <p role="status">No pending approval for this Cell.</p>
      )}
      {screen.kind === "expired" && (
        <p role="status">Approval expired. Ask {cell.agent} for a new one.</p>
      )}
      {screen.kind === "stale" && (
        <p role="status">
          {cell.remaining === 0
            ? "The lease has expired."
            : !cell.live || requiresInventory
              ? "Refresh inventory to check the current state and lease."
              : "The approval no longer matches this Cell’s state."}{" "}
          Check with your agent, {cell.agent}.
        </p>
      )}
      {active && (
        <div className="lifecycle-offer">
          <span role="timer">
            <Clock3 size={14} aria-hidden="true" />
            Approval expires in {Math.ceil(screen.offer.expires_at - now)}s
          </span>
          {screen.kind === "ready" && (
            <button
              type="button"
              ref={review}
              className="lifecycle-review"
              onClick={() => show({ ...screen, kind: "review", typed: "" })}
            >
              Review {actions[screen.offer.action].label}
            </button>
          )}
        </div>
      )}
      {screen.kind === "review" && (
        <div className="lifecycle-decision" data-action={screen.offer.action}>
          <p id={risk}>
            <strong>
              {actions[screen.offer.action].title} {cell.name}?
            </strong>{" "}
            {actions[screen.offer.action].risk}
          </p>
          {screen.offer.action === "delete" && (
            <label>
              Type the Cell name <code>{cell.name}</code> to delete it.
              <input
                type="text"
                autoFocus
                autoComplete="off"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                value={screen.typed}
                onChange={(e) => show({ ...screen, typed: e.target.value })}
              />
            </label>
          )}
          <div className="lifecycle-buttons">
            <button
              type="button"
              autoFocus={screen.offer.action !== "delete"}
              onClick={() => {
                show({
                  kind: "ready",
                  offer: screen.offer,
                  observedAt: screen.observedAt,
                });
                requestAnimationFrame(() => review.current?.focus());
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              className="lifecycle-confirm"
              aria-describedby={risk}
              disabled={!canConfirm}
              onClick={() => {
                if (!canConfirm) return;
                void request({
                  offer: screen.offer,
                  observedAt: screen.observedAt,
                });
              }}
            >
              Confirm {actions[screen.offer.action].label}
            </button>
          </div>
        </div>
      )}
      {screen.kind === "sending" && (
        <p role="status">Waiting for confirmation…</p>
      )}
      {screen.kind === "confirmed" && (
        <p role="status">
          Cell {screen.result.state} · Generation {screen.result.generation}
          {requiresInventory && refreshing && " · Refreshing inventory…"}
        </p>
      )}
      {(screen.kind === "unavailable" || screen.kind === "uncertain") && (
        <p role="alert">
          {screen.kind === "uncertain"
            ? "The action may have taken effect. We couldn’t confirm the result."
            : "We couldn’t verify the approvals."}{" "}
          Check with your agent, {cell.agent}, before continuing.
        </p>
      )}
    </section>
  );
}
