import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { FileText, Terminal, Copy, Download, Link2 } from "lucide-react";
import {
  states,
  duration,
  elapsed,
  type Report,
  type Detail,
  type Task,
  dateLabel,
  loadDetail,
  Unavailable,
} from "./tasks";

const cleanup = {
  pending: "Cleanup pending",
  verified: "Cell released",
  unconfirmed: "Cleanup unconfirmed",
  not_needed: "No cleanup needed",
};
function CopyText({ text, link = false }: { text: string; link?: boolean }) {
  const [receipt, setReceipt] = useState<{ text: string; message: string }>();
  const message = receipt?.text === text ? receipt.message : undefined;
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setReceipt({ text, message: "Copied" });
    } catch {
      setReceipt({
        text,
        message: link
          ? "Copy the address from your browser."
          : "Select the log to copy it manually.",
      });
    }
  }
  return (
    <div className="actions">
      <button onClick={copy}>
        <Copy size={14} />
        <span aria-live="polite">
          {message === "Copied"
            ? message
            : link
              ? "Copy task link"
              : "Copy log"}
        </span>
      </button>
      {message && message !== "Copied" && <span role="status">{message}</span>}
    </div>
  );
}

function RunningOutput({
  step,
  log,
  updated,
  standalone,
}: {
  step: string;
  log?: string;
  updated?: number;
  standalone: boolean;
}) {
  const area = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    const box = area.current;
    if (box && follow.current) box.scrollTop = box.scrollHeight;
  }, [log]);
  return (
    <section className="runningOutput">
      <div className="outputHeading">
        <h2>
          <Terminal size={16} aria-hidden="true" />
          Latest output
        </h2>
        {log && <CopyText text={log} />}
      </div>
      {standalone && <code>{step}</code>}
      {log && (
        <div className="logNote">
          Up to 1,024 characters{updated && <> · {elapsed(updated)}</>}
        </div>
      )}
      {log ? (
        <pre
          ref={area}
          role="region"
          aria-label={"Latest output from " + step}
          dir="ltr"
          tabIndex={0}
          onScroll={({ currentTarget: box }) => {
            follow.current =
              box.scrollHeight - box.clientHeight - box.scrollTop < 4;
          }}
        >
          {log}
        </pre>
      ) : (
        <p>Waiting for output.</p>
      )}
    </section>
  );
}

