import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { FileText, Terminal, Copy, Download, Link2 } from "lucide-react";
import {
  states,
  duration,
  type Report,
  type Detail,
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
  const [message, setMessage] = useState("");
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setMessage("Copied");
    } catch {
      setMessage(
        link
          ? "Copy the address from your browser."
          : "Select the log to copy it manually.",
      );
    }
  }
  return (
    <div className="actions">
      <button onClick={copy}>
        <Copy size={14} />
        {link ? "Copy task link" : "Copy log"}
      </button>
      <span role="status">{message}</span>
    </div>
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
  return (
    <section>
      <h2>History</h2>
      <ol className="timeline">
        {events.map((e, i) => (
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
              {states[e.state]}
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
                <Terminal size={16} />
                <code>{s.script}</code>
                <span className={s.exit_code === 0 ? "ok" : "warning"}>
                  {s.exit_code === 0
                    ? "Passed"
                    : s.exit_code === null
                      ? "Unconfirmed"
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
                <FileText size={16} />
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
      {t.state === "running" && t.step && (
        <p className="runningStep">
          Running <code>{t.step}</code>
        </p>
      )}
      {!t.report_expired && t.report?.cleanup_error && (
        <p className="warning">{t.report.cleanup_error}</p>
      )}
      {t.report_expired ? (
        <p>The report has expired. Task history is still available.</p>
      ) : t.report ? (
        <Results report={t.report} />
      ) : (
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
  updated,
  csrf,
}: {
  id: string;
  updated?: number;
  csrf: string;
}) {
  const detail = useQuery<Detail>({
    queryKey: ["task", id],
    refetchInterval: ({ state }) =>
      !state.data ||
      ["running", "queued", "unconfirmed"].includes(state.data.state)
        ? 15000
        : 60000,
    queryFn: ({ signal }) => loadDetail(id, csrf, signal),
  });
  const latest = detail.data?.updated_at;
  const refresh = detail.refetch;
  useEffect(() => {
    if (updated !== undefined && latest !== undefined && updated > latest)
      void refresh();
  }, [updated, latest, refresh]);
  return (
    <div className="detail">
      {detail.isPending ? (
        <p role="status">Loading task…</p>
      ) : detail.isError ? (
        <div role="alert">
          {detail.error instanceof Unavailable &&
          detail.error.status === 404 ? (
            "This task is no longer available."
          ) : (
            <>
              We couldn’t load this task.{" "}
              <button onClick={() => detail.refetch()}>Try again</button>
            </>
          )}
        </div>
      ) : (
        <>
          {updated === undefined && (
            <div className="linkedHeading">
              <h1>{detail.data.project}</h1>
              <p>
                {states[detail.data.state]} · {detail.data.agent} ·{" "}
                <code>{detail.data.revision.slice(0, 8)}</code>
              </p>
            </div>
          )}
          <Body task={detail.data} standalone={updated === undefined} />
        </>
      )}
    </div>
  );
}
