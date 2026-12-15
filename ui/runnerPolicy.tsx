import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronRight, RefreshCw, SlidersHorizontal } from "lucide-react";
import { z } from "zod";
import { validName } from "./model";
import { api } from "./session";
import "./runnerPolicy.css";

const label = z.string().refine((s) => validName(s) && s !== "operator");
const limit = z.int().min(1).max(8);
const counts = {
  maximum: limit,
  quota: limit,
  paused: z.boolean(),
  used: z.int().min(0).max(8),
};
const runner = z
  .strictObject({
    name: label,
    owner: label,
    network: z.enum(["none", "internet", "project"]),
    ...counts,
    revision: z.int().nonnegative(),
  })
  .refine((r) => r.name !== r.owner && r.quota <= r.maximum)
  .readonly();
const entry = z
  .strictObject({
    runner: label,
    revision: z.int().positive(),
    at: z.int().positive(),
    by: label,
    previous_quota: limit,
    previous_paused: z.boolean(),
    ...counts,
  })
  .refine(
    (h) =>
      h.quota <= h.maximum &&
      h.previous_quota <= h.maximum &&
      h.used <= h.quota &&
      (h.previous_quota !== h.quota || h.previous_paused !== h.paused),
  );
const policy = z
  .strictObject({
    observed_at: z.int().positive(),
    runners: z.array(runner).max(32),
    history: z.array(entry).max(20),
  })
  .refine(
    ({ runners, history, observed_at }) =>
      runners.every((r, i) => !i || runners[i - 1].name < r.name) &&
      history.every(
        (h, i) =>
          h.at <= observed_at && (!i || history[i - 1].revision > h.revision),
      ),
  );

type Runner = z.infer<typeof runner>;
type Policy = z.infer<typeof policy>;
type Settings = Pick<Runner, "quota" | "paused">;
type Change = Settings & { observed_at: number; runner: Runner };
type Snapshot = Policy & { deadline: number; attempts: number };
type View =
  | { kind: "closed" | "loading" | "saving" }
  | { kind: "error"; message: string }
  | {
      kind: "ready";
      data: Snapshot;
      selected?: Runner;
      review?: Change;
      restore?: number;
      saved?: boolean;
    };

const lifetime = 30_000;
const expired =
  "This policy is out of date. Refresh to check current reservations.";

function remaining(data: Snapshot) {
  const age = Date.now() - data.observed_at * 1000;
  return age < 0
    ? 0
    : Math.min(lifetime - age, data.deadline - performance.now());
}

function quotaError(r: Runner, quota: number) {
  if (r.used > r.maximum)
    return "Reservations exceed the maximum. Wait for slots to open up.";
  if (!Number.isInteger(quota) || quota < 1 || quota > r.maximum)
    return `Enter a whole number from ${Math.max(1, r.used)} to ${r.maximum}.`;
  if (quota < r.used) return `The quota must cover all ${r.used} reservations.`;
}

function canChange(r: Runner, next: Settings) {
  return (
    !quotaError(r, next.quota) &&
    (next.quota !== r.quota || next.paused !== r.paused)
  );
}

function acknowledged(data: Policy, change: Change, principal: string) {
  const before = change.runner;
  const after = data.runners.find((r) => r.name === before.name);
  if (!after || after.revision <= before.revision) return false;
  const logged = data.history[0];
  if (!logged || logged.revision !== after.revision) return false;
  return (
    data.observed_at >= change.observed_at &&
    after.owner === before.owner &&
    after.network === before.network &&
    after.maximum === before.maximum &&
    after.used === before.used &&
    after.quota === change.quota &&
    after.paused === change.paused &&
    logged.by === principal &&
    logged.at === data.observed_at &&
    logged.runner === before.name &&
    logged.previous_quota === before.quota &&
    logged.previous_paused === before.paused &&
    logged.maximum === before.maximum &&
    logged.used === before.used &&
    logged.quota === change.quota &&
    logged.paused === change.paused
  );
}

// The portal counts dispatches for this login. A fresh page has no
// acknowledgement, so it must check history if the count is nonzero.
let pendingInMemory = false;
let reviewedAttempts = 0;

function Time({ seconds }: { seconds: number }) {
  const date = new Date(seconds * 1000);
  return <time dateTime={date.toISOString()}>{date.toLocaleString()}</time>;
}

