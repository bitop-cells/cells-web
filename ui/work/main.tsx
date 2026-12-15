import { useEffect, useState, useCallback } from "react";
import { createRoot } from "react-dom/client";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import { portalRequest } from "../session";
import { Brand, Login, loginError } from "./brand";
import { Work } from "./work";
import { session, type Session, Unavailable } from "./tasks";
import { restoreLink } from "./returnLink";
import "./style.css";

type LocalSession = Session & { deadline: number };

function MyWork({
  me,
  onRenew,
  end,
}: {
  me: LocalSession;
  onRenew: () => Promise<{ ok: boolean; error?: string }>;
  end: (message: string | null) => void;
}) {
  const [client] = useState(
    () =>
      new QueryClient({
        queryCache: new QueryCache({
          onError: (error, query) => {
            if (
              error instanceof Unavailable &&
              (error.status === 401 || error.status === 403)
            ) {
              end(
                error.status === 403
                  ? "Access to your workspace was denied."
                  : "Your session expired. Sign in again to view your tasks.",
              );
            } else if (query.queryKey[0] === "history-session") {
              end(
                "We couldn’t verify your session. Sign in again to view your tasks.",
              );
            }
          },
        }),
        defaultOptions: {
          queries: {
            gcTime: 0,
            retry: (attempt, error) =>
              attempt === 0 &&
              error instanceof Unavailable &&
              error.status >= 500,
            retryDelay: 500,
            refetchInterval: 15000,
            refetchOnWindowFocus: true,
          },
        },
      }),
  );
  const [closing, setClosing] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const expire = () =>
      end("Your session expired. Sign in again to view your tasks.");
    const checkClock = () => {
      if (Date.now() >= me.deadline) expire();
    };
    const remainingMs = Math.max(
      0,
      Math.min(me.deadline - Date.now(), me.expires_in * 1000),
    );
    const timer = window.setTimeout(expire, remainingMs);
    window.addEventListener("focus", checkClock);
    document.addEventListener("visibilitychange", checkClock);
    const events = new BroadcastChannel("cells-session");
    events.onmessage = () => end(null);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("focus", checkClock);
      document.removeEventListener("visibilitychange", checkClock);
      events.close();
    };
  }, [end, me]);
  useEffect(() => () => client.clear(), [client]);

  async function signOut() {
    setClosing(true);
    setFailed(false);
    client.clear();
    try {
      const r = await portalRequest({ logout: me.csrf });
      if (!r.ok && r.status !== 401) throw new Error();
      const events = new BroadcastChannel("cells-session");
      events.postMessage("signed-out");
      events.close();
      end(null);
    } catch {
      setFailed(true);
    }
  }

  if (closing)
    return (
      <main className="message">
        <Brand />
        {failed ? (
          <>
            <p role="alert">
              Sign-out wasn’t confirmed. Your session may still be active.
            </p>
            <button onClick={signOut}>Try again</button>
          </>
        ) : (
          <p role="status">Signing out…</p>
        )}
      </main>
    );
  return (
    <QueryClientProvider client={client}>
      <Work
        me={me}
        deadline={me.deadline}
        onRenew={onRenew}
        signOut={signOut}
      />
    </QueryClientProvider>
  );
}

function App() {
  const [me, setMe] = useState<LocalSession | null>();
  const [error, setError] = useState(false);
  const [message, setMessage] = useState<string | null>(loginError);
  const end = useCallback((reason: string | null) => {
    setMe(null);
    setMessage(reason);
    history.replaceState(null, "", "/work");
  }, []);
  const renew = useCallback(async (): Promise<{
    ok: boolean;
    error?: string;
  }> => {
    if (!me) return { ok: false, error: "Not signed in." };
    try {
      const started = Date.now();
      const r = await portalRequest({ renew: me.csrf });
      if (r.status === 401 || r.status === 403) {
        end("Your session expired. Sign in again to view your tasks.");
        return { ok: false, error: "Session expired." };
      }
      if (!r.ok) return { ok: false, error: `Renewal failed (${r.status}).` };
      const identity = session.parse(await r.json());
      const deadline = started + identity.expires_in * 1000;
      setMe({ ...identity, deadline });
      return { ok: true };
    } catch {
      return { ok: false, error: "Network unavailable while renewing." };
    }
  }, [end, me]);
  useEffect(() => {
    const abort = new AbortController();
    async function load() {
      try {
        const started = Date.now();
        const r = await portalRequest("session", abort.signal);
        if (r.status === 401) return setMe(null);
        if (r.status === 403)
          return end("Your account doesn’t have access to this workspace.");
        if (!r.ok) throw new Error();
        const identity = session.parse(await r.json());
        // The server session has a fixed end. Polling cannot extend it.
        if (abort.signal.aborted) return;
        const deadline = started + identity.expires_in * 1000;
        if (deadline <= Date.now())
          return end("Your session expired. Sign in again to view your tasks.");
        restoreLink();
        setMe({ ...identity, deadline });
      } catch {
        if (!abort.signal.aborted) setError(true);
      }
    }
    void load();
    const restore = (e: PageTransitionEvent) => {
      if (e.persisted) location.reload();
    };
    window.addEventListener("pageshow", restore);
    return () => {
      abort.abort();
      window.removeEventListener("pageshow", restore);
    };
  }, [end]);
  if (me === undefined)
    return (
      <main className="message">
        <Brand />
        {error ? (
          <>
            <p role="alert">We couldn’t verify your session.</p>
            <button onClick={() => location.reload()}>Try again</button>
          </>
        ) : (
          <p role="status">Checking your session…</p>
        )}
      </main>
    );
  return me ? (
    <MyWork me={me} onRenew={renew} end={end} />
  ) : (
    <Login message={message} />
  );
}

createRoot(document.getElementById("root")!).render(<App />);
