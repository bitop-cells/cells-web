import { Spaces } from "../space";
import { useState, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Bot,
  ArrowLeft,
  ChevronDown,
  CircleAlert,
  CircleCheck,
  CircleDashed,
  Clock3,
  FolderOpen,
  GitCommitHorizontal,
  LogOut,
  RefreshCw,
  Search,
  Timer,
  X,
  CircleMinus,
} from "lucide-react";
import { Brand } from "./brand";
import { TaskDetails } from "./detail";
import { Rail } from "./rail";
import {
  type Task,
  Unavailable,
  type Filter,
  type Session,
  group,
  groups,
  states,
  dateLabel,
  elapsed,
  matches,
  loadTasks,
  linkedTask,
  duration,
  facets,
  submissionLabel,
} from "./tasks";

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

function Summary({ tasks, paged }: { tasks: Task[]; paged: boolean }) {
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
        {paged
          ? "Nothing needs attention on this page."
          : "You’re all caught up."}
      </>
    );
  return (
    <>
      {parts.join(" and ")}
      {paged ? " on this page." : "."}
    </>
  );
}

function Row({
  task: t,
  open,
  solo,
  csrf,
  toggle,
}: {
  task: Task;
  open: boolean;
  solo: boolean;
  csrf: string;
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
      {open && <TaskDetails id={t.task_id} summary={t} csrf={csrf} />}
    </li>
  );
}

export function Work({ me, signOut }: { me: Session; signOut: () => void }) {
  const [linked, setLinked] = useState(linkedTask);
  useEffect(() => {
    const navigate = () => {
      setLinked(linkedTask());
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  const [history, setHistory] = useState<string[]>([]);
  const before = history.at(-1);
  const tasks = useQuery({
    enabled: !linked,
    queryKey: ["tasks", before],
    queryFn: ({ signal }) => loadTasks(me.csrf, signal, before),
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
  const data = !tasks.isError || stale ? tasks.data?.tasks : undefined;
  const older = tasks.data?.next_before;
  function changePage(cursors: string[]) {
    setOpen(null);
    setHistory(cursors);
    window.scrollTo(0, 0);
  }
  // Every count below describes the loaded page, never the whole history.
  const paged = Boolean(before || older);
  const found = (data ?? []).filter((t) => matches(t, search));
  const counts = facets(found, filter, project);
  const shown = found
    .filter((t) => !project || t.project === project)
    .filter((t) => filter === "all" || group(t) === filter)
    .sort((a, b) => b.updated_at - a.updated_at);
  const narrowed = Boolean(search || project || filter !== "all");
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
        <div className={"wrap bar" + (linked ? " narrow" : "")}>
          {me.fleet_role ? <Spaces /> : <Brand />}
          <div className="identity">
            <span className="avatar" aria-hidden="true">
              {initials}
            </span>
            <span className="user">{me.name}</span>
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
      <main className={"wrap work" + (linked ? " narrow" : "")}>
        {linked ? (
          <section className="permalink">
            <a href="#">
              <ArrowLeft size={16} />
              Back to My work
            </a>
            <TaskDetails key={linked} id={linked} csrf={me.csrf} />
          </section>
        ) : (
          <>
            <section className="heading">
              <div>
                <h1>My work</h1>
                <p>
                  {data && narrowed && !shown.length ? (
                    "No tasks match these filters."
                  ) : (
                    <Summary tasks={shown} paged={paged || narrowed} />
                  )}
                </p>
              </div>
              <div className="search">
                <Search size={17} />
                <input
                  type="search"
                  name="search"
                  aria-label="Search tasks"
                  placeholder={paged ? "Search this page" : "Search tasks"}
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
                {stale && (
                  <p role="alert" className="warning">
                    Update failed. Showing the last known task status.
                  </p>
                )}
                {tasks.isPending ? (
                  <div className="empty" role="status">
                    Loading your tasks…
                  </div>
                ) : tasks.isError && !stale ? (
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
                        {paged && " on this page"}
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
                            ? paged
                              ? "No tasks from this project on this page"
                              : "No tasks from this project"
                            : "No tasks yet"}
                    </h2>
                    {narrowed ? (
                      <>
                        {paged && <p>Other pages may hold tasks that match.</p>}
                        <button onClick={reset}>Show all tasks</button>
                      </>
                    ) : (
                      <p>Ask your agent to run a project in Cells.</p>
                    )}
                  </section>
                )}
                {data && (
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
