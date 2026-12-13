import { useEffect, useRef, useState } from "react";
import { ChevronDown, Check, Layers, Server } from "lucide-react";
import "./space.css";

export function Spaces({ fleet = false }: { fleet?: boolean }) {
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const close = (e: PointerEvent) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", close);
    return () => document.removeEventListener("pointerdown", close);
  }, [open]);
  const title = fleet ? "Administration" : "My work";
  return (
    <div
      className={"spaces " + (fleet ? "from-admin" : "from-work")}
      ref={root}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false);
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          setOpen(false);
          trigger.current?.focus();
        }
      }}
    >
      <button
        ref={trigger}
        aria-label={"Switch workspace, " + title}
        aria-expanded={open}
        aria-controls="workspace-links"
        onClick={() => setOpen(!open)}
      >
        <svg width="26" height="26" viewBox="0 0 36 36" aria-hidden="true">
          <path fill="#2455e6" d="M1 26 6.67 23 18 29 29.33 23 35 26 18 35Z" />
          <path fill="#548efb" d="M1 18 6.67 15 18 21 29.33 15 35 18 18 27Z" />
          <path fill="#94c4ff" d="M18 1 35 10 18 19 1 10Z" />
        </svg>
        <span>Bitop Cells</span>
        <ChevronDown size={15} />
      </button>
      <div id="workspace-links" hidden={!open}>
        <a href="/work" aria-current={!fleet ? "page" : undefined}>
          <Layers size={17} />
          My work{!fleet && <Check size={16} />}
        </a>
        <a href="/admin" aria-current={fleet ? "page" : undefined}>
          <Server size={17} />
          Administration{fleet && <Check size={16} />}
        </a>
      </div>
    </div>
  );
}