function Freshness({ data, expire }: { data: Snapshot; expire: () => void }) {
  const [seconds, setSeconds] = useState(() =>
    Math.ceil(remaining(data) / 1000),
  );
  useEffect(() => {
    let timer: number | undefined;
    const tick = () => {
      window.clearTimeout(timer);
      const ms = Math.ceil(remaining(data));
      if (ms <= 0) return expire();
      setSeconds(Math.ceil(ms / 1000));
      timer = window.setTimeout(tick, ms % 1000 || 1000);
    };
    tick();
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, [data, expire]);
  return (
    <small>
      Checked <Time seconds={data.observed_at} /> · Valid for {seconds}s
    </small>
  );
}

function Edit({
  selected,
  review,
}: {
  selected: Runner;
  review: (next: Settings) => void;
}) {
  const [value, setValue] = useState(String(selected.quota));
  const [paused, setPaused] = useState(selected.paused);
  const quota = /^[1-8]$/.test(value) ? Number(value) : NaN;
  const issue = quotaError(selected, quota);
  const blocked = selected.used > selected.maximum;
  return (
    <>
      <div className="policyFields">
        <label>
          Quota
          <input
            type="number"
            name="quota"
            min={Math.max(1, selected.used)}
            max={selected.maximum}
            step={1}
            value={value}
            disabled={blocked}
            aria-invalid={!!issue}
            aria-describedby="policy-hint"
            onChange={(e) => setValue(e.currentTarget.value)}
          />
        </label>
        <label className="policyPause">
          <input
            type="checkbox"
            name="paused"
            checked={paused}
            disabled={blocked}
            aria-describedby="policy-hint"
            onChange={(e) => setPaused(e.currentTarget.checked)}
          />
          Pause new allocations
        </label>
      </div>
      <small
        id="policy-hint"
        className={issue ? "warn" : ""}
        aria-live="polite"
      >
        {issue ??
          "Pausing blocks new Cells only. Existing reservations stay in place. Clear the box to resume."}
      </small>
      <button
        type="button"
        className="primary"
        disabled={!canChange(selected, { quota, paused })}
        onClick={() => review({ quota, paused })}
      >
        Review change
      </button>
    </>
  );
}

function History({
  data,
  restore,
}: {
  data: Policy;
  restore?: (r: Runner, previous: Settings, revision: number) => void;
}) {
  if (!data.history.length) return <small>No changes recorded.</small>;
  return (
    <ol
      className="list policyHistory"
      aria-label="Runner policy history"
      tabIndex={0}
    >
      {data.history.map((h) => {
        const current = data.runners.find((r) => r.name === h.runner);
        const previous = { quota: h.previous_quota, paused: h.previous_paused };
        return (
          <li key={h.revision}>
            <div className="grow">
              <strong>
                {h.runner} · Revision {h.revision}
              </strong>
              <span>
                Quota {previous.quota}
                {previous.quota !== h.quota && ` → ${h.quota}`} ·{" "}
                {previous.paused !== h.paused &&
                  (previous.paused ? "Paused → " : "Enabled → ")}
                {h.paused ? "Paused" : "Enabled"}
              </span>
              <small>
                {h.used} reserved · Maximum {h.maximum}
              </small>
              <small>
                <Time seconds={h.at} /> · {h.by}
              </small>
            </div>
            {restore && current && canChange(current, previous) && (
              <button
                type="button"
                aria-label={`Restore ${h.runner} settings before revision ${h.revision}`}
                onClick={() => restore(current, previous, h.revision)}
              >
                Restore…
              </button>
            )}
          </li>
        );
      })}
    </ol>
  );
}

function Review({
  change,
  restore,
  cancel,
  confirm,
}: {
  change: Change;
  restore?: number;
  cancel: () => void;
  confirm: () => void;
}) {
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => title.current?.focus(), []);
  const before = change.runner;
  return (
    <div className="policyReview" role="group" aria-labelledby="policy-review">
      <h3 id="policy-review" ref={title} tabIndex={-1}>
        {restore ? "Review restore" : "Review change"} for {before.name}
      </h3>
      {restore && (
        <p>
          Apply the settings from before revision {restore} as a new change.
        </p>
      )}
      <p id="policy-quota-change">
        {change.quota === before.quota
          ? `Quota stays at ${before.quota}.`
          : `Quota changes from ${before.quota} to ${change.quota}.`}
      </p>
      <p id="policy-allocation-change">
        {change.paused === before.paused
          ? `New allocations stay ${change.paused ? "paused" : "enabled"}.`
          : change.paused
            ? "Pause new allocations."
            : "Resume new allocations."}
      </p>
      <small>Existing Cells and reservations stay in place.</small>
      <div className="inline">
        <button type="button" onClick={cancel}>
          Cancel
        </button>
        <button
          type="button"
          className="primary"
          aria-describedby="policy-quota-change policy-allocation-change"
          onClick={confirm}
        >
          Confirm change
        </button>
      </div>
    </div>
  );
}

