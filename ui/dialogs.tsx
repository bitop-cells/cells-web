import { useEffect, useRef, useState } from "react";
import { Check, Copy, X } from "lucide-react";
import { sizes, fits, validName, type Fleet } from "./model";
import type { Action } from "./management";
import { pagesFor } from "./navigation";
export type Panel = "reconcile" | "confirm" | "search" | "plan" | "account";
export function Planner({
  fleet,
  review,
  draft,
  quota,
}: {
  fleet: Fleet;
  draft?: Extract<Action, { verb: "create" }>;
  quota?: number;
  review?: (a: Action) => void;
}) {
  const [start, setStart] = useState(draft?.start ?? true);
  const [name, setName] = useState(draft?.name ?? "dev-01");
  const [image, setImage] = useState(draft?.image ?? "ubuntu");
  const [size, setSize] = useState<keyof typeof sizes>(draft?.class ?? "micro");
  const [network, setNetwork] = useState(draft?.network ?? "none");
  const [ttl, setTtl] = useState(String(draft?.ttl ?? 1800));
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
      <h2>{review ? "Create a Cell" : "Plan a Cell"}</h2>
      <p>
        {review
          ? "Private hosts only. Your limit is " +
            quota +
            " Cells, including stopped allocations."
          : "Prepare a command for your terminal. This viewer cannot create a Cell."}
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
      {review ? (
        <>
          <label>
            Initial state
            <select
              value={start ? "run" : "stop"}
              onChange={(e) => setStart(e.target.value === "run")}
            >
              <option value="run">Start immediately</option>
              <option value="stop">Leave stopped</option>
            </select>
          </label>
          <button
            className="primary"
            disabled={!command || taken || !fleet.cells || !count}
            onClick={() =>
              review({
                verb: "create",
                name,
                image,
                class: size,
                network,
                ttl: Number(ttl),
                start,
              })
            }
          >
            Review creation
          </button>
        </>
      ) : (
        <>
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
      )}
    </>
  );
}
export function Finder({
  fleet,
  close,
  manager,
  services,
}: {
  fleet: Fleet;
  close: () => void;
  manager: boolean;
  services: boolean;
}) {
  const [q, setQ] = useState("");
  const links = [
    ...(manager && !fleet.cells && /^c-[0-9a-f]{32}$/.test(q.trim())
      ? [["cells/" + q.trim(), q.trim(), "Check owner"]]
      : []),
    ...pagesFor(services).map(([path, title]) => [path, title, "Page"]),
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
export function Modal({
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
