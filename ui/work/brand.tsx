import { useEffect, useState } from "react";
import { rememberLink } from "./returnLink";
import { ArrowRight, Clock3, LockKeyhole, RefreshCw } from "lucide-react";

export function Brand() {
  return (
    <div className="brand">
      <svg width="32" height="32" viewBox="0 0 36 36" aria-hidden="true">
        <path fill="#346ffc" d="M18 17 35 26 18 35 1 26Z" />
        <path
          fill="#78adff"
          stroke="var(--bg)"
          strokeWidth="1.7"
          d="M18 9 35 18 18 27 1 18Z"
        />
        <path
          fill="#b3dcff"
          stroke="var(--bg)"
          strokeWidth="1.7"
          d="M18 1 35 10 18 19 1 10Z"
        />
      </svg>
      Bitop Cells
    </div>
  );
}

// The same three layers as the Cells mark on an isometric grid.
function Layers() {
  return (
    <svg className="layers" viewBox="0 0 600 530" aria-hidden="true">
      <defs>
        <linearGradient id="edge">
          <stop stopColor="#123ab6" />
          <stop offset=".5" stopColor="#5b9bff" />
          <stop offset=".52" stopColor="#2a57d9" />
          <stop offset="1" stopColor="#71a7ff" />
        </linearGradient>
        <linearGradient id="base" x2=".5" y2="1">
          <stop stopColor="#173cbd" />
          <stop offset="1" stopColor="#5c9bff" />
        </linearGradient>
        <linearGradient id="middle" x2=".3" y2="1">
          <stop stopColor="#5889ff" />
          <stop offset="1" stopColor="#a1ccff" />
        </linearGradient>
        <linearGradient id="top" x2=".8" y2="1">
          <stop stopColor="#fff" />
          <stop offset=".6" stopColor="#deefff" />
          <stop offset="1" stopColor="#a4ceff" />
        </linearGradient>
        <pattern id="mesh" width="64" height="36" patternUnits="userSpaceOnUse">
          <path
            d="M0 0 64 36 M0 36 64 0"
            stroke="currentColor"
            strokeWidth=".65"
            opacity=".3"
          />
          <circle cx="32" cy="18" r="1.55" fill="currentColor" />
        </pattern>
        <radialGradient id="fade">
          <stop offset=".38" stopColor="white" />
          <stop offset="1" stopColor="white" stopOpacity="0" />
        </radialGradient>
        <mask id="grid">
          <rect width="600" height="530" fill="url(#fade)" />
        </mask>
        <path
          id="plate"
          d="M-156-10-18-88Q0-98 18-88L156-10Q174 0 156 10L18 88Q0 98-18 88L-156 10Q-174 0-156-10Z"
        />
        <path
          id="depth"
          fill="url(#edge)"
          d="M-165 0V14Q-165 20-156 24L-18 102Q0 112 18 102L156 24Q165 20 165 14V0L0 77Z"
        />
        <filter id="shade" x="-40%" y="-100%" width="180%" height="300%">
          <feGaussianBlur stdDeviation="18" />
        </filter>
      </defs>
      <rect width="600" height="530" fill="url(#mesh)" mask="url(#grid)" />
      <g transform="translate(300 270)">
        <path
          d="M0 88 -234 -44 M0 88 234 -44 M0 -88 -234 44 M0 -88 234 44 M0 88V-210"
          fill="none"
          stroke="currentColor"
          strokeDasharray="5 6"
        />
        {["base", "middle", "top"].map((tone, i) => (
          <g key={tone} transform={`translate(0 ${80 - i * 80})`}>
            <use
              href="#plate"
              transform="translate(0 41) scale(.88)"
              fill="#012eaa"
              filter="url(#shade)"
              opacity=".43"
            />
            <use href="#depth" opacity={i === 2 ? 0.65 : 1} />
            <use
              href="#plate"
              stroke="#f4f9ff"
              strokeWidth="1.4"
              fill={`url(#${tone})`}
            />
            <use
              href="#plate"
              transform="scale(.90)"
              fill="none"
              stroke="white"
              opacity=".48"
            />
            <path
              d="M-127 33 -104 46"
              stroke="#c4f6ff"
              strokeWidth="4"
              strokeLinecap="round"
            />
            <g fill="#deefff">
              <circle cx="110" cy="43" r="2.3" />
              <circle cx="120" cy="37" r="2.3" />
              <circle cx="130" cy="31" r="2.3" />
            </g>
          </g>
        ))}
        <g transform="translate(0 -80)">
          <path
            d="M-80 -47 80 47M80 -47-80 47"
            stroke="#75a6f4"
            strokeDasharray="3 4"
          />
          <use
            href="#plate"
            transform="scale(.4)"
            fill="#4d80ec"
            opacity=".25"
          />
          <use
            href="#plate"
            transform="translate(0 -7) scale(.4)"
            fill="url(#base)"
            stroke="white"
            strokeWidth="4"
          />
          <path
            d="M-23 -5 -5 5 25 -13"
            fill="none"
            stroke="white"
            strokeWidth="7"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </g>
        <path
          d="M-117 77V-141M117 77V-141M0 163V10"
          stroke="#93c6ff"
          strokeWidth="1.6"
          strokeDasharray="4 5"
        />
        <g stroke="var(--bg)" strokeWidth="3" fill="currentColor">
          <circle cx="-117" cy="-141" r="5" />
          <circle cx="117" cy="-141" r="5" />
          <circle cx="-234" cy="44" r="5" />
          <circle cx="234" cy="-44" r="5" />
        </g>
      </g>
    </svg>
  );
}