function saveText(name: string, text: string) {
  const href = URL.createObjectURL(
    new Blob([text], { type: "text/plain;charset=utf-8" }),
  );
  const link = document.createElement("a");
  link.href = href;
  const safe = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(name)
    ? name
    : "result";
  link.download = safe.endsWith(".txt") ? safe : safe + ".txt";
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function Timeline({ events }: { events: NonNullable<Detail["events"]> }) {
  const deduped = events.filter((e, i) => {
    if (i === 0) return true;
    const prev = events[i - 1];
    return !(
      prev.at === e.at &&
      prev.state === e.state &&
      prev.step === e.step &&
      prev.cleanup === e.cleanup &&
      prev.cancel_request === e.cancel_request
    );
  });
  return (
    <section>
      <h2>History</h2>
      <ol className="timeline">
        {deduped.map((e, i) => (
          <li key={i}>
            <time
              dateTime={new Date(e.at * 1000).toISOString()}
              title={dateLabel(e.at)}
            >
              {new Date(e.at * 1000).toLocaleTimeString(undefined, {
                hour: "numeric",
                minute: "2-digit",
                second: "2-digit",
              })}
            </time>
            <span>
              {e.cancel_request ? "Stop requested" : states[e.state]}
              {e.step && (
                <>
                  {" "}
                  · <code>{e.step}</code>
                </>
              )}
              {e.cleanup !== "pending" && <> · {cleanup[e.cleanup]}</>}
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}

function Results({ report: r }: { report: Report }) {
  return (
    <>
      {r.failure && <p className="warning">{r.failure}</p>}
      {r.steps.length > 0 && (
        <section>
          <h2>Steps</h2>
          {r.steps.map((s, i) => (
            <details key={i}>
              <summary>
                <Terminal size={16} aria-hidden="true" />
                <code>{s.script}</code>
                <span className={s.exit_code === 0 ? "ok" : "warning"}>
                  {s.exit_code === 0
                    ? "Passed"
                    : s.exit_code === null
                      ? r.cancelled
                        ? "Interrupted"
                        : "Unconfirmed"
                      : "Exit " + s.exit_code}
                </span>
              </summary>
              {s.log ? (
                <>
                  <pre dir="ltr">{s.log}</pre>
                  <CopyText text={s.log} />
                </>
              ) : (
                <p>No output recorded.</p>
              )}
            </details>
          ))}
        </section>
      )}
      {(r.artifacts.length > 0 || r.missing.length > 0) && (
        <section>
          <h2>Results</h2>
          {r.artifacts.map((a) => (
            <details key={a.name}>
              <summary>
                <FileText size={16} aria-hidden="true" />
                <code>{a.name}</code>
                <span>{a.size.toLocaleString()} bytes</span>
              </summary>
              {a.text === null ? (
                <p>No inline preview available.</p>
              ) : a.text === "" ? (
                <p>This file is empty.</p>
              ) : (
                <pre dir="ltr">{a.text}</pre>
              )}
              {a.text !== null && (
                <div className="actions">
                  <button onClick={() => saveText(a.name, a.text ?? "")}>
                    <Download size={14} />
                    Save text
                  </button>
                </div>
              )}
              <p className="hash">
                SHA-256 <code>{a.sha256}</code>
              </p>
            </details>
          ))}
          {r.missing.map((a) => (
            <p key={a.name} className="warning">
              <code>{a.name}</code> · {a.reason}
            </p>
          ))}
        </section>
      )}
    </>
  );
}

function Body({ task: t, standalone }: { task: Detail; standalone: boolean }) {
  return (
    <>
      <div className="facts">
        <span>
          Submitted <strong>{dateLabel(t.created_at)}</strong>
        </span>
        <span>
          Last update <strong>{dateLabel(t.updated_at)}</strong>
        </span>
        <span>
          Elapsed <strong>{duration(t)}</strong>
        </span>
        <span>
          Environment <strong>{cleanup[t.cleanup]}</strong>
        </span>
      </div>
      {t.cancel_requested && t.state === "unconfirmed" && (
        <p className="warning">
          Stop requested. Ask your operator to verify the result before
          retrying.
        </p>
      )}
      {t.cancel_requested && t.state === "running" && (
        <p role="status">
          Stop requested. Waiting for the executor to confirm cleanup.
        </p>
      )}
      {t.cancel_requested &&
        (t.state === "succeeded" || t.state === "failed") && (
          <p>The task finished before the executor could stop it.</p>
        )}
      {t.state === "running" && t.step && (
        <RunningOutput
          key={`${t.step}-${t.events?.filter((event) => !event.cancel_request).length ?? 0}`}
          step={t.step}
          log={t.live_log}
          standalone={standalone}
          updated={t.cancel_requested ? undefined : t.updated_at}
        />
      )}
      {!t.report_expired && t.report?.cleanup_error && (
        <p className="warning">{t.report.cleanup_error}</p>
      )}
      {t.report_expired ? (
        <p>The report has expired. Task history is still available.</p>
      ) : t.report ? (
        <Results report={t.report} />
      ) : t.state === "running" && (t.step || t.cancel_requested) ? null : (
        <p>
          {t.state === "running" || t.state === "queued"
            ? "Waiting for a report."
            : t.state === "unconfirmed"
              ? t.cleanup === "not_needed"
                ? "Execution stopped before launch."
                : "No verified report was received. Ask your operator to check the executor journal before retrying."
              : "No report available."}
        </p>
      )}
      {t.events && t.events.length > 0 && <Timeline events={t.events} />}
      {standalone ? (
        <CopyText link text={location.origin + "/work#task/" + t.task_id} />
      ) : (
        <div className="actions">
          <a href={"#task/" + t.task_id}>
            <Link2 size={15} />
            Task link
          </a>
        </div>
      )}
      <details className="technical">
        <summary>Technical details</summary>
        <dl>
          <dt>Task ID</dt>
          <dd>{t.task_id}</dd>
          <dt>Revision</dt>
          <dd>{t.revision}</dd>
          {!t.report_expired && t.report && (
            <>
              <dt>Cell ID</dt>
              <dd>{t.report.cell_id}</dd>
              <dt>Generation</dt>
              <dd>{t.report.generation}</dd>
            </>
          )}
        </dl>
      </details>
    </>
  );
}
export function TaskDetails({
  id,
  summary,
  csrf,
}: {
  id: string;
  summary?: Task;
  csrf: string;
}) {
  const client = useQueryClient();
  const detail = useQuery<Detail | null>({
    queryKey: ["task", id],
    refetchInterval: ({ state }) => {
      if (state.data === null) return false;
      const status = state.data?.state;
      if (status === "running") return 5000;
      if (!status || status === "queued" || status === "unconfirmed")
        return 15000;
      return 60000;
    },
    queryFn: ({ signal }) => loadDetail(id, csrf, signal),
  });
  const latest = detail.data;
  // List and detail poll independently. A completed list row must never
  // display an old running snapshot, even within the same timestamp second.
  const behind =
    summary &&
    latest &&
    (summary.updated_at > latest.updated_at ||
      (latest.state === "queued" && summary.state !== "queued") ||
      (latest.state === "running" &&
        summary.state === "running" &&
        summary.updated_at === latest.updated_at &&
        (summary.step !== latest.step ||
          (summary.cancel_requested && !latest.cancel_requested))) ||
      (latest.state === "running" &&
        summary.state !== "queued" &&
        summary.state !== "running"));
  const sameScript =
    latest?.state === "running" &&
    summary?.state === "running" &&
    latest.step === summary.step;
  const hideSnapshot = behind && !sameScript;
  const refresh = detail.refetch;
  useEffect(() => {
    if (behind) void refresh();
  }, [
    behind,
    refresh,
    summary?.updated_at,
    summary?.state,
    summary?.step,
    summary?.cancel_requested,
  ]);
  useEffect(() => {
    if (
      summary?.state === "running" &&
      latest &&
      latest.state !== "running" &&
      latest.state !== "queued"
    )
      void client.invalidateQueries({ queryKey: ["tasks"] });
  }, [client, summary?.state, latest?.state]);
  const stale =
    !hideSnapshot &&
    detail.isError &&
    latest &&
    detail.error instanceof Unavailable &&
    detail.error.status >= 500;
  return (
    <div className="detail">
      {detail.isPending ? (
        <p role="status">Loading task…</p>
      ) : latest === null ? (
        <div role="alert">This task is no longer available.</div>
      ) : detail.isError && !stale ? (
        <div role="alert">
          We couldn’t load this task.{" "}
          <button onClick={() => detail.refetch()}>Try again</button>
        </div>
      ) : hideSnapshot || !latest ? (
        <p role="status">Updating task…</p>
      ) : (
        <>
          {stale && (
            <p role="alert" className="warning">
              Update failed. Showing the last available task details.
            </p>
          )}
          {!summary && (
            <div className="linkedHeading">
              <h1>{latest.project}</h1>
              <p>
                {states[latest.state]} · {latest.agent} ·{" "}
                <code>{latest.revision.slice(0, 8)}</code>
              </p>
            </div>
          )}
          <Body task={latest} standalone={!summary} />
        </>
      )}
    </div>
  );
}
