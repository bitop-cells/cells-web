import { useState } from "react";
import {
  Activity,
  Bell,
  BookOpen,
  Box,
  ChevronRight,
  Globe,
  HardDrive,
  Layers3,
  LayoutDashboard,
  Network,
  Plug,
  Server,
  Shield,
} from "lucide-react";
import { groupBy, poolLink } from "./fleet";
import type { Fleet } from "./model";
export const pages = [
  ["overview", "Overview", LayoutDashboard],
  ["cells", "Cells", Box],
  ["hosts", "Hosts", Server],
  ["pools", "Pools", Layers3],
  ["storage", "Storage", HardDrive],
  ["networking", "Networking", Network],
  ["catalog", "Catalog", BookOpen],
  ["alerts", "Alerts", Bell],
  ["activity", "Activity", Activity],
  ["identity", "Identity & Policies", Shield],
  ["services", "Services", Plug],
] as const;
// Grouped for the sidebar. Every page belongs to exactly one section.
const sections = [
  ["Monitor", ["overview", "activity", "alerts"]],
  ["Resources", ["cells", "hosts", "pools", "storage"]],
  ["Platform", ["networking", "catalog"]],
  ["Access", ["identity", "services"]],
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
export function roleName(fleetRole?: "operator" | "admin", manager = true) {
  return fleetRole === "admin"
    ? "Platform admin"
    : fleetRole === "operator"
      ? "Fleet operator"
      : manager
        ? "Fleet manager"
        : "Read-only viewer";
}
export function Sidebar({
  path,
  data,
  close,
  services,
  principal,
  detail,
  account,
}: {
  path: string;
  data?: Fleet;
  close: () => void;
  services: boolean;
  principal: string;
  detail: string;
  account: () => void;
}) {
  const [treeOpen, setTreeOpen] = useState(false);
  const allowed = pagesFor(services);
  return (
    <aside
      id="inventory"
      onClick={(e) => {
        if ((e.target as Element).closest("a")) close();
      }}
    >
      <nav aria-label="Fleet navigation">
        {sections.map(([section, keys]) => {
          const items = allowed.filter((p) =>
            (keys as readonly string[]).includes(p[0]),
          );
          if (!items.length) return null;
          return (
            <div className="nav-section" key={section}>
              <h2>{section}</h2>
              {items.map(([key, name, Icon]) => (
                <div key={key}>
                  <div className="nav-row">
                    <a
                      href={"#" + key}
                      aria-current={
                        path === key
                          ? "page"
                          : path.startsWith(key + "/") &&
                              !(
                                treeOpen &&
                                (key === "hosts" || key === "cells")
                              )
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
                          treeOpen
                            ? "Hide host hierarchy"
                            : "Show host hierarchy"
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
            </div>
          );
        })}
      </nav>
      <button
        className="account"
        aria-label="Console account"
        onClick={account}
      >
        <span className="avatar" aria-hidden="true">
          {initials(principal)}
        </span>
        <span className="who">
          {principal}
          <small>{detail}</small>
        </span>
        <ChevronRight />
      </button>
    </aside>
  );
}
export const initials = (principal: string) =>
  principal
    .split("-")
    .map((p) => p[0])
    .join("")
    .toUpperCase()
    .slice(0, 2) || "…";
