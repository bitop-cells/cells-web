import { useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { Terminal } from "@xterm/headless";
import { CornerDownLeft } from "lucide-react";
import { ack, readFrame, size, type Channel, type Frame } from "./channel";

type Run = { text: string; style: string };
type Screen = { lines: Run[][]; cols: number; rows: number };

// Use the terminal as a byte parser only. No host integrations, generated
// responses, links, titles or clipboard handlers. All output is React text.
function screen(term: Terminal): Screen {
  const buffer = term.buffer.active;
  const lines: Run[][] = [];
  const cell = buffer.getNullCell();
  for (let y = 0; y < buffer.length; y++) {
    const line = buffer.getLine(y);
    if (!line) continue;
    const runs: Run[] = [];
    for (let x = 0; x < term.cols; x++) {
      const c = line.getCell(x, cell);
      if (!c || !c.getWidth()) continue;
      const cursor =
        y === buffer.baseY + buffer.cursorY && x === buffer.cursorX;
      const color =
        c.isFgPalette() && c.getFgColor() < 16
          ? " c" + (c.getFgColor() % 8)
          : "";
      const style = cursor
        ? "caret"
        : (c.isBold() ? "bold" : "") +
          color +
          (c.isInverse() ? " inverse" : "");
      const text = c.isInvisible()
        ? " ".repeat(c.getWidth())
        : c
            .getChars()
            .slice(0, 48)
            .replace(/[\x00-\x1f\x7f-\x9f\p{Bidi_Control}]/gu, "�") || " ";
      const last = runs[runs.length - 1];
      if (last?.style === style) last.text += text;
      else runs.push({ style, text });
    }
    lines.push(runs);
  }
  return { lines, cols: term.cols, rows: term.rows };
}

const keys: Record<string, string> = {
  Enter: "\r",
  Backspace: "\x7f",
  Escape: "\x1b",
  Delete: "\x1b[3~",
  Home: "\x1b[H",
  End: "\x1b[F",
  ArrowUp: "\x1b[A",
  ArrowDown: "\x1b[B",
  ArrowLeft: "\x1b[D",
  ArrowRight: "\x1b[C",
  PageUp: "\x1b[5~",
  PageDown: "\x1b[6~",
};

export function Console({
  channel,
  first,
  hidden,
}: {
  channel: Channel;
  first?: Frame;
  hidden: boolean;
}) {
  const [view, setView] = useState<Screen>({ ...size, lines: [] });
  const [notice, setNotice] = useState("");
  const [done, setDone] = useState(false);
  const box = useRef<HTMLPreElement>(null);
  const char = useRef<HTMLSpanElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const controls = useRef<{
    push: (text: string) => void;
    wake: () => void;
  } | null>(null);
  const follow = useRef(true);
  const paused = useRef(hidden);
  useLayoutEffect(() => {
    paused.current = hidden;
    if (!hidden) {
      input.current?.focus({ preventScroll: true });
      controls.current?.wake();
    }
  }, [hidden]);
  useLayoutEffect(() => {
    const el = box.current;
    if (el && follow.current && !hidden) el.scrollTop = el.scrollHeight;
  }, [view, hidden]);

  useLayoutEffect(() => {
    const el = box.current!,
      measure = char.current!;
    const term = new Terminal({
      ...size,
      scrollback: 80,
      logLevel: "off",
      allowProposedApi: true,
    });
    let ended = false;
    let busy = false;
    let next = 0;
    let timer: number | undefined;
    let pending = "";
    let sequence = first?.sequence ?? 0;
    let cursor = first?.cursor ?? 0;
    let recovered = first;
    // A resumed PTY can have a different width from the previous tab.
    let syncSize = !!first;
    const encode = new TextEncoder();
    function wake(delay = 0) {
      if (ended || busy || paused.current || document.hidden) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(
        pump,
        Math.max(delay, next - performance.now()),
      );
    }

    async function pump() {
      if (ended || busy || paused.current || document.hidden) return;
      busy = true;
      let delay = 0;
      try {
        const cols = Math.min(
          160,
          Math.max(
            20,
            Math.floor(
              (el.clientWidth - 2) / measure.getBoundingClientRect().width,
            ),
          ),
        );
        const rows = cols < 55 ? 16 : 24;
        next = performance.now() + 90;
        if (
          !recovered &&
          (syncSize || term.cols !== cols || term.rows !== rows)
        ) {
          const raw = await channel.send({
            action: "resize",
            sequence: sequence + 1,
            rows,
            cols,
          });
          if (ended) return;
          sequence = ack(raw, sequence + 1);
          term.resize(cols, rows);
          syncSize = false;
          setView(screen(term));
        } else if (!recovered && pending) {
          const data = btoa(String.fromCharCode(...encode.encode(pending)));
          // Never restore pending bytes on failure. Only the server knows
          // whether the input reached the shell.
          pending = "";
          const raw = await channel.send({
            action: "input",
            sequence: sequence + 1,
            data,
          });
          if (ended) return;
          sequence = ack(raw, sequence + 1);
        } else {
          const frame =
            recovered ??
            readFrame(await channel.send({ action: "read", cursor }));
          recovered = undefined;
          if (ended) return;
          if (frame.sequence !== sequence || frame.cursor !== cursor)
            throw Error();
          if (frame.done) {
            ended = true;
            setDone(true);
            return;
          }
          if (frame.bytes.length) {
            await new Promise<void>((ok) => term.write(frame.bytes, ok));
            if (ended) return;
            setView(screen(term));
          } else if (!pending && !syncSize) delay = 280;
          cursor = frame.next;
        }
      } catch {
        if (!ended) channel.fail();
      } finally {
        busy = false;
        wake(delay);
      }
    }

    controls.current = {
      wake,
      push(text) {
        if (ended || paused.current || !text) return;
        if (text.length > 4096 || encode.encode(pending + text).length > 4096) {
          setNotice("Input too long. The last edit wasn’t sent.");
          return;
        }
        pending += text;
        follow.current = true;
        setNotice("");
        wake();
      },
    };
    const observer = new ResizeObserver(() => wake(90));
    observer.observe(el);
    observer.observe(measure);
    const visible = () => wake();
    document.addEventListener("visibilitychange", visible);
    wake();
    return () => {
      ended = true;
      pending = "";
      controls.current = null;
      window.clearTimeout(timer);
      observer.disconnect();
      document.removeEventListener("visibilitychange", visible);
      term.dispose();
    };
  }, [channel, first]);

  function key(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.metaKey || e.altKey || e.nativeEvent.isComposing) return;
    const value =
      e.ctrlKey && /^[a-z]$/i.test(e.key)
        ? String.fromCharCode(e.key.toUpperCase().charCodeAt(0) - 64)
        : Object.hasOwn(keys, e.key)
          ? keys[e.key]
          : undefined;
    if (value) {
      e.preventDefault();
      controls.current?.push(value);
    }
  }
  return (
    <section aria-label="Shell" hidden={hidden} className="shell-screen">
      <div className="shell-title">
        <span>{done ? "Shell exited" : "Ubuntu · /work"}</span>
        <span>
          {view.cols} × {view.rows}
        </span>
      </div>
      <div className="shell-viewport">
        <span aria-hidden="true" ref={char}>
          M
        </span>
        <pre
          ref={box}
          aria-label="Terminal output"
          data-output=""
          onClick={() => {
            if (!window.getSelection()?.toString()) input.current?.focus();
          }}
          onScroll={(e) => {
            const node = e.currentTarget;
            follow.current =
              node.scrollHeight - node.scrollTop - node.clientHeight < 30;
          }}
        >
          {view.lines.map((line, i) => (
            <div key={i}>
              {line.map((run, j) =>
                run.style ? (
                  <span key={j} className={run.style}>
                    {run.text}
                  </span>
                ) : (
                  run.text
                ),
              )}
            </div>
          ))}
        </pre>
      </div>
      {!done && (
        <div className="shell-keys">
          <CornerDownLeft size={14} aria-hidden="true" />
          <textarea
            aria-label="Terminal input"
            ref={input}
            rows={1}
            autoCorrect="off"
            autoCapitalize="off"
            autoComplete="off"
            spellCheck={false}
            placeholder="Type in the shell"
            onKeyDown={key}
            onPaste={(e) => {
              e.preventDefault();
              const text = e.clipboardData.getData("text/plain");
              if (/[\u0000-\u001f\u007f-\u009f\p{Bidi_Control}]/u.test(text))
                setNotice("Paste a single line without control characters.");
              else controls.current?.push(text);
            }}
            onDrop={(e) => e.preventDefault()}
            onChange={(e) => {
              if ((e.nativeEvent as InputEvent).isComposing) return;
              controls.current?.push(e.currentTarget.value);
              e.currentTarget.value = "";
            }}
          />
          <button onClick={() => controls.current?.push("\t")}>Tab</button>
          <button onClick={() => controls.current?.push("\x03")}>Ctrl+C</button>
        </div>
      )}
      {notice && <p role="alert">{notice}</p>}
    </section>
  );
}