export const loginError = () => {
  switch (new URLSearchParams(location.search).get("error")) {
    case "access":
      return "Your account doesn’t have access to this workspace.";
    case "expired":
      return "Your admin session expired. Sign in again to continue.";
    case "login":
      return "Sign-in didn’t finish. Please try again.";
    case "unavailable":
      return "The sign-in service is unavailable. Please try again later.";
    default:
      return null;
  }
};

export function Login({ message }: { message: string | null }) {
  return (
    <main className="welcome">
      <Brand />
      <section>
        <div className="prompt">
          <h1>Welcome to Cells</h1>
          <p>
            See your agents, their Cells and the results of runs across your
            projects.
          </p>
          {message && (
            <p className="alert" role="alert">
              {message}
            </p>
          )}
          <a className="primary" href="/auth/login" onClick={rememberLink}>
            Sign in <ArrowRight size={19} />
          </a>
        </div>
        <Layers />
      </section>
      <small>
        <LockKeyhole size={14} /> Private workspace
      </small>
    </main>
  );
}

const WARN_WINDOW_SECONDS = 300;

export function SessionExpiryBanner({
  deadline,
  onRenew,
}: {
  deadline: number;
  onRenew: () => Promise<{ ok: boolean; error?: string }>;
}) {
  const [now, setNow] = useState(Date.now);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 15000);
    return () => window.clearInterval(timer);
  }, []);

  const secondsLeft = Math.ceil((deadline - now) / 1000);
  if (secondsLeft <= 0 || secondsLeft > WARN_WINDOW_SECONDS) return null;
  const minutes = Math.max(1, Math.ceil(secondsLeft / 60));

  const handleRenew = async () => {
    setBusy(true);
    setError(null);
    const res = await onRenew();
    setBusy(false);
    if (res.ok) {
      setNow(Date.now());
    } else if (res.error) {
      setError(res.error);
    }
  };

  return (
    <section
      className="session-banner"
      role="status"
      aria-label="Session expiry warning"
    >
      <div className="wrap session-banner-inner">
        <span>
          <Clock3 size={15} aria-hidden="true" />
          Session expires in {minutes} min. Renew in place to keep unsaved form
          work.
        </span>
        {error && <span className="session-banner-err">{error}</span>}
        <button
          type="button"
          className="session-renew-btn"
          disabled={busy}
          onClick={() => void handleRenew()}
        >
          <RefreshCw size={14} aria-hidden="true" />
          {busy ? "Renewing…" : "Renew Session"}
        </button>
      </div>
    </section>
  );
}
