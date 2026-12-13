import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import {
  PanelLeft,
  Check,
  Copy,
  Moon,
  Plus,
  RefreshCw,
  Search,
  Sun,
  X,
  Terminal,
  Command,
} from "lucide-react";
import {
  overview,
  viewer,
  fetchData,
  sizes,
  fits,
  validName,
  type Fleet,
} from "./model";
import { Home, Inventory, Details, Status } from "./fleet";
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import "./style.css";

import { pages, Sidebar, Tabs } from "./navigation";
import { Tasks } from "./fleet";
import { Charts, useHistory } from "./history";
type Panel = "search" | "plan" | "account";
function Planner({ fleet }: { fleet: Fleet }) {
  const [name, setName] = useState("dev-01");
  const [image, setImage] = useState("ubuntu");
  const [size, setSize] = useState<keyof typeof sizes>("micro");
  const [network, setNetwork] = useState("none");
  const [ttl, setTtl] = useState("1800");
  const [copied, setCopied] = useState("");
  const command = validName(name)
    ? "cells-ctl run " +
      name +
      " --class " +
      size +
      " --image " +
      image +
      " --network " +
      network +
      " --ttl " +
      ttl
    : "";
  const count = fleet.hosts.filter((h) => fits(h, size)).length;
  const taken = fleet.cells?.some((c) => c.name === name);
  return (
    <>
      <h2>Plan a Cell</h2>
      <p>
        Prepare a command for your terminal. This viewer cannot create a Cell.
      </p>
      <label>
        Name
        <input
          autoFocus
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={32}
        />
      </label>
      {!command && (
        <small className="warn">
          Use lowercase letters, numbers and hyphens. Start with a letter and
          end with a letter or number.
        </small>
      )}
      {taken && <small className="warn">This name is in use.</small>}
      <label>
        Image
        <select value={image} onChange={(e) => setImage(e.target.value)}>
          <option value="ubuntu">Ubuntu 24.04</option>
          <option value="busybox">BusyBox</option>
        </select>
      </label>
      <label>
        Size
        <select
          value={size}
          onChange={(e) => setSize(e.target.value as keyof typeof sizes)}
        >
          {Object.entries(sizes).map(([key, [cpu, ram, disk]]) => (
            <option key={key} value={key}>
              {key} · {cpu} vCPU · {ram} MiB · {disk} GiB
            </option>
          ))}
        </select>
      </label>
      <label>
        Network
        <select value={network} onChange={(e) => setNetwork(e.target.value)}>
          <option value="none">None</option>
          <option value="private">Private link</option>
          <option value="packages">Approved package sites only</option>
        </select>
      </label>
      <label>
        Delete after
        <select value={ttl} onChange={(e) => setTtl(e.target.value)}>
          {[5, 15, 30, 60, 120, 240].map((m) => (
            <option key={m} value={m * 60}>
              {m} minutes
            </option>
          ))}
        </select>
      </label>
      <p>
        {fleet.cells === null
          ? "Incomplete inventory."
          : count +
            " private " +
            (count === 1 ? "host fits" : "hosts fit") +
            " at last refresh, including VM overhead."}{" "}
        Placement is checked again at launch.
      </p>
      <code>{command || "Choose a valid name."}</code>
      <button
        className="primary"
        disabled={!command || taken}
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(command);
            setCopied(command);
          } catch {
            setCopied("error");
          }
        }}
      >
        {copied === command && command ? (
          <>
            <Check />
            Copied
          </>
        ) : (
          <>
            <Copy />
            Copy command
          </>
        )}
      </button>
      {copied === "error" && (
        <p>Clipboard unavailable. Select the command above to copy.</p>
      )}
    </>
  );
}
function Finder({ fleet, close }: { fleet: Fleet; close: () => void }) {
  const [q, setQ] = useState("");
  const links = [
    ...pages.map(([path, title]) => [path, title, "Page"]),
    ...fleet.hosts.map((h) => ["hosts/" + h.host, h.host, "Host"]),
    ...(fleet.cells ?? []).map((c) => [
      "cells/" + c.id,
      c.name ?? c.id,
      "Cell",
    ]),
    ...fleet.events.map((e) => [
      "activity/" + e.request_id,
      e.verb + " · " + e.request_id.slice(0, 10),
      "Operation",
    ]),
  ];
  const results = links
    .filter((v) => v.join(" ").toLowerCase().includes(q.trim().toLowerCase()))
    .slice(0, 20);
  return (
    <>
      <h2>Search fleet</h2>
      <input
        aria-label="Search fleet"
        autoFocus
        placeholder="Pages, hosts, Cells, request IDs…"
        value={q}
        onChange={(e) => setQ(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && results.length) {
            location.hash = results[0][0];
            close();
          }
        }}
      />
      {results.map(([path, title, type]) => (
        <a key={path} href={"#" + path} className="row match" onClick={close}>
          {title}
          <small>{type}</small>
        </a>
      ))}
      {!results.length && <p>No matching resources.</p>}
    </>
  );
}
function Modal({
  kind,
  close,
  children,
}: {
  kind: Panel;
  close: () => void;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    el.querySelector("input")?.focus();
    return () => el.close();
  }, []);
  return (
    <dialog
      aria-label={kind}
      ref={ref}
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
      className={kind}
    >
      <div className="sheet">
        <button className="icon dismiss" aria-label="Close" onClick={close}>
          <X />
        </button>
        {children}
      </div>
    </dialog>
  );
}
function App() {
  const [path, setPath] = useState(location.hash.slice(1));
  const [nav, setNav] = useState(false);
  const [panel, open] = useState<Panel | null>(null);
  const [light, setLight] = useState(localStorage.getItem("theme") === "light");
  const close = () => open(null);
  useEffect(() => {
    const route = () => {
      setPath(location.hash.slice(1));
      close();
      if (matchMedia("(max-width: 820px)").matches) setNav(false);
      document.querySelector("main")?.scrollTo(0, 0);
    };
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNav(false);
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        open("search");
      }
    };
    window.addEventListener("hashchange", route);
    window.addEventListener("keydown", key);
    return () => {
      window.removeEventListener("hashchange", route);
      window.removeEventListener("keydown", key);
    };
  }, []);
  useEffect(() => {
    document.documentElement.classList.toggle("light", light);
    localStorage.setItem("theme", light ? "light" : "dark");
  }, [light]);
  const info = useQuery({
    queryKey: ["overview"],
    queryFn: ({ signal }) => fetchData("overview", overview, signal),
    refetchInterval: 10000,
    retry: false,
  });
  const me = useQuery({
    queryKey: ["viewer"],
    queryFn: ({ signal }) => fetchData("me", viewer, signal),
    staleTime: Infinity,
  });
  const data = info.data;
  const history = useHistory(data?.hosts, info.dataUpdatedAt);
  const [key, id] = path.split("/");
  const [page, title] = pages.find((p) => p[0] === key) ?? pages[0];
  const heading = id
    ? page === "pools"
      ? id.split(":").at(-1)
      : page === "hosts"
        ? (data?.hosts.find((h) => h.host === id)?.hostname ?? id)
        : page === "cells"
          ? data?.cells?.find((c) => c.id === id)?.name || id
          : "Operation details"
    : page === "overview"
      ? "Fleet overview"
      : title;
  useEffect(() => {
    document.title = heading + " · Bitop Cells";
  }, [heading]);
  const initials = me.data?.principal
    .split("-")
    .map((p) => p[0])
    .join("")
    .toUpperCase()
    .slice(0, 2);
  const incomplete =
    data && (data.cells === null || data.hosts.some((h) => h.error));
  return (
    <>
      <div className={"workspace " + (nav ? "toggled" : "")}>
        <header>
          <div className="brandline">
            <button
              className="icon"
              aria-label="Toggle inventory"
              aria-controls="inventory"
              onClick={() => setNav(!nav)}
            >
              <PanelLeft />
            </button>
            <a href="#overview" className="brand">
              <img src="/cells.svg" alt="" />
              Bitop Cells
            </a>
          </div>
          <button
            className="lookup"
            aria-label="Search fleet"
            disabled={!data}
            onClick={() => open("search")}
          >
            <Search />
            <span>Search infrastructure…</span>
            <kbd>
              <Command /> K
            </kbd>
          </button>
          <div className="tools">
            <button
              className="primary"
              disabled={!data || info.isError}
              onClick={() => open("plan")}
            >
              <Plus />
              Plan Cell
            </button>
            <button
              className="icon"
              aria-label={light ? "Use dark theme" : "Use light theme"}
              onClick={() => setLight(!light)}
            >
              {light ? <Moon /> : <Sun />}
            </button>
            <button
              className="avatar"
              aria-label="Viewer account"
              onClick={() => open("account")}
            >
              {initials || "…"}
            </button>
          </div>
        </header>
        {nav && (
          <button
            className="shade"
            aria-label="Close inventory"
            onClick={() => setNav(false)}
          />
        )}
        <Sidebar
          path={path || "overview"}
          data={data}
          close={() => {
            if (matchMedia("(max-width: 820px)").matches) setNav(false);
          }}
          account={() => open("account")}
        />
        <div className="work">
          <Tabs path={path || "overview"} data={data} />
          <main>
            <div className="row intro">
              <div className="inline">
                <h1>{heading}</h1>
                <Status
                  good={!!data && !info.isError && !incomplete}
                  label={
                    info.isError
                      ? "Offline"
                      : !data
                        ? "Connecting"
                        : incomplete
                          ? "Partial"
                          : "Live"
                  }
                />
              </div>
              <div className="inline">
                <small>
                  {data
                    ? "Updated " +
                      new Date(info.dataUpdatedAt).toLocaleTimeString()
                    : "No snapshot"}
                </small>
                <button
                  className="icon"
                  title="Refresh inventory"
                  aria-label="Refresh inventory"
                  disabled={info.isFetching}
                  onClick={() => info.refetch()}
                >
                  <RefreshCw className={info.isFetching ? "spin" : ""} />
                </button>
              </div>
            </div>
            {info.isError && (
              <div role="alert">
                Could not refresh the fleet.{" "}
                {data
                  ? "Showing the last snapshot from " +
                    new Date(info.dataUpdatedAt).toLocaleTimeString() +
                    "."
                  : "Check the local viewer and private API connection."}{" "}
                <button onClick={() => info.refetch()}>Retry</button>
              </div>
            )}
            {incomplete && (
              <div role="alert">
                Some inventory is unavailable. Missing data does not mean
                resources are free.
              </div>
            )}
            {info.isPending && (
              <p className="empty">Reading fleet inventory…</p>
            )}
            {data &&
              (id ? (
                <Details page={page} id={id} data={data} />
              ) : page === "overview" ? (
                <Home data={data}>
                  <Charts
                    hosts={data.hosts}
                    history={history}
                    end={info.dataUpdatedAt}
                  />
                </Home>
              ) : (
                <Inventory page={page} key={page} data={data} />
              ))}
          </main>
          {data && <Tasks events={data.events} />}
        </div>
      </div>
      {panel && (
        <Modal key={panel} kind={panel} close={close}>
          {panel === "plan" && data && <Planner fleet={data} />}
          {panel === "search" && data && <Finder fleet={data} close={close} />}
          {panel === "account" && (
            <>
              <h2>{me.data?.principal ?? "Viewer"}</h2>
              <p>
                Read-only access through the local console. Credentials stay on
                this workstation.
              </p>
              <code>
                <Terminal /> cells-ctl overview
              </code>
            </>
          )}
        </Modal>
      )}
    </>
  );
}
const client = new QueryClient();
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={client}>
    <App />
  </QueryClientProvider>,
);
