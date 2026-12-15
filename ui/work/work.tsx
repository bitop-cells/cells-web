import { linkedTask } from "./returnLink";
import { Workspace, Navigation, section } from "./workspace";
import { Spaces } from "../space";
import { portalRequest } from "../session";
import { useState, useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot,
  ArrowLeft,
  ChevronDown,
  CircleAlert,
  CircleCheck,
  CircleDashed,
  Clock3,
  FolderOpen,
  History,
  GitCommitHorizontal,
  LogOut,
  Moon,
  RefreshCw,
  Search,
  Sun,
  Timer,
  X,
  CircleMinus,
} from "lucide-react";
import { Brand, SessionExpiryBanner } from "./brand";
import { TaskDetails } from "./detail";
import { Rail } from "./rail";
import {
  type Task,
  Unavailable,
  type Filter,
  type Session,
  session,
  group,
  groups,
  states,
  dateLabel,
  elapsed,
  matches,
  loadTasks,
  duration,
  facets,
  submissionLabel,
} from "./tasks";
import { type Snapshot, describe, extend, snapshotTime } from "./snapshot";

// A history snapshot replaces the live page until the reader goes back.
type Archive = {
  snapshot?: Snapshot;
  busy: boolean;
  failed: boolean;
  restore: { filter: Filter; search: string; project: string | null };
};

const glyphs = {
  queued: Clock3,
  running: CircleDashed,
  failed: CircleAlert,
  succeeded: CircleCheck,
  cancelled: CircleMinus,
  unconfirmed: CircleAlert,
};
const sections = ["attention", "active", "finished"] as const;
const emptyTitles = {
  attention: "Nothing needs attention",
  active: "No tasks in progress",
  finished: "No finished tasks",
};

function Summary({ tasks, scope }: { tasks: Task[]; scope: string }) {
  const attention = tasks.filter((t) => group(t) === "attention").length;
  const active = tasks.filter((t) => group(t) === "active").length;
  if (!tasks.length) return <>Tasks from your agents will appear here.</>;
  const parts = [];
  if (attention)
    parts.push(
      `${attention} ${attention === 1 ? "task needs" : "tasks need"} attention`,
    );
  if (active)
    parts.push(
      `${active} ${active === 1 ? "task is" : "tasks are"} in progress`,
    );
  if (!parts.length)
    return (
      <>
        {scope ? `Nothing needs attention${scope}.` : "You’re all caught up."}
      </>
    );
  return (
    <>
      {parts.join(" and ")}
      {scope}.
    </>
  );
}

function Row({
  task: t,
  open,
  solo,
  csrf,
  frozen,
  toggle,
}: {
  task: Task;
  open: boolean;
  solo: boolean;
  csrf: string;
  frozen?: string;
  toggle: () => void;
}) {
  const Icon = glyphs[t.state];
  const submitted = "Submitted " + submissionLabel(t.created_at);
  const settled =
    t.state === "succeeded" || t.state === "failed" || t.state === "cancelled";
  return (
    <li className="row" data-state={t.state}>
      <button className="task" aria-expanded={open} onClick={toggle}>
        <span className="stateIcon">
          <Icon size={17} />
        </span>
        <span className="description">
          <strong>{solo ? submitted : t.project}</strong>
          <span className="byline">
            <span>
              <Bot size={15} />
              {t.agent}
            </span>
            <span>
              <GitCommitHorizontal size={15} />
              <code>{t.revision.slice(0, 8)}</code>
            </span>
            {t.step && t.state !== "running" && <span>{t.step}</span>}
            {!solo && <span>{submitted}</span>}
          </span>
          {t.state === "running" && (
            <span className="runningStep">
              {t.cancel_requested ? (
                "Stop requested"
              ) : t.step ? (
                <>
                  Running <code>{t.step}</code>
                </>
              ) : (
                "Starting up"
              )}{" "}
              · {duration(t)} elapsed
            </span>
          )}
          {t.cleanup === "unconfirmed" && (
            <span className="warning">Cleanup unconfirmed</span>
          )}
        </span>
        <span className="status">{states[t.state]}</span>
        <span className="when">
          {settled && (
            <span className="took" title="Duration">
              <Timer size={13} aria-hidden="true" />
              {duration(t)}
            </span>
          )}
          <time
            title={"Updated " + dateLabel(t.updated_at)}
            dateTime={new Date(t.updated_at * 1000).toISOString()}
          >
            {elapsed(t.updated_at)}
          </time>
        </span>
        <ChevronDown className="chevron" size={18} />
      </button>
      {open && frozen && (
        <p className="liveNote">
          Live details below. The row above is from the {frozen} snapshot.
        </p>
      )}
      {open && <TaskDetails id={t.task_id} summary={t} csrf={csrf} />}
    </li>
  );
}