export function RunnerPolicy({ principal }: { principal: string }) {
  const [view, setView] = useState<View>({ kind: "closed" });
  const [checkHistory, setCheckHistory] = useState(pendingInMemory);
  const active = useRef<AbortController | null>(null);
  const body = useRef<HTMLDivElement>(null);
  const picker = useRef<HTMLSelectElement>(null);
  const refresh = useRef<HTMLButtonElement>(null);
  const ready = view.kind === "ready" ? view : undefined;
  const selected = ready?.selected;
  const review = ready?.review;
  const data = ready?.data;
  const open = view.kind !== "closed";
  const busy = view.kind === "loading" || view.kind === "saving";

  function requireHistory(required: boolean) {
    setCheckHistory(required);
    pendingInMemory = required;
  }

  useEffect(() => () => active.current?.abort(), []);

  const expire = useCallback(() => {
    if (body.current?.contains(document.activeElement))
      refresh.current?.focus();
    setView((v) =>
      v.kind === "ready" && v.data === data
        ? { kind: "error", message: expired }
        : v,
    );
  }, [data]);

  function fresh() {
    if (!data || active.current) return false;
    if (remaining(data) > 0) return true;
    expire();
    return false;
  }

  async function request(change?: Change) {
    if (busy || active.current) return;
    if (
      change &&
      (checkHistory ||
        change !== review ||
        change.runner !== selected ||
        !canChange(change.runner, change) ||
        !fresh())
    )
      return;

    const controller = new AbortController();
    active.current = controller;
    if (change) {
      requireHistory(true);
      refresh.current?.focus();
    }
    setView({ kind: change ? "saving" : "loading" });
    const started = performance.now();
    try {
      const signal = AbortSignal.any([
        controller.signal,
        AbortSignal.timeout(10_000),
      ]);
      const options: RequestInit = change
        ? {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(change),
          }
        : { method: "GET" };
      const response = await api("runner-policy", { ...options, signal });
      signal.throwIfAborted();
      if (response.status === 409) {
        requireHistory(true);
        setView({
          kind: "error",
          message:
            "The policy or reservations changed. Refresh and review the change history.",
        });
        return;
      }
      if (!response.ok) throw new Error();
      const count = response.headers.get("x-cells-policy-attempts");
      if (
        !count ||
        !/^(0|[1-9][0-9]{0,9})$/.test(count) ||
        Number(count) > 0xffffffff
      )
        throw new Error();
      const attempts = Number(count);
      const result = policy.parse(await response.json());
      signal.throwIfAborted();
      // Count at least the time in flight. A wall clock correction must
      // never extend the lifetime of a policy already on screen.
      const age = Date.now() - result.observed_at * 1000;
      const snapshot = {
        ...result,
        attempts,
        deadline: Math.min(started, performance.now() - age) + lifetime,
      };
      if (remaining(snapshot) <= 0) {
        if (change) throw new Error();
        setView({ kind: "error", message: expired });
        return;
      }
      if (change) {
        if (
          attempts !== reviewedAttempts + 1 ||
          !acknowledged(result, change, principal)
        )
          throw new Error();
        reviewedAttempts = attempts;
        requireHistory(false);
      } else if (attempts !== reviewedAttempts) {
        requireHistory(true);
      }
      const name = change?.runner.name ?? selected?.name;
      setView({
        kind: "ready",
        data: snapshot,
        selected:
          result.runners.find((r) => r.name === name) ?? result.runners[0],
        saved: !!change,
      });
    } catch {
      if (controller.signal.aborted) return;
      setView({
        kind: "error",
        message: change
          ? "The change may have taken effect. Refresh and review the change history before making another change."
          : "Could not verify runner policy. Refresh to try again.",
      });
    } finally {
      if (active.current === controller) active.current = null;
    }
  }

  function preview(r: Runner, next: Settings, restore?: number) {
    if (!data || checkHistory || !canChange(r, next) || !fresh()) return;
    setView({
      kind: "ready",
      data,
      selected: r,
      restore,
      review: {
        observed_at: data.observed_at,
        runner: r,
        quota: next.quota,
        paused: next.paused,
      },
    });
  }

  function cancel() {
    if (!data || !fresh()) return;
    setView({ kind: "ready", data, selected });
    // Wait until the picker has been re-enabled.
    requestAnimationFrame(() => picker.current?.focus());
  }

  return (
    <section
      className="panel runnerPolicy"
      aria-labelledby="panel-runner-policy"
      data-state={
        review ? "review" : ready && checkHistory ? "history" : view.kind
      }
      onKeyDown={(e) => {
        if (review && e.key === "Escape") cancel();
      }}
    >
      <div className="panel-head">
        <h2>
          <button
            type="button"
            id="panel-runner-policy"
            aria-expanded={open}
            aria-controls="runner-policy-body"
            disabled={view.kind === "saving"}
            onClick={() => {
              if (!open) return void request();
              active.current?.abort();
              active.current = null;
              setView({ kind: "closed" });
            }}
          >
            <SlidersHorizontal aria-hidden="true" />
            Runner policy
            <ChevronRight aria-hidden="true" />
          </button>
        </h2>
        {open && (
          <button
            type="button"
            className="policyRefresh"
            aria-label="Refresh runner policy"
            title="Refresh runner policy"
            ref={refresh}
            aria-disabled={busy}
            onClick={() => void request()}
          >
            <RefreshCw aria-hidden="true" className={busy ? "spin" : ""} />
            Refresh
          </button>
        )}
      </div>
      <div id="runner-policy-body" ref={body} hidden={!open}>
        {busy && (
          <p role="status">
            {view.kind === "saving"
              ? "Saving change…"
              : "Checking runner policy…"}
          </p>
        )}
        {view.kind === "error" && <p role="alert">{view.message}</p>}
        {ready && data && (
          <>
            <Freshness data={data} expire={expire} />
            {ready.saved && selected && (
              <p className="good" role="status">
                Updated {selected.name} to revision {selected.revision}.
              </p>
            )}
            {selected ? (
              <>
                <label className="policyPicker">
                  Runner
                  <select
                    name="runner"
                    ref={picker}
                    value={selected.name}
                    title={selected.name}
                    disabled={!!review}
                    onChange={(e) => {
                      const name = e.currentTarget.value;
                      const r = data.runners.find((r) => r.name === name);
                      if (r && !review && fresh())
                        setView({ kind: "ready", data, selected: r });
                    }}
                  >
                    {data.runners.map((r) => (
                      <option key={r.name} value={r.name}>
                        {r.name}
                      </option>
                    ))}
                  </select>
                </label>
                <small>
                  Owner {selected.owner} · Network {selected.network} · Revision{" "}
                  {selected.revision}
                </small>
                <div className="policySummary">
                  <span className={`tag ${selected.paused ? "warn" : "good"}`}>
                    {selected.paused ? "Paused" : "Enabled"}
                  </span>
                  <span>
                    {selected.used} reserved · Quota {selected.quota} · Maximum{" "}
                    {selected.maximum}
                  </span>
                </div>
                {review ? (
                  <Review
                    change={review}
                    restore={ready.restore}
                    cancel={cancel}
                    confirm={() => void request(review)}
                  />
                ) : (
                  !checkHistory && (
                    <Edit
                      key={selected.name}
                      selected={selected}
                      review={(next) => preview(selected, next)}
                    />
                  )
                )}
              </>
            ) : (
              <p>No runners are configured.</p>
            )}
            {checkHistory ? (
              <>
                <p className="warn" role="status">
                  Review the current settings and change history before making
                  another change.
                </p>
                <History data={data} />
                <button
                  type="button"
                  onClick={() => {
                    if (!fresh()) return;
                    reviewedAttempts = data.attempts;
                    requireHistory(false);
                    (picker.current ?? refresh.current)?.focus();
                  }}
                >
                  I reviewed the history
                </button>
              </>
            ) : (
              !review && (
                <details>
                  <summary>
                    Change history{" "}
                    <span aria-hidden="true">({data.history.length})</span>
                  </summary>
                  <History data={data} restore={preview} />
                </details>
              )
            )}
          </>
        )}
      </div>
    </section>
  );
}
