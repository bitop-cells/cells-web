import { Spaces } from "./space";
import { lazy, Suspense, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import {
  PanelLeft,
  Moon,
  Plus,
  RefreshCw,
  Search,
  Sun,
  Terminal,
  Command,
  ShieldCheck,
  Eye,
  ChevronRight,
} from "lucide-react";
import { overview, account, cell, type Account, fetchData } from "./model";
import { Inventory, Details, Status } from "./fleet";
import { Overview } from "./overview";
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import "./style.css";

import { pages, Sidebar, roleName, initials } from "./navigation";
import { recentRequests } from "./serviceActivity";
import { Charts, useHistory } from "./history";
import { api, signOut, minutesLeft, remoteFleet, beginFleet } from "./session";
import {
  Pair,
  current,
  SessionWarning,
  Controls,
  Confirm,
  actionsFor,
  type Action,
} from "./management";
import { useManagement } from "./requests";
import { Planner, Finder, Modal, type Panel } from "./dialogs";
import { Services, useServices, mayViewServices, route } from "./services";
import {
  AlertsConsole,
  CatalogConsole,
  IdentityConsole,
  NetworkingConsole,
  StorageConsole,
} from "./cloudAdmin";
const RunnerPolicy =
  import.meta.env.VITE_CELLS_POLICY === "1"
    ? lazy(async () => ({
        default: (await import("./runnerPolicy")).RunnerPolicy,
      }))
    : null;
function Session() {
  const identity = useQuery({
    queryKey: ["me"],
    queryFn: async ({ signal }) => {
      if (remoteFleet) await beginFleet(signal);
      const r = await api("me", { signal });
      if (r.status === 401 && !remoteFleet) return null;
      if (!r.ok) throw new Error();
      return account.parse(await r.json());
    },
    staleTime: Infinity,
    retry: false,
  });
  if (identity.isPending) return <p className="empty">Connecting…</p>;
  if (identity.isError)
    return (
      <p className="empty">
        Cannot verify account.{" "}
        <button onClick={() => identity.refetch()}>Retry</button>
      </p>
    );
  if (!identity.data) return <Pair done={() => identity.refetch()} />;
  return <App me={identity.data} />;
}
function App({ me }: { me: Account }) {
  const manager = me.role === "manager";
  const operator = me.role === "manager" && me.fleet_role === "operator";
  const [action, choose] = useState<Action | null>(null);
  const review = (a: Action) => {
    choose(a);
    open("confirm");
  };
  const services = mayViewServices(me);
  const [hash, setPath] = useState(location.hash.slice(1));
  const path = route(hash, services);
  useEffect(() => {
    // Do not leave a refused or malformed deep link in the address bar.
    if (path !== hash) window.history.replaceState(null, "", "#" + path);
  }, [path, hash]);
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
  const data = info.data;
  const history = useHistory(data?.hosts, info.dataUpdatedAt);
  const [key, id] = path.split("/");
  const [page, title] = pages.find((p) => p[0] === key) ?? pages[0];
  const listed = page === "services";
  const service = useServices(listed);
  const direct =
    manager &&
    page === "cells" &&
    data?.cells === null &&
    /^c-[0-9a-f]{32}$/.test(id);
  const status = useQuery({
    queryKey: ["cell", id],
    enabled: direct,
    retry: false,
    refetchInterval: 10000,
    queryFn: ({ signal }) => fetchData("cells/" + id, cell, signal),
  });
  const refresh = () => {
    void info.refetch();
    if (direct) void status.refetch();
  };
  const { send, blocked, feedback, clearSettled } = useManagement(me, refresh);
  useEffect(() => {
    clearSettled();
    // Only clear settled feedback when switching top-level views.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page]);
  // Keep the direct response out of fleet totals, inventory and creation.
  const detail =
    direct && data && status.data?.id === id && !status.isError
      ? { ...data, cells: [status.data] }
      : data;
  const heading = id
    ? page === "pools"
      ? id.split(":").at(-1)
      : page === "hosts"
        ? (data?.hosts.find((h) => h.host === id)?.hostname ?? id)
        : page === "cells"
          ? detail?.cells?.find((c) => c.id === id)?.name || id
          : "Operation details"
    : page === "overview"
      ? "Fleet overview"
      : title;
  useEffect(() => {
    document.title = heading + " · Bitop Cells";
  }, [heading]);
  const role = roleName(
    me.role === "manager" ? me.fleet_role : undefined,
    manager,
  );
  const Scope = manager ? ShieldCheck : Eye;
  const scope = (
    <span className={"scope" + (manager ? "" : " readonly")} title={role}>
      <Scope />
      <span className="long">{role}</span>
      <span className="short">
        {!manager
          ? "Read-only"
          : operator
            ? "Operator"
            : me.fleet_role
              ? "Admin"
              : "Manager"}
      </span>
    </span>
  );
  const incomplete =
    data && (data.cells === null || data.hosts.some((h) => h.error));
  const cloudPage =
    page === "alerts" ||
    page === "storage" ||
    page === "networking" ||
    page === "catalog" ||
    page === "identity";
  const canMutateCloud = manager && !operator;
  const actions =
    manager && detail && !cloudPage && !(operator && page === "hosts")
      ? actionsFor(detail, page, id)
      : [];
  const locked = !data || info.isError || blocked;
  const busy = info.isFetching || (listed && service.fetching);
  const activity = listed
    ? recentRequests(
        info.isError || info.isPaused || incomplete ? undefined : data?.events,
        info.dataUpdatedAt,
        !!service.view?.fresh,
        Date.now(),
      )
    : null;
  const refreshServices = () => {
    service.refresh();
    refresh();
  };
  const snapshot = action?.verb === "create" ? data : detail;
  const stale = !!(action && snapshot && !current(action, snapshot));
  const back = () => (action?.verb === "create" ? open("plan") : close());
  return (
    <>
      <div className={"workspace " + (nav ? "toggled" : "")}>
        <header>
          <div className="brandline">
            <button
              className="icon"
              aria-label="Toggle navigation"
              aria-controls="inventory"
              onClick={() => setNav(!nav)}
            >
              <PanelLeft />
            </button>
            {remoteFleet ? (
              <Spaces fleet />
            ) : (
              <a href="#overview" className="brand">
                <img src="/cells.svg" alt="" />
                Bitop Cells
              </a>
            )}
            {scope}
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
              disabled={
                manager ? locked || !data?.cells : !data || info.isError
              }
              onClick={() => {
                choose(null);
                open("plan");
              }}
            >
              <Plus />
              {manager ? "Create Cell" : "Plan Cell"}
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
              aria-label="Console account"
              onClick={() => open("account")}
            >
              {initials(me.principal)}
            </button>
          </div>
        </header>
        {nav && (
          <button
            className="shade"
            aria-label="Close navigation"
            onClick={() => setNav(false)}
          />
        )}
        <Sidebar
          path={path || "overview"}
          data={data}
          close={() => {
            if (matchMedia("(max-width: 820px)").matches) setNav(false);
          }}
          services={services}
          principal={me.principal}
          detail={
            manager
              ? "Session ends in " + minutesLeft() + " min"
              : "Local console"
          }
          account={() => open("account")}
        />
        <div className="work">
          <main>
            {id && (
              <nav className="crumbs" aria-label="Breadcrumb">
                <a href={"#" + page}>{title}</a>
                <ChevronRight />
              </nav>
            )}
            <div className="row intro">
              <div className="inline">
                <h1>{heading}</h1>
                <Status
                  good={
                    listed ? !!activity : !!data && !info.isError && !incomplete
                  }
                  label={
                    listed
                      ? service.view?.fresh && !activity
                        ? "Partial"
                        : service.label
                      : info.isError
                        ? "Offline"
                        : !data
                          ? "Connecting"
                          : incomplete
                            ? "Partial"
                            : id
                              ? "Live data"
                              : "Live"
                  }
                />
              </div>
              <div className="inline">
                <small>
                  {listed
                    ? service.view
                      ? "Observed " +
                        new Date(
                          service.view.observed * 1000,
                        ).toLocaleTimeString()
                      : "No snapshot"
                    : data
                      ? "Updated " +
                        new Date(info.dataUpdatedAt).toLocaleTimeString()
                      : "No snapshot"}
                </small>
                <button
                  className="icon"
                  title={listed ? "Refresh services" : "Refresh inventory"}
                  aria-label={listed ? "Refresh services" : "Refresh inventory"}
                  disabled={busy}
                  onClick={listed ? refreshServices : refresh}
                >
                  <RefreshCw className={busy ? "spin" : ""} />
                </button>
              </div>
            </div>
            {manager && <SessionWarning />}
            {feedback}
            <Controls actions={actions} review={review} disabled={locked} />
            {!listed && info.isError && (
              <div role="alert">
                Could not refresh the fleet.{" "}
                {data
                  ? "Showing the last snapshot from " +
                    new Date(info.dataUpdatedAt).toLocaleTimeString() +
                    "."
                  : "Check the console and private API connection."}{" "}
                <button onClick={refresh}>Retry</button>
              </div>
            )}
            {!listed && incomplete && (
              <div role="alert">
                Some inventory is unavailable. Missing data does not mean
                resources are free.{" "}
                {manager &&
                  !data?.cells &&
                  (direct
                    ? status.isError
                      ? "Could not verify the owning host."
                      : status.isPending
                        ? "Checking the owning host…"
                        : "This Cell was verified directly with its owner."
                    : "Search by full Cell ID to check its owner.")}
              </div>
            )}
            {!listed && info.isPending && (
              <p className="empty">Reading fleet inventory…</p>
            )}
            {listed && (
              <Services
                state={{ ...service, refresh: refreshServices }}
                fleet={activity ? data : undefined}
                activity={activity}
              />
            )}
            {page === "alerts" && <AlertsConsole canMutate={canMutateCloud} />}
            {page === "storage" && (
              <StorageConsole canMutate={canMutateCloud} />
            )}
            {page === "networking" && (
              <NetworkingConsole canMutate={canMutateCloud} />
            )}
            {page === "catalog" && (
              <CatalogConsole canMutate={canMutateCloud} />
            )}
            {page === "identity" && (
              <IdentityConsole canMutate={canMutateCloud} />
            )}
            {!listed &&
              !cloudPage &&
              data &&
              (id ? (
                <Details page={page} id={id} data={detail ?? data} />
              ) : page === "overview" ? (
                <Overview
                  data={data}
                  policy={
                    RunnerPolicy &&
                    remoteFleet &&
                    manager &&
                    me.fleet_role === "admin" ? (
                      <Suspense fallback={null}>
                        <RunnerPolicy principal={me.principal} />
                      </Suspense>
                    ) : null
                  }
                >
                  <Charts
                    hosts={data.hosts}
                    history={history}
                    end={info.dataUpdatedAt}
                  />
                </Overview>
              ) : (
                <Inventory
                  page={page}
                  key={page}
                  data={data}
                  canMutate={canMutateCloud}
                />
              ))}
          </main>
        </div>
      </div>
      {panel && (
        <Modal
          key={panel}
          kind={panel}
          close={panel === "confirm" ? back : close}
        >
          {panel === "plan" && data && (
            <Planner
              fleet={data}
              quota={manager ? me.max_cells : undefined}
              draft={action?.verb === "create" ? action : undefined}
              review={manager ? review : undefined}
            />
          )}
          {panel === "confirm" && action && (
            <Confirm
              action={action}
              actor={me.principal}
              cancel={back}
              cell={
                "id" in action
                  ? detail?.cells?.find((c) => c.id === action.id)
                  : undefined
              }
              disabled={locked || !!stale}
              send={(value) => {
                close();
                void send(action, value);
              }}
            />
          )}
          {panel === "search" && data && (
            <Finder
              fleet={listed && !activity ? { ...data, events: [] } : data}
              close={close}
              manager={manager}
              services={services}
            />
          )}
          {panel === "account" && (
            <>
              <h2>{me.principal}</h2>
              {manager ? (
                <>
                  <p>
                    {operator
                      ? "Fleet operator"
                      : remoteFleet
                        ? "Fleet administrator"
                        : "Fleet manager"}{" "}
                    · {me.max_cells} Cell allocation limit. You can manage all
                    Cells{operator ? "" : " and host admission"}. Guest commands
                    are disabled.
                  </p>
                  <p>Session expires in {minutesLeft()} min.</p>
                  <button onClick={() => void signOut()}>Sign out</button>
                </>
              ) : (
                <>
                  <p>
                    Read-only access through the local console. Credentials stay
                    on this workstation.
                  </p>
                  <code>
                    <Terminal /> cells-ctl overview
                  </code>
                </>
              )}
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
    <Session />
  </QueryClientProvider>,
);