export function Work({
  me,
  deadline,
  onRenew,
  signOut,
}: {
  me: Session;
  deadline: number;
  onRenew: () => Promise<{ ok: boolean; error?: string }>;
  signOut: () => void;
}) {
  const [page, setPage] = useState(section);
  const [theme, setTheme] = useState<"light" | "dark" | null>(null);
  useEffect(() => {
    if (theme) {
      document.documentElement.dataset.theme = theme;
    } else {
      delete document.documentElement.dataset.theme;
    }
  }, [theme]);
  const prefersDark =
    typeof matchMedia === "function" &&
    matchMedia("(prefers-color-scheme: dark)").matches;
  const dark = theme ? theme === "dark" : prefersDark;
  // Survive navigation to Tasks and back, but never carry a clock across logins.
  const [serverOffset, setServerOffset] = useState(0);
  const [linked, setLinked] = useState(linkedTask);
  useEffect(() => {
    const navigate = () => {
      setPage(section());
      setLinked(linkedTask());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  const [history, setHistory] = useState<string[]>([]);
  const before = history.at(-1);
  const [archive, setArchive] = useState<Archive | null>(null);
  const tasks = useQuery({
    // History replaces the live list, but session expiry still applies.
    enabled: page === "tasks" && !linked && !archive,
    queryKey: ["tasks", before],
    queryFn: ({ signal }) => loadTasks(me.csrf, signal, before),
  });
  useQuery({
    enabled: Boolean(archive),
    queryKey: ["history-session"],
    retry: false,
    networkMode: "always",
    queryFn: async ({ signal }) => {
      const response = await portalRequest("session", signal);
      if (!response.ok) throw new Unavailable(response.status);
      const current = session.safeParse(await response.json());
      if (
        !current.success ||
        current.data.csrf !== me.csrf ||
        current.data.name !== me.name
      )
        throw new Unavailable(401);
      return true;
    },
  });
  const [filter, setFilter] = useState<Filter>("all");
  const [search, setSearch] = useState("");
  const [project, setProject] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const stale =
    tasks.isError &&
    tasks.data !== undefined &&
    tasks.error instanceof Unavailable &&
    tasks.error.status >= 500;
  const snapshot = archive?.snapshot;
  const data = archive
    ? snapshot?.tasks
    : !tasks.isError || stale
      ? tasks.data?.tasks
      : undefined;
  const older = tasks.data?.next_before;
  function changePage(cursors: string[]) {
    setOpen(null);
    setHistory(cursors);
    window.scrollTo(0, 0);
  }
  const client = useQueryClient();
  const run = useRef(0);
  // History loads run through the query cache so a lost session ends the
  // page the same way as any other request, and leaving aborts the request.
  async function loadHistory(from?: Snapshot) {
    const id = ++run.current;
    if (!from) setOpen(null);
    setArchive((a) => ({
      restore: a?.restore ?? { filter, search, project },
      snapshot: from,
      busy: true,
      failed: false,
    }));
    try {
      await client.cancelQueries({ queryKey: ["history"] });
      const loaded = await client.fetchQuery({
        queryKey: ["history", id],
        retry: false,
        gcTime: 0,
        queryFn: ({ signal }) =>
          extend((cursor) => loadTasks(me.csrf, signal, cursor), from),
      });
      if (run.current === id)
        setArchive((a) => a && { ...a, snapshot: loaded, busy: false });
    } catch {
      // Never keep summaries the session may no longer be allowed to see.
      if (run.current === id) {
        setOpen(null);
        setArchive(
          (a) => a && { ...a, snapshot: undefined, busy: false, failed: true },
        );
      }
    }
  }
  function leaveHistory() {
    run.current++;
    void client.cancelQueries({ queryKey: ["history"] });
    if (archive) {
      setFilter(archive.restore.filter);
      setSearch(archive.restore.search);
      setProject(archive.restore.project);
    }
    setOpen(null);
    setArchive(null);
    window.scrollTo(0, 0);
  }
  useEffect(
    () => () => {
      run.current++;
      void client.cancelQueries({ queryKey: ["history"] });
    },
    [client],
  );
  const banner = useRef<HTMLElement>(null);
  const entry = useRef<HTMLButtonElement>(null);
  const inHistory = Boolean(archive);
  const wasInHistory = useRef(false);
  useEffect(() => {
    if (inHistory) banner.current?.focus();
    else if (wasInHistory.current) entry.current?.focus();
    wasInHistory.current = inHistory;
  }, [inHistory]);
  // Every count below describes the loaded page or snapshot, never the
  // whole history.
  const paged = Boolean(before || older);
  const found = (data ?? []).filter((t) => matches(t, search));
  const counts = facets(found, filter, project);
  const shown = found
    .filter((t) => !project || t.project === project)
    .filter((t) => filter === "all" || group(t) === filter)
    .sort((a, b) => b.updated_at - a.updated_at);
  const narrowed = Boolean(search || project || filter !== "all");
  const scope = archive ? " in loaded history" : paged ? " on this page" : "";
  function reset() {
    setSearch("");
    setFilter("all");
    setProject(null);
  }
  const initials = me.name
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((s) => Array.from(s)[0])
    .join("")
    .toUpperCase();
  return (
    <>
      <header>
        <div className="wrap bar">
          {me.fleet_role ? <Spaces /> : <Brand />}
          <Navigation page={page} />
          <div className="identity">
            <span className="avatar" aria-hidden="true">
              {initials}
            </span>
            <span className="user">{me.name}</span>
            <button
              type="button"
              className="theme-toggle"
              aria-label={dark ? "Use light theme" : "Use dark theme"}
              title={dark ? "Use light theme" : "Use dark theme"}
              onClick={() => setTheme(dark ? "light" : "dark")}
            >
              {dark ? <Sun size={16} /> : <Moon size={16} />}
            </button>
            <button
              className="logout"
              aria-label="Sign out"
              title="Sign out"
              onClick={signOut}
            >
              <LogOut size={17} />
              <span>Sign out</span>
            </button>
          </div>
        </div>
      </header>
      <SessionExpiryBanner deadline={deadline} onRenew={onRenew} />
      <main className={"wrap work" + (linked ? " narrow" : "")}>
        {linked ? (
          <section className="permalink">
            <a href="#tasks">
              <ArrowLeft size={16} />
              Back to My work
            </a>
            <TaskDetails key={linked} id={linked} csrf={me.csrf} />
          </section>
        ) : page !== "tasks" ? (
          <Workspace
            csrf={me.csrf}
            owner={me.name}
            page={page}
            serverOffset={serverOffset}
            setServerOffset={setServerOffset}
          />
        ) : (
          <>
            <section className="heading">
              <div>
                <h1>Tasks</h1>
                <p>
                  {archive && !snapshot ? (
                    "Task history"
                  ) : data && narrowed && !shown.length ? (
                    "No tasks match these filters."
                  ) : (
                    <Summary
                      tasks={shown}
                      scope={scope || (narrowed ? " on this page" : "")}
                    />
                  )}
                </p>
              </div>
              <div className="find">
                <div className="search">
                  <Search size={17} />
                  <input
                    type="search"
                    name="search"
                    aria-label="Search tasks"
                    placeholder={
                      archive
                        ? "Search loaded history"
                        : paged
                          ? "Search this page"
                          : "Search tasks"
                    }
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                  />
                  {search && (
                    <button
                      aria-label="Clear search"
                      onClick={() => setSearch("")}
                    >
                      <X size={16} />
                    </button>
                  )}
                </div>
                {paged && data && !archive && (
                  <button
                    ref={entry}
                    className="deeper"
                    onClick={() => void loadHistory()}
                  >
                    <History size={15} aria-hidden="true" />
                    Search history
                  </button>
                )}
              </div>
            </section>
            <div className={"board" + (data?.length ? "" : " bare")}>
              {data && data.length > 0 && (
                <aside className="rail">
                  <Rail
                    {...counts}
                    filter={filter}
                    setFilter={setFilter}
                    project={project}
                    setProject={setProject}
                  />
                </aside>
              )}
              <div className="list">
                {archive && (
                  <section
                    className="snapshot"
                    aria-label="Task history"
                    tabIndex={-1}
                    ref={banner}
                  >
                    {archive.failed ? (
                      <p role="alert" className="warning">
                        We couldn’t load your history. Nothing from it is shown.
                      </p>
                    ) : (
                      <p role="status">
                        {archive.busy
                          ? snapshot
                            ? "Loading older tasks…"
                            : "Loading history…"
                          : snapshot && (
                              <>
                                {describe(snapshot)} Rows here don’t update.
                                Open a task for its live details.
                              </>
                            )}
                      </p>
                    )}
                    <div className="snapshotActions">
                      {snapshot?.next && !snapshot.capped && (
                        <button
                          disabled={archive.busy}
                          onClick={() => void loadHistory(snapshot)}
                        >
                          Load older tasks
                        </button>
                      )}
                      {(snapshot || archive.failed) && (
                        <button
                          disabled={archive.busy}
                          onClick={() => void loadHistory()}
                        >
                          <RefreshCw size={14} aria-hidden="true" />
                          Refresh history
                        </button>
                      )}
                      <button onClick={leaveHistory}>
                        <ArrowLeft size={14} aria-hidden="true" />
                        Back to page
                      </button>
                    </div>
                  </section>
                )}
                {!archive && stale && (
                  <p role="alert" className="warning">
                    Update failed. Showing the last known task status.
                  </p>
                )}
                {archive && !snapshot ? null : !archive && tasks.isPending ? (
                  <div className="empty" role="status">
                    Loading your tasks…
                  </div>
                ) : !archive && tasks.isError && !stale ? (
                  <div className="empty">
                    <p role="alert">We couldn’t load your tasks.</p>
                    <button onClick={() => tasks.refetch()}>Try again</button>
                  </div>
                ) : shown.length ? (
                  <>
                    <div className="results">
                      <p role="status">
                        {shown.length} {shown.length === 1 ? "task" : "tasks"}
                        {project && ` in ${project}`}
                        {search.trim() && ` matching “${search.trim()}”`}
                        {scope}
                      </p>
                      {narrowed && (
                        <button onClick={reset}>
                          <X size={14} />
                          Clear filters
                        </button>
                      )}
                    </div>
                    {sections.map((kind) => {
                      const members = shown.filter((t) => group(t) === kind);
                      return (
                        members.length > 0 && (
                          <section
                            className="group"
                            key={kind}
                            data-group={kind}
                            aria-labelledby={"group-" + kind}
                          >
                            <h2 id={"group-" + kind}>
                              {groups[kind]} <span>{members.length}</span>
                            </h2>
                            <ul className="rows">
                              {members.map((t) => (
                                <Row
                                  key={t.task_id}
                                  task={t}
                                  csrf={me.csrf}
                                  solo={project !== null}
                                  frozen={snapshot && snapshotTime(snapshot)}
                                  open={open === t.task_id}
                                  toggle={() =>
                                    setOpen(
                                      open === t.task_id ? null : t.task_id,
                                    )
                                  }
                                />
                              ))}
                            </ul>
                          </section>
                        )
                      );
                    })}
                  </>
                ) : (
                  <section className="empty">
                    <FolderOpen size={32} />
                    <h2>
                      {search.trim()
                        ? "No matching tasks"
                        : filter !== "all"
                          ? emptyTitles[filter]
                          : project
                            ? "No tasks from this project" + scope
                            : "No tasks yet"}
                    </h2>
                    {narrowed ? (
                      <>
                        {archive
                          ? snapshot?.next && (
                              <p>Older tasks that aren’t loaded may match.</p>
                            )
                          : paged && (
                              <p>Other pages may hold tasks that match.</p>
                            )}
                        <button onClick={reset}>Show all tasks</button>
                      </>
                    ) : (
                      <p>Ask your agent to run a project in Cells.</p>
                    )}
                  </section>
                )}
                {data && !archive && (
                  <footer>
                    {paged && <span>Page {history.length + 1}</span>}
                    {before && (
                      <button onClick={() => changePage(history.slice(0, -1))}>
                        Newer tasks
                      </button>
                    )}
                    {older && (
                      <button onClick={() => changePage([...history, older])}>
                        Older tasks
                      </button>
                    )}
                    <span>
                      Updated{" "}
                      {new Date(tasks.dataUpdatedAt).toLocaleTimeString(
                        undefined,
                        { hour: "numeric", minute: "2-digit" },
                      )}
                    </span>
                    <button
                      aria-label="Refresh tasks"
                      onClick={() => tasks.refetch()}
                      disabled={tasks.isFetching}
                    >
                      <RefreshCw size={14} />
                      Refresh
                    </button>
                  </footer>
                )}
              </div>
            </div>
          </>
        )}
      </main>
    </>
  );
}
