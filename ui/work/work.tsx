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
  X,
  CircleMinus,
} from "lucide-react";
import { Brand } from "./brand";
import { TaskDetails } from "./detail";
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
} from "./tasks";

const glyphs = {
  queued: Clock3,
  running: CircleDashed,
  failed: CircleAlert,
  succeeded: CircleCheck,
  cancelled: CircleMinus,
  unconfirmed: CircleAlert,
};
function Summary({ tasks }: { tasks: Task[] }) {
  const attention = tasks.filter((t) => group(t) === "attention").length;
  const active = tasks.filter((t) => group(t) === "active").length;
  if (!tasks.length) return <>Tasks from your agents will appear here.</>;
  return (
    <>
      {attention
        ? `${attention} ${attention === 1 ? "task needs" : "tasks need"} attention.`
        : "You’re all caught up."}{" "}
      {active > 0 &&
        `${active} ${active === 1 ? "task is" : "tasks are"} in progress.`}
    </>
  );
}

function Row({
  task: t,
  open,
  csrf,
  toggle,
}: {
  task: Task;
  open: boolean;
  csrf: string;
  toggle: () => void;
}) {
  const Icon = glyphs[t.state];
  return (
    <li className="row" data-state={t.state}>
      <button className="task" aria-expanded={open} onClick={toggle}>
        <span className="stateIcon">
          <Icon size={22} />
        </span>
        <span className="description">
          <strong>{t.project}</strong>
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
        <time
          title={dateLabel(t.updated_at)}
          dateTime={new Date(t.updated_at * 1000).toISOString()}
        >
          {elapsed(t.updated_at)}
        </time>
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
  const found = (data ?? []).filter((t) => matches(t, search));
  const shown = found
    .filter((t) => filter === "all" || group(t) === filter)
    .sort((a, b) => b.updated_at - a.updated_at);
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
      <main className="wrap work">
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
                <p>{data && <Summary tasks={data} />}</p>
              </div>
              <div className="search">
                <Search size={17} />
                <input
                  type="search"
                  name="search"
                  aria-label="Search tasks"
                  placeholder={
                    older || before ? "Search this page" : "Search tasks"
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
            </section>
            {data && (
              <nav aria-label="Filter tasks">
                {(Object.keys(groups) as Filter[]).map((key) => (
                  <button
                    key={key}
                    aria-pressed={key === filter}
                    onClick={() => setFilter(key)}
                  >
                    {groups[key]}{" "}
                    <span>
                      {key === "all"
                        ? found.length
                        : found.filter((t) => group(t) === key).length}
                    </span>
                  </button>
                ))}
              </nav>
            )}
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
              <ul className="rows" aria-label="Agent tasks">
                {shown.map((t) => (
                  <Row
                    key={t.task_id}
                    task={t}
                    csrf={me.csrf}
                    open={open === t.task_id}
                    toggle={() =>
                      setOpen(open === t.task_id ? null : t.task_id)
                    }
                  />
                ))}
              </ul>
            ) : (
              <section className="empty">
                <FolderOpen size={32} />
                <h2>
                  {search
                    ? "No matching tasks"
                    : filter === "all"
                      ? "No tasks yet"
                      : filter === "attention"
                        ? "Nothing needs attention"
                        : filter === "active"
                          ? "No tasks in progress"
                          : "No finished tasks"}
                </h2>
                {search || filter !== "all" ? (
                  <button
                    onClick={() => {
                      setSearch("");
                      setFilter("all");
                    }}
                  >
                    Show all tasks
                  </button>
                ) : (
                  <p>Ask your agent to run a project in Cells.</p>
                )}
              </section>
            )}
            {data && (
              <footer>
                {(before || older) && <span>Page {history.length + 1}</span>}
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
                  {new Date(tasks.dataUpdatedAt).toLocaleTimeString(undefined, {
                    hour: "numeric",
                    minute: "2-digit",
                  })}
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
          </>
        )}
      </main>
    </>
  );
}
