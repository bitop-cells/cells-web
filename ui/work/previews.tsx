import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Clock3, Image, RefreshCw, X } from "lucide-react";
import { z } from "zod";
import { portalRequest } from "../session";
import { Unavailable } from "./tasks";
import { workspace } from "./workspace";
import "./previews.css";

const epoch = workspace.shape.observed_at;
const agent = workspace.shape.agents.element.shape;
const preview = z.strictObject({
  preview_id: z.string().regex(/^[a-f0-9]{32}$/),
  agent: agent.name,
  cell_id: agent.cells.element.shape.id,
  generation: z.int().positive().max(Number.MAX_SAFE_INTEGER),
  port: z
    .int()
    .min(1024)
    .max(65535)
    .refine((port) => port !== 3128),
  expires_at: epoch,
});
type Preview = z.infer<typeof preview>;

function validLifetime(item: Preview, observed: number) {
  return item.expires_at > observed && item.expires_at <= observed + 60;
}

export const previews = z
  .strictObject({ observed_at: epoch, previews: z.array(preview).max(256) })
  .refine(
    ({ observed_at, previews }) =>
      new Set(previews.map((p) => p.cell_id)).size === previews.length &&
      previews.every(
        (p, i) =>
          (i === 0 || previews[i - 1].preview_id < p.preview_id) &&
          validLifetime(p, observed_at),
      ),
  );

const maxBytes = 256 * 1024;
function staticPng(value: string) {
  if (value.length > 4 * Math.ceil(maxBytes / 3)) return false;
  let bytes: string;
  try {
    bytes = atob(value);
  } catch {
    return false;
  }
  // atob alone also accepts whitespace, missing padding and noncanonical bits.
  if (
    bytes.length > maxBytes ||
    btoa(bytes) !== value ||
    !bytes.startsWith("\x89PNG\r\n\x1a\n\0\0\0\rIHDR") ||
    !bytes.endsWith("\0\0\0\0IEND\xaeB\x60\x82")
  )
    return false;

  const data = new DataView(
    Uint8Array.from(bytes, (s) => s.charCodeAt(0)).buffer,
  );
  const width = data.getUint32(16);
  const height = data.getUint32(20);
  if (
    width !== 960 ||
    height !== 540 ||
    bytes.slice(24, 29) !== "\x08\x02\0\0\0"
  )
    return false;
  // Match the fixed RGB image the portal accepts. No ancillary chunks.
  let hasImage = false;
  for (let at = 33; at + 12 <= bytes.length;) {
    const size = data.getUint32(at);
    const type = bytes.slice(at + 4, at + 8);
    at += 12 + size;
    if (type === "IEND") return hasImage && !size && at === bytes.length;
    if (type !== "IDAT") return false;
    if (size > 0) hasImage = true;
  }
  return false;
}

export const capture = z
  .strictObject({
    observed_at: epoch,
    preview,
    png: z.string().refine(staticPng),
  })
  .refine(({ preview, observed_at }) => validLifetime(preview, observed_at));

function samePreview(a: Preview, b: Preview) {
  return (
    a.preview_id === b.preview_id &&
    a.cell_id === b.cell_id &&
    a.agent === b.agent &&
    a.generation === b.generation &&
    a.port === b.port &&
    a.expires_at === b.expires_at
  );
}

type Cell = { id: string; name: string; agent: string; created_at: number };
type Props = {
  csrf: string;
  inventory: z.infer<typeof workspace> & { receivedAt: number; offset: number };
  refreshing: boolean;
  cells: Cell[];
  filter: string;
};
type Selection = { item: Preview; cell: Cell; filter: string; png?: string };

