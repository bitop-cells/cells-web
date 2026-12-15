import { useCallback, useLayoutEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Clock3, FolderOpen, RefreshCw, SquareTerminal, X } from "lucide-react";
import { portalRequest } from "../session";
import { Unavailable } from "./tasks";
import type { Cell } from "./workspace";
import { Channel, listing, sameGrant, type Frame, type Offer } from "./channel";
import { Files } from "./files";
import { Console } from "./terminal";
import "./access.css";

type Props = { csrf: string; offset: number; cells: Cell[]; filter: string };
type Selection = {
  channel: Channel;
  cell: Cell;
  filter: string;
  status: "opening" | "ready" | "closing";
  first?: Frame;
};

function action(o: Offer) {
  if (o.access === "files") return o.attached ? "Resume files" : "Browse files";
  return o.attached ? "Resume terminal" : "Open terminal";
}

export default function MemberAccess({ csrf, offset, cells, filter }: Props) {
  const client = useQueryClient();
  const ref = useRef<Channel | null>(null);
  const [selection, setSelection] = useState<Selection>();
  const [message, setMessage] = useState("");
  const [clock, setClock] = useState(offset);
  const current = Math.max(clock, offset);
  const [files, setFiles] = useState(false);
  const list = useQuery({
    queryKey: ["agent-access"],
    retry: false,
    networkMode: "always",
    refetchInterval: selection ? 3000 : 10000,
    gcTime: 0,
    queryFn: async ({ signal }) => {
      const start = performance.now();
      const r = await portalRequest(
        { csrf, workspace: true, access: true },
        signal,
      );
      if (r.status !== 200) throw new Unavailable(r.status);
      const result = listing.parse(await r.json());
      signal.throwIfAborted();
      const at = result.observed_at * 1000;
      if (
        at < start + current - 5500 ||
        at > performance.now() + current + 5500
      )
        throw Error();
      setClock((old) => Math.max(old, at - start));
      return result;
    },
  });
  const now = Math.floor((performance.now() + current) / 1000);
  const available =
    list.isSuccess && now - list.data.observed_at < (selection ? 9 : 20);
  const choices = (available ? list.data.offers : []).flatMap((item) => {
    const cell = cells.find(
      (c) => c.id === item.cell_id && c.agent === item.agent,
    );
    return cell &&
      cell.live?.state === "running" &&
      cell.live.generation === item.generation &&
      item.expires_at > now &&
      item.expires_at <= cell.live.expires_at
      ? [{ item, cell }]
      : [];
  });
  const active =
    selection &&
    choices.some(
      ({ item, cell }) =>
        sameGrant(item, selection.channel.item) &&
        selection.filter === filter &&
        cell.created_at === selection.cell.created_at &&
        cell.name === selection.cell.name,
    )
      ? selection
      : undefined;

  const clear = useCallback((reason: string) => {
    ref.current?.abort();
    ref.current = null;
    setSelection(undefined);
    setMessage(reason);
  }, []);
  useLayoutEffect(() => {
    const hide = () => {
      if (ref.current) clear("Session hidden. Resume to reconnect.");
    };
    window.addEventListener("pagehide", hide);
    return () => {
      ref.current?.abort();
      ref.current = null;
      window.removeEventListener("pagehide", hide);
    };
  }, [clear]);
  useLayoutEffect(() => {
    if (selection && !active)
      clear("Access is no longer available in this view.");
  }, [selection, active, clear]);

  async function open(item: Offer, cell: Cell) {
    if (ref.current || current + performance.now() >= item.expires_at * 1000)
      return;
    const channel = new Channel(item, csrf, current, (auth) => {
      if (channel !== ref.current) return;
      clear(
        item.access === "terminal"
          ? "Connection interrupted. Resume to check the shell before sending more input."
          : "Couldn’t confirm file access. Refresh to check for an active session.",
      );
      if (auth)
        void client.invalidateQueries({ queryKey: ["workspace"], exact: true });
      void list.refetch();
    });
    ref.current = channel;
    setFiles(item.access === "files");
    setMessage("");
    setSelection({ channel, cell, filter, status: "opening" });
    try {
      const first = await channel.open();
      if (channel !== ref.current) return;
      setSelection({ channel, cell, filter, status: "ready", first });
      void list.refetch();
    } catch {
      channel.fail();
    }
  }

  async function close({ channel, ...rest }: Selection) {
    if (channel !== ref.current || rest.status !== "ready") return;
    setSelection({ channel, ...rest, status: "closing", first: undefined });
    try {
      await channel.close();
      if (channel !== ref.current) return;
      clear("Session closed.");
      void list.refetch();
    } catch {
      channel.fail();
    }
  }

  return (
    <section className="cloud-panel agent-access" aria-label="Agent access">
      <div className="panel-heading">
        <div>
          <h2>Agent access</h2>
          <p>Temporary access approved by your agent.</p>
        </div>
        {!active && (
          <button
            disabled={list.isFetching}
            onClick={() => {
              setMessage("");
              void list.refetch();
            }}
          >
            <RefreshCw size={15} aria-hidden="true" />
            Refresh access
          </button>
        )}
      </div>
      {message && <p role="status">{message}</p>}
      {active ? (
        <div className="access-session">
          <header>
            <div>
              <strong>{active.cell.name}</strong>
              <span>
                {active.cell.agent} · Generation{" "}
                {active.channel.item.generation}
              </span>
            </div>
            <span role="timer">
              <Clock3 size={14} aria-hidden="true" />
              {active.channel.item.expires_at - now}s left
            </span>
            <button
              disabled={active.status !== "ready"}
              onClick={() => void close(active)}
            >
              <X size={16} aria-hidden="true" />
              Close session
            </button>
          </header>
          {active.status !== "ready" ? (
            <p role="status">
              {active.status === "closing" ? "Closing session…" : "Connecting…"}
            </p>
          ) : (
            <>
              {active.channel.item.access === "terminal" && (
                <>
                  <div role="group" aria-label="Session view">
                    <button
                      aria-pressed={!files}
                      onClick={() => setFiles(false)}
                    >
                      <SquareTerminal size={16} aria-hidden="true" />
                      Terminal
                    </button>
                    <button aria-pressed={files} onClick={() => setFiles(true)}>
                      <FolderOpen size={16} aria-hidden="true" />
                      Files
                    </button>
                  </div>
                  <Console
                    channel={active.channel}
                    first={active.first}
                    hidden={files}
                  />
                </>
              )}
              {files && (
                <Files
                  query={(action, path) =>
                    active.channel.send({ action, path })
                  }
                />
              )}
            </>
          )}
        </div>
      ) : list.isPending ? (
        <p role="status">Checking access…</p>
      ) : !available ? (
        <p role="alert">Can’t check access right now. Refresh to try again.</p>
      ) : choices.length ? (
        <ul>
          {choices.map(({ item, cell }) => {
            const terminal = item.access === "terminal";
            const Icon = terminal ? SquareTerminal : FolderOpen;
            return (
              <li key={item.access_id}>
                <Icon size={21} aria-hidden="true" />
                <div>
                  <strong>{cell.name}</strong>
                  <p>
                    {cell.agent} ·{" "}
                    {terminal
                      ? "Shell access can change this Cell."
                      : "Read-only files in /work."}
                  </p>
                  {item.attached && (
                    <p>Resuming takes over from the previous tab.</p>
                  )}
                </div>
                <span role="timer">
                  <Clock3 size={14} aria-hidden="true" />
                  {item.expires_at - now}s left
                </span>
                <button
                  disabled={list.isFetching}
                  aria-label={action(item) + " for " + cell.name}
                  onClick={() => void open(item, cell)}
                >
                  {action(item)}
                </button>
              </li>
            );
          })}
        </ul>
      ) : (
        <p>No access offers for these Cells.</p>
      )}
    </section>
  );
}
