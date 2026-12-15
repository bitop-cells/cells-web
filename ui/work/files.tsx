import { useLayoutEffect, useRef, useState } from "react";
import { ArrowLeft, ChevronRight, File, Folder, RefreshCw } from "lucide-react";
import "./files.css";

type Action = "entries" | "file";
type Entry = { name: string; kind: "directory" | "file"; size: number | null };
const previewLimit = 32768;
const hexLimit = 256;
const unsafeText =
  /[\x00-\x09\x0b-\x1f\x7f-\x9f\p{Bidi_Control}\u206a-\u206f]/u;

// Match member.rs exactly. A valid listing can still contain children beyond
// the path limit, so check the joined path separately before opening it.
const namePattern = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}$/;
function validPath(path: string) {
  const parts = path.split("/");
  return (
    path.length <= 384 &&
    parts.length <= 8 &&
    parts.every((part) => namePattern.test(part))
  );
}

function exact<K extends string>(
  value: unknown,
  ...keys: K[]
): value is Record<K, unknown> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value) &&
    Object.keys(value).length === keys.length &&
    keys.every((key) => Object.hasOwn(value, key))
  );
}

function validSize(size: unknown): size is number {
  return (
    typeof size === "number" &&
    Number.isSafeInteger(size) &&
    size >= 0 &&
    size <= 8 * 1024 ** 3
  );
}

function listing(raw: unknown) {
  if (
    !exact(raw, "entries", "truncated") ||
    typeof raw.truncated !== "boolean" ||
    !Array.isArray(raw.entries) ||
    raw.entries.length > 128
  )
    throw new Error();

  const entries: Entry[] = [];
  let previous = "";
  for (const item of raw.entries) {
    if (!exact(item, "name", "kind", "size")) throw new Error();
    const { name, kind, size } = item;
    if (typeof name !== "string" || !namePattern.test(name) || name <= previous)
      throw new Error();
    if (kind === "directory" && size === null)
      entries.push({ name, kind, size });
    else if (kind === "file" && validSize(size))
      entries.push({ name, kind, size });
    else throw new Error();
    previous = name;
  }
  return { entries, truncated: raw.truncated };
}

function preview(raw: unknown) {
  if (!exact(raw, "size", "data", "truncated")) throw new Error();
  const { size, data, truncated } = raw;
  if (
    !validSize(size) ||
    typeof truncated !== "boolean" ||
    truncated !== size > previewLimit
  )
    throw new Error();
  const length = Math.min(size, previewLimit);
  if (typeof data !== "string" || data.length !== 4 * Math.ceil(length / 3))
    throw new Error();
  const decoded = atob(data);
  if (decoded.length !== length || btoa(decoded) !== data) throw new Error();
  const bytes = Uint8Array.from(decoded, (c) => c.charCodeAt(0));

  try {
    // A truncated prefix may end in the middle of a UTF-8 character.
    const text = new TextDecoder("utf-8", { fatal: true })
      .decode(bytes, { stream: truncated })
      .replace(/\r\n?/g, "\n")
      .replace(/\t/g, " ");
    if (!unsafeText.test(text))
      return { size, format: "text", content: text, limit: previewLimit };
  } catch {
    // Invalid UTF-8, terminal escapes and directional controls get hex only.
  }
  const hex = Array.from(bytes.subarray(0, hexLimit), (byte) =>
    byte.toString(16).padStart(2, "0"),
  );
  const lines: string[] = [];
  for (let i = 0; i < hex.length; i += 16)
    lines.push(hex.slice(i, i + 16).join(" "));
  return { size, format: "hex", content: lines.join("\n"), limit: hexLimit };
}

function sizeLabel(size: number) {
  return `${size.toLocaleString("en-US")} ${size === 1 ? "byte" : "bytes"}`;
}

type Result = ReturnType<typeof listing> | ReturnType<typeof preview>;