export default function Previews({
  csrf,
  inventory,
  refreshing,
  cells,
  filter,
}: Props) {
  const client = useQueryClient();
  const [previewOffset, setPreviewOffset] = useState(-Infinity);
  const offset = Math.max(previewOffset, inventory.offset);
  // Include time in transit. An older sample must never extend a deadline.
  function observe(seconds: number, started: number) {
    const next = seconds * 1000 - started;
    setPreviewOffset((previous) => Math.max(previous, next));
    return Math.max(offset, next);
  }

  const list = useQuery({
    queryKey: ["workspace-previews", inventory.receivedAt],
    enabled: !refreshing,
    networkMode: "always",
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    gcTime: 0,
    queryFn: async ({ signal }) => {
      const started = performance.now();
      const response = await portalRequest(
        { csrf, workspace: true, previews: true },
        signal,
      );
      if (response.status !== 200) throw new Unavailable(response.status);
      const sample = previews.parse(await response.json());
      signal.throwIfAborted();
      observe(sample.observed_at, started);
      return sample;
    },
  });

  const [active, setActive] = useState<Selection>();
  const [used, setUsed] = useState(() => new Set<string>());
  const [failed, setFailed] = useState(false);
  const request = useRef<AbortController | null>(null);
  const refreshButton = useRef<HTMLButtonElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const now = Math.floor((performance.now() + offset) / 1000);
  const visible = new Map(cells.map((cell) => [cell.id, cell]));
  // The assignment list hides stale observations, but their generation still
  // matters when checking whether a snapshot belongs to this Cell.
  const observations = new Map(
    inventory.agents.flatMap((a) =>
      a.cells.map((c) => [c.id, c.observation] as const),
    ),
  );
  function matches(item: Preview) {
    const sample = observations.get(item.cell_id);
    return (
      item.expires_at > now &&
      visible.get(item.cell_id)?.agent === item.agent &&
      (!sample ||
        (sample.state === "running" &&
          item.generation === sample.generation &&
          item.expires_at <= sample.expires_at))
    );
  }
  const choices = list.isSuccess
    ? list.data.previews.filter((p) => matches(p) && !used.has(p.preview_id))
    : [];

  // A successful read consumes the listing. Keep the image only while the
  // exact assignment, search and deadline still match, independently of GET.
  const owner = active && visible.get(active.item.cell_id);
  const current =
    active &&
    !list.isError &&
    active.filter === filter &&
    owner &&
    owner.name === active.cell.name &&
    owner.created_at === active.cell.created_at &&
    matches(active.item)
      ? active
      : undefined;
  const countdown = !!current || choices.length > 0;
  const [, tick] = useState(0);
  useEffect(() => {
    if (!countdown) return;
    const delay = (now + 1) * 1000 - offset - performance.now();
    const timer = window.setTimeout(
      () => tick(performance.now()),
      Math.max(1, delay + 1),
    );
    return () => window.clearTimeout(timer);
  }, [now, offset, countdown]);

  const close = useCallback(() => {
    request.current?.abort();
    request.current = null;
    setActive(undefined);
    if (
      document.activeElement === closeButton.current ||
      document.activeElement === document.body
    )
      refreshButton.current?.focus();
  }, []);
  useLayoutEffect(() => {
    // A cached page must not redisplay a consumed image on back navigation.
    window.addEventListener("pagehide", close);
    return () => {
      request.current?.abort();
      window.removeEventListener("pagehide", close);
    };
  }, [close]);
  useLayoutEffect(() => {
    if (active && !current) close();
  }, [active, current, close]);
  useLayoutEffect(() => {
    closeButton.current?.focus();
  }, [current?.item.preview_id]);
  useEffect(() => setFailed(false), [filter, inventory.receivedAt]);

  async function open(item: Preview) {
    const started = performance.now();
    const cell = visible.get(item.cell_id);
    if (
      !cell ||
      request.current ||
      used.has(item.preview_id) ||
      !matches(item) ||
      started + offset >= item.expires_at * 1000 ||
      !list.isSuccess
    )
      return;
    const controller = new AbortController();
    request.current = controller;
    // Even a timeout may mean the server consumed this one-use ID.
    setUsed((previous) => new Set(previous).add(item.preview_id));
    setFailed(false);
    const selection = { item, cell, filter };
    setActive(selection);
    try {
      const response = await portalRequest(
        { csrf, workspace: true, previews: { preview_id: item.preview_id } },
        controller.signal,
      );
      controller.signal.throwIfAborted();
      if (response.status === 401 || response.status === 403) {
        // Recheck access through the inventory's existing session handler.
        void client.invalidateQueries({ queryKey: ["workspace"], exact: true });
      }
      if (response.status !== 200) throw new Error();
      const result = capture.parse(await response.json());
      controller.signal.throwIfAborted();
      if (
        !samePreview(result.preview, item) ||
        result.observed_at < list.data.observed_at
      )
        throw new Error();
      const latest = observe(result.observed_at, started);
      if (performance.now() + latest >= item.expires_at * 1000) {
        close();
        return;
      }
      setActive({ ...selection, png: result.png });
    } catch {
      if (!controller.signal.aborted) {
        close();
        setFailed(true);
      }
    }
  }

  return (
    <section className="cloud-panel app-previews" aria-label="App snapshots">
      <div className="panel-heading">
        <div>
          <h2>App snapshots</h2>
          <p>Each snapshot opens once as a static image.</p>
        </div>
        <button
          type="button"
          ref={refreshButton}
          disabled={refreshing || list.isFetching}
          onClick={() => {
            setFailed(false);
            void list.refetch();
          }}
        >
          <RefreshCw size={15} aria-hidden="true" />
          Refresh snapshots
        </button>
      </div>
      {failed && (
        <p role="alert">
          Couldn’t open this snapshot. Ask your agent for a new one.
        </p>
      )}
      {current ? (
        <figure aria-label={`App preview for ${current.cell.name}`}>
          <figcaption>
            <div>
              <span role="status">
                {current.png ? "Static image" : "Opening snapshot…"}
              </span>
              <p>
                {current.cell.name} · {current.item.agent} · Port{" "}
                {current.item.port}
              </p>
            </div>
            <span role="timer">Closes in {current.item.expires_at - now}s</span>
            <button type="button" ref={closeButton} onClick={close}>
              <X size={16} aria-hidden="true" />
              Close preview
            </button>
          </figcaption>
          {current.png && (
            <img
              alt={`Static image of ${current.cell.name} on port ${current.item.port}`}
              src={`data:image/png;base64,${current.png}`}
              draggable={false}
              onError={() => {
                close();
                setFailed(true);
              }}
            />
          )}
        </figure>
      ) : list.isError ? (
        <p role="alert">Snapshots unavailable. Refresh to check again.</p>
      ) : list.isPending ? (
        <p role="status">Checking for snapshots…</p>
      ) : choices.length ? (
        <ul role="list">
          {choices.map((item) => {
            const cell = visible.get(item.cell_id)!;
            return (
              <li key={item.preview_id}>
                <div>
                  <strong>{cell.name}</strong>
                  <p>
                    {item.agent} · Port {item.port}
                  </p>
                </div>
                <span role="timer">
                  <Clock3 size={14} aria-hidden="true" />
                  Expires in {item.expires_at - now}s
                </span>
                <button
                  type="button"
                  aria-label={`View snapshot for ${cell.name} on port ${item.port}`}
                  onClick={() => void open(item)}
                >
                  <Image size={16} aria-hidden="true" />
                  View snapshot
                </button>
              </li>
            );
          })}
        </ul>
      ) : !failed ? (
        <p role="status">No snapshots available for these Cells.</p>
      ) : null}
    </section>
  );
}
