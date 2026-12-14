import { CircleAlert, CircleCheck, CircleDashed, Layers } from "lucide-react";
import { type Filter, groups } from "./tasks";

const icons = {
  all: Layers,
  attention: CircleAlert,
  active: CircleDashed,
  finished: CircleCheck,
};

export function Rail({
  views,
  projects,
  total,
  filter,
  setFilter,
  project,
  setProject,
}: {
  views: Record<Filter, number>;
  projects: { name: string; count: number; attention: boolean }[];
  total: number;
  filter: Filter;
  setFilter: (filter: Filter) => void;
  project: string | null;
  setProject: (project: string | null) => void;
}) {
  return (
    <>
      <nav className="views" aria-label="Filter tasks">
        {(Object.keys(groups) as Filter[]).map((key) => {
          const Icon = icons[key];
          return (
            <button
              key={key}
              data-view={key}
              aria-pressed={key === filter}
              onClick={() => setFilter(key)}
            >
              <Icon size={16} aria-hidden="true" />
              <span className="name">{groups[key]}</span>{" "}
              <span className="count">{views[key]}</span>
            </button>
          );
        })}
      </nav>
      <nav className="projects" aria-labelledby="projects-title">
        <h2 id="projects-title">Projects</h2>
        <button aria-pressed={!project} onClick={() => setProject(null)}>
          <span className="name">All projects</span>{" "}
          <span className="count">{total}</span>
        </button>
        {projects.map((p) => (
          <button
            key={p.name}
            title={p.name}
            aria-pressed={p.name === project}
            aria-description={p.attention ? "Needs attention" : undefined}
            data-empty={p.count === 0 || undefined}
            onClick={() => setProject(p.name === project ? null : p.name)}
          >
            <span className="name">{p.name}</span>
            {p.attention && <i className="dot" aria-hidden="true" />}{" "}
            <span className="count">{p.count}</span>
          </button>
        ))}
      </nav>
      <div className="picker">
        <label htmlFor="project-picker">Project</label>
        <select
          id="project-picker"
          value={project ?? ""}
          onChange={(e) => setProject(e.target.value || null)}
        >
          <option value="">All projects ({total})</option>
          {projects.map((p) => (
            <option key={p.name} value={p.name}>
              {p.name} ({p.count}){p.attention ? " · Needs attention" : ""}
            </option>
          ))}
        </select>
      </div>
    </>
  );
}