export function Files({
  query,
}: {
  query: (action: "entries" | "file", path: string) => Promise<unknown>;
}) {
  const [target, setTarget] = useState<{ action: Action; path: string }>({
    action: "entries",
    path: "",
  });
  const [result, setResult] = useState<Result | "loading" | "error">("loading");
  const { action, path } = target;
  const parts = path ? path.split("/") : [];
  const busy = result === "loading";
  const count =
    typeof result !== "string" && "entries" in result
      ? result.entries.length
      : undefined;
  const heading = useRef<HTMLHeadingElement>(null);
  const latestQuery = useRef(query);
  useLayoutEffect(() => {
    latestQuery.current = query;
  }, [query]);

  useLayoutEffect(() => {
    let active = true;
    // Skip a discarded mount, including the first effect in Strict Mode.
    queueMicrotask(async () => {
      if (!active) return;
      try {
        const raw = await latestQuery.current(target.action, target.path);
        if (!active) return;
        setResult(target.action === "entries" ? listing(raw) : preview(raw));
      } catch {
        if (active) setResult("error");
      }
    });
    return () => {
      active = false;
    };
  }, [target]);

  function open(action: Action, path: string) {
    if (busy || (path === "" ? action !== "entries" : !validPath(path))) return;
    heading.current?.focus();
    setResult("loading");
    setTarget({ action, path });
  }

  return (
    <section
      className="cloud-panel guest-files"
      aria-label="Files"
      aria-busy={busy}
      data-files=""
      data-path={path}
      data-state={typeof result === "string" ? result : action}
    >
      <div className="panel-heading">
        <div>
          <h2 ref={heading} tabIndex={-1}>
            Files
          </h2>
          <span>Read-only</span>
        </div>
        {path && (
          <button
            type="button"
            data-files-back=""
            disabled={busy}
            onClick={() => open("entries", parts.slice(0, -1).join("/"))}
          >
            <ArrowLeft size={15} aria-hidden="true" />
            Back
          </button>
        )}
        <button
          type="button"
          data-files-refresh=""
          disabled={busy}
          onClick={() => open(action, path)}
        >
          <RefreshCw size={15} aria-hidden="true" />
          Refresh
        </button>
      </div>
      <nav aria-label="File path">
        <ol role="list">
          {["Root", ...parts].map((name, i) => {
            const folder = parts.slice(0, i).join("/");
            return (
              <li key={folder}>
                {i > 0 && <ChevronRight size={14} aria-hidden="true" />}
                {i === parts.length ? (
                  <span aria-current="location">{name}</span>
                ) : (
                  <button
                    type="button"
                    data-crumb={folder}
                    title={name}
                    disabled={busy}
                    onClick={() => open("entries", folder)}
                  >
                    {name}
                  </button>
                )}
              </li>
            );
          })}
        </ol>
        {count !== undefined && (
          <span role="status">
            {count} {count === 1 ? "item" : "items"}
          </span>
        )}
      </nav>
      {busy ? (
        <p role="status">
          {action === "file" ? "Opening file…" : "Loading folder…"}
        </p>
      ) : result === "error" ? (
        <p role="alert">
          Couldn’t load this {action === "file" ? "file" : "folder"}. Refresh to
          try again.
        </p>
      ) : "entries" in result ? (
        <>
          {result.truncated && (
            <p role="status" data-truncated="">
              Listing truncated. Some items aren’t shown.
            </p>
          )}
          {result.entries.length ? (
            <ul role="list" aria-label="Folder contents">
              {result.entries.map(({ name, kind, size }) => {
                const child = path ? `${path}/${name}` : name;
                const allowed = validPath(child);
                const Icon = kind === "directory" ? Folder : File;
                return (
                  <li key={name}>
                    <button
                      type="button"
                      data-entry={name}
                      data-kind={kind}
                      data-size={size}
                      disabled={!allowed}
                      onClick={() =>
                        open(kind === "file" ? "file" : "entries", child)
                      }
                    >
                      <Icon size={17} aria-hidden="true" />
                      <span>{name}</span>
                      <span className="file-size">
                        {size === null ? "Folder" : sizeLabel(size)}
                        {!allowed && <span>Path limit reached</span>}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : (
            <p role="status">
              {result.truncated ? "No items to show." : "This folder is empty."}
            </p>
          )}
        </>
      ) : (
        <div className="file-view" data-size={result.size}>
          <p role="status">
            {result.format === "text" ? "UTF-8 text" : "Binary · Hex"} ·{" "}
            {sizeLabel(result.size)}
            {result.size > result.limit && (
              <span data-truncated="">
                Truncated to the first {sizeLabel(result.limit)}.
              </span>
            )}
          </p>
          {result.size ? (
            <pre
              role="region"
              aria-label={`Preview of ${parts.at(-1)}`}
              data-preview={result.format}
              tabIndex={0}
            >
              {result.content}
            </pre>
          ) : (
            <p>This file is empty.</p>
          )}
        </div>
      )}
    </section>
  );
}
