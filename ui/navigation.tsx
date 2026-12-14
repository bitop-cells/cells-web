import { useEffect, useState } from "react";
import {
  Activity,
  Box,
  ChevronRight,
  Globe,
  Layers3,
  LayoutDashboard,
  Network,
  Plug,
  Server,
  ShieldCheck,
  X,
} from "lucide-react";
import { groupBy, poolLink } from "./fleet";
import type { Fleet } from "./model";
export const pages = [
  ["overview", "Overview", LayoutDashboard],
  ["cells", "Cells", Box],
  ["hosts", "Hosts", Server],
  ["pools", "Pools", Layers3],
  ["activity", "Activity", Activity],
  ["services", "Services", Plug],
] as const;
// Services stay out of every menu unless the account may read them.
export const pagesFor = (services: boolean) =>
  pages.filter((p) => services || p[0] !== "services");

function Branch({
  label,
  children,
}: {
  label: React.ReactNode;
  children: React.ReactNode;
}) {
  const [open, toggle] = useState(true);
  return (
    <div className="branch">
      <button aria-expanded={open} onClick={() => toggle(!open)}>
        <ChevronRight />
        {label}
      </button>
      {open && <div className="children">{children}</div>}
    </div>
  );
}
function Tree({ data, path }: { data: Fleet; path: string }) {
  return (
    <div className="tree">
      {groupBy(data.hosts, (h) => h.site?.region ?? "Unknown site").map(
        ([name, hosts]) => (
          <Branch
            key={name}
            label={
              <>
                <Globe />
                {name}
              </>
            }
          >
            {groupBy(hosts, poolLink).map(([key, items]) => (
              <Branch
                key={key}
                label={
                  <>
                    <Network />
                    {items[0].site
                      ? [items[0].site.zone, items[0].site.pool].join(" / ")
                      : "Unassigned"}
                  </>
                }
              >
                {items.map((h) => (
                  <div key={h.host}>
                    <a
                      href={"#hosts/" + h.host}
                      aria-current={
                        path === "hosts/" + h.host ? "page" : undefined
                      }
                    >
                      <Server />
                      {h.hostname || h.host}
                      <i className={h.accepting ? "good" : "warn"} />
                    </a>
                    {data.cells
                      ?.filter((c) => c.host === h.host)
                      .map((c) => (
                        <a
                          className="leaf"
                          href={"#cells/" + c.id}
                          key={c.id}
                          aria-current={
                            path === "cells/" + c.id ? "page" : undefined
                          }
                        >
                          <Box />
                          {c.name || c.id}
                        </a>
                      ))}
                  </div>
                ))}
              </Branch>
            ))}
          </Branch>
        ),
      )}
    </div>
  );
}
export function Sidebar({
  path,
  data,
  close,
  manager,
  services,
  fleetRole,
  account,
}: {
  path: string;
  data?: Fleet;
  close: () => void;
  manager: boolean;
  services: boolean;
  fleetRole?: "operator" | "admin";
  account: () => void;
}) {
  const [treeOpen, setTreeOpen] = useState(false);
  return (
    <aside
      id="inventory"
      onClick={(e) => {
        if ((e.target as Element).closest("a")) close();
      }}
    >
      <nav aria-label="Fleet navigation">
        {pagesFor(services).map(([key, name, Icon]) => (
          <div key={key}>
            <div className="nav-row">
              <a
                href={"#" + key}
                aria-current={
                  path === key
                    ? "page"
                    : path.startsWith(key + "/") &&
                        !(treeOpen && (key === "hosts" || key === "cells"))
                      ? "location"
                      : undefined
                }
              >
                <Icon />
                {name}
                {data && (key === "cells" || key === "hosts") && (
                  <small>{data[key]?.length ?? "—"}</small>
                )}
              </a>
              {data && key === "hosts" && (
                <button
                  className="tree-toggle"
                  aria-label="Host hierarchy"
                  title={
                    treeOpen ? "Hide host hierarchy" : "Show host hierarchy"
                  }
                  aria-controls="host-hierarchy"
                  aria-expanded={treeOpen}
                  onClick={() => setTreeOpen((open) => !open)}
                >
                  <ChevronRight />
                </button>
              )}
            </div>
            {key === "hosts" && data && (
              <div id="host-hierarchy" hidden={!treeOpen}>
                <Tree data={data} path={path} />
              </div>
            )}
          </div>
        ))}
      </nav>
      <button className="account" onClick={account}>
        <ShieldCheck />
        {fleetRole === "operator"
          ? "Fleet operator"
          : fleetRole === "admin"
            ? "Fleet administrator"
            : manager
              ? "Fleet manager"
              : "Read-only viewer"}
        <ChevronRight />
      </button>
    </aside>
  );
}
function tabName(path: string, data?: Fleet) {
  const [key, id] = path.split("/");
  const [, , Icon] = pages.find((p) => p[0] === key) ?? pages[0];
  const name = !id
    ? pages.find((p) => p[0] === key)?.[1]
    : key === "pools"
      ? id.split(":").at(-1)
      : key === "hosts"
        ? data?.hosts.find((h) => h.host === id)?.hostname
        : key === "cells"
          ? data?.cells?.find((c) => c.id === id)?.name
          : "Task " + id.slice(0, 6);
  return { Icon, label: name || id?.slice(0, 14) || "Overview" };
}
export function Tabs({ path, data }: { path: string; data?: Fleet }) {
  const [tabs, setTabs] = useState(["overview"]);
  useEffect(() => {
    setTabs((old) => (old.includes(path) ? old : [...old, path]));
  }, [path]);
  useEffect(() => {
    document
      .querySelector(".tabs [aria-current]")
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [tabs, path]);
  function remove(tab: string, index: number) {
    if (tab === path) location.hash = tabs[index - 1];
    setTabs((old) => old.filter((t) => t !== tab));
  }
  return (
    <nav className="tabs" aria-label="Open views">
      {tabs.map((tab, i) => {
        const { label, Icon } = tabName(tab, data);
        return (
          <div key={tab} className={tab === path ? "active" : ""}>
            <a
              href={"#" + tab}
              aria-current={tab === path ? "page" : undefined}
            >
              <Icon />
              {label}
            </a>
            {i > 0 && (
              <button
                aria-label={"Close " + label}
                onClick={() => remove(tab, i)}
              >
                <X />
              </button>
            )}
          </div>
        );
      })}
    </nav>
  );
}
