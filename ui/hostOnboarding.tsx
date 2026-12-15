/**
 * Admin Console "Add Host" Join-Command Generator & Pending Host Approvals (RC89).
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  CheckCircle2,
  Copy,
  KeyRound,
  Plus,
  RefreshCw,
  Server,
  ShieldCheck,
  Trash2,
  XCircle,
} from "lucide-react";
import { adminCloudRequest } from "./session";
import "./cloudAdmin.css";

type JoinTokenMeta = {
  id: string;
  region: string;
  zone: string;
  pool: string;
  max_uses: number;
  uses_count: number;
  expires_at: number;
  created_by: string;
  revoked_at?: number | null;
  created_at: number;
  active: boolean;
};

type MintedTokenResponse = {
  token_id: string;
  token: string;
  expires_at: number;
  region: string;
  zone: string;
  pool: string;
  max_uses: number;
  install_command: string;
  join_command: string;
};

type PendingHostRow = {
  host: string;
  region: string;
  zone: string;
  pool: string;
  arch: string;
  runtimes: string[];
  public_key_b64?: string;
  wg_public_key?: string | null;
  wg_endpoint?: string | null;
  state: "pending" | "approved" | "rejected" | string;
  token_id: string;
  requested_at: number;
  decided_at?: number | null;
  decided_by?: string | null;
};

function formatTime(epochSecs?: number | null): string {
  if (!epochSecs) return "—";
  return new Date(epochSecs * 1000).toLocaleString();
}

export function HostOnboardingPanel({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [showAddForm, setShowAddForm] = useState(false);
  const [region, setRegion] = useState("homelab");
  const [zone, setZone] = useState("lan");
  const [pool, setPool] = useState("general");
  const [ttlSecs, setTtlSecs] = useState(3600);
  const [maxUses, setMaxUses] = useState(1);
  const [serverUrl, setServerUrl] = useState("");
  const [minting, setMinting] = useState(false);
  const [minted, setMinted] = useState<MintedTokenResponse | null>(null);
  const [copiedField, setCopiedField] = useState<string | null>(null);
  const [busyHost, setBusyHost] = useState<string | null>(null);
  const [busyToken, setBusyToken] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{
    text: string;
    isError?: boolean;
  } | null>(null);

  const tokensQuery = useQuery({
    queryKey: ["admin-cloud", "hosts-tokens"],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await adminCloudRequest<{ tokens?: JoinTokenMeta[] }>(
        "hosts/tokens",
        { signal },
      );
      if (!res.ok) {
        return {
          items: [] as JoinTokenMeta[],
          unavailable: res.error,
          status: res.status,
        };
      }
      return {
        items: Array.isArray(res.data?.tokens) ? res.data.tokens : [],
        unavailable: null as string | null,
        status: res.status,
      };
    },
  });

  const pendingQuery = useQuery({
    queryKey: ["admin-cloud", "hosts-pending"],
    retry: false,
    refetchInterval: 15000,
    queryFn: async ({ signal }) => {
      const res = await adminCloudRequest<{
        pending?: PendingHostRow[];
        hosts?: PendingHostRow[];
      }>("hosts/pending", { signal });
      if (!res.ok) {
        return {
          items: [] as PendingHostRow[],
          unavailable: res.error,
          status: res.status,
        };
      }
      const raw = res.data?.pending ?? res.data?.hosts;
      return {
        items: Array.isArray(raw) ? raw : [],
        unavailable: null as string | null,
        status: res.status,
      };
    },
  });

  const refreshAll = () => {
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "hosts-tokens"] });
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "hosts-pending"] });
    void qc.invalidateQueries({ queryKey: ["overview"] });
  };

  const copyText = async (label: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedField(label);
      window.setTimeout(() => setCopiedField(null), 2000);
    } catch {
      setFeedback({
        text: "Clipboard unavailable; copy the command manually.",
        isError: true,
      });
    }
  };

  const handleMintToken = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canMutate) return;
    setMinting(true);
    setFeedback(null);
    const body: Record<string, unknown> = {
      region: region.trim(),
      zone: zone.trim(),
      pool: pool.trim(),
      ttl_secs: Number(ttlSecs),
      max_uses: Number(maxUses),
    };
    if (serverUrl.trim()) {
      body.server_url = serverUrl.trim();
    }
    const res = await adminCloudRequest<MintedTokenResponse>("hosts/tokens", {
      method: "POST",
      body,
    });
    setMinting(false);
    if (!res.ok) {
      setFeedback({ text: res.error, isError: true });
      return;
    }
    setMinted(res.data);
    setFeedback({
      text: `Minted join token ${res.data.token_id}. Plaintext token is shown once below.`,
    });
    refreshAll();
  };

  const handleRevokeToken = async (id: string) => {
    if (!canMutate) return;
    setBusyToken(id);
    setFeedback(null);
    const res = await adminCloudRequest(`hosts/tokens/${id}`, {
      method: "DELETE",
    });
    setBusyToken(null);
    setFeedback(
      res.ok
        ? { text: `Revoked join token ${id}.` }
        : { text: res.error, isError: true },
    );
    refreshAll();
  };

  const handleDecision = async (host: string, action: "approve" | "reject") => {
    if (!canMutate) return;
    setBusyHost(host);
    setFeedback(null);
    const res = await adminCloudRequest(`hosts/${host}/${action}`, {
      method: "POST",
      body: {},
    });
    setBusyHost(null);
    setFeedback(
      res.ok
        ? {
            text:
              action === "approve"
                ? `Approved host ${host} into the control-plane roster.`
                : `Rejected host enrollment request for ${host}.`,
          }
        : { text: res.error, isError: true },
    );
    refreshAll();
  };

  const tokens = tokensQuery.data?.items ?? [];
  const pendingHosts = pendingQuery.data?.items ?? [];
  const pendingCount = pendingHosts.filter((h) => h.state === "pending").length;
  const unavailable =
    tokensQuery.data?.unavailable && pendingQuery.data?.unavailable
      ? tokensQuery.data.unavailable
      : null;

  return (
    <section
      className="cp-stack"
      aria-label="Host onboarding and approvals"
      style={{ marginTop: 20 }}
    >
      <div className="cp-card">
        <div className="cp-card-head">
          <div className="cp-actions">
            <Server size={16} />
            <h3>Host Onboarding &amp; Pending Approvals</h3>
            {pendingCount > 0 && (
              <span className="cp-badge warn">{pendingCount} pending</span>
            )}
          </div>
          <div className="cp-actions">
            <button
              type="button"
              className="cp-btn-sm"
              onClick={refreshAll}
              disabled={tokensQuery.isFetching || pendingQuery.isFetching}
            >
              <RefreshCw size={13} />
              Refresh
            </button>
            {canMutate && (
              <button
                type="button"
                className="primary cp-btn-sm"
                onClick={() => setShowAddForm((prev) => !prev)}
              >
                <Plus size={13} />
                {showAddForm ? "Hide Add Host" : "Add Host"}
              </button>
            )}
          </div>
        </div>

        {feedback && (
          <div
            className={"cp-banner" + (feedback.isError ? " err" : "")}
            role="status"
          >
            <span>{feedback.text}</span>
          </div>
        )}

        {unavailable && (
          <div className="cp-banner" role="status">
            <span>Host onboarding API unavailable: {unavailable}</span>
          </div>
        )}

        {showAddForm && canMutate && (
          <form className="cp-form" onSubmit={(e) => void handleMintToken(e)}>
            <div className="cp-field">
              <label htmlFor="ho-region">Region</label>
              <input
                id="ho-region"
                value={region}
                onChange={(e) => setRegion(e.target.value)}
                required
                pattern="[a-z0-9][a-z0-9_-]{0,31}"
              />
            </div>
            <div className="cp-field">
              <label htmlFor="ho-zone">Zone</label>
              <input
                id="ho-zone"
                value={zone}
                onChange={(e) => setZone(e.target.value)}
                required
                pattern="[a-z0-9][a-z0-9_-]{0,31}"
              />
            </div>
            <div className="cp-field">
              <label htmlFor="ho-pool">Pool</label>
              <input
                id="ho-pool"
                value={pool}
                onChange={(e) => setPool(e.target.value)}
                required
                pattern="[a-z0-9][a-z0-9_-]{0,47}"
              />
            </div>
            <div className="cp-field">
              <label htmlFor="ho-ttl">TTL (seconds, 300–86400)</label>
              <input
                id="ho-ttl"
                type="number"
                min={300}
                max={86400}
                value={ttlSecs}
                onChange={(e) => setTtlSecs(Number(e.target.value))}
                required
              />
            </div>
            <div className="cp-field">
              <label htmlFor="ho-uses">Max uses (1–32)</label>
              <input
                id="ho-uses"
                type="number"
                min={1}
                max={32}
                value={maxUses}
                onChange={(e) => setMaxUses(Number(e.target.value))}
                required
              />
            </div>
            <div className="cp-field">
              <label htmlFor="ho-server">Controller URL (optional)</label>
              <input
                id="ho-server"
                placeholder="https://cells.example.com:8443"
                value={serverUrl}
                onChange={(e) => setServerUrl(e.target.value)}
              />
            </div>
            <div className="cp-actions">
              <button type="submit" className="primary" disabled={minting}>
                <KeyRound size={14} />
                {minting ? "Generating…" : "Generate Join Command"}
              </button>
            </div>
          </form>
        )}

        {minted && (
          <div className="cp-card" style={{ gap: 10 }}>
            <div className="cp-card-head">
              <strong>One-Time Worker Join Command ({minted.token_id})</strong>
              <span className="cp-badge accent">
                Expires {formatTime(minted.expires_at)}
              </span>
            </div>
            <p className="cp-meta" style={{ margin: 0 }}>
              Copy now — only the SHA-256 hash is persisted in PostgreSQL.
            </p>
            <div>
              <div className="cp-card-head" style={{ marginBottom: 4 }}>
                <span className="cp-meta">1-Line Installer (curl | sh)</span>
                <button
                  type="button"
                  className="cp-btn-sm"
                  onClick={() =>
                    void copyText("install", minted.install_command)
                  }
                >
                  <Copy size={12} />
                  {copiedField === "install" ? "Copied" : "Copy"}
                </button>
              </div>
              <pre
                style={{
                  margin: 0,
                  padding: 10,
                  overflowX: "auto",
                  fontSize: 12,
                  borderRadius: 6,
                  border: "1px solid var(--rule)",
                }}
              >
                <code>{minted.install_command}</code>
              </pre>
            </div>
            <div>
              <div className="cp-card-head" style={{ marginBottom: 4 }}>
                <span className="cp-meta">
                  Direct CLI Enrollment (cells-ctl)
                </span>
                <button
                  type="button"
                  className="cp-btn-sm"
                  onClick={() => void copyText("join", minted.join_command)}
                >
                  <Copy size={12} />
                  {copiedField === "join" ? "Copied" : "Copy"}
                </button>
              </div>
              <pre
                style={{
                  margin: 0,
                  padding: 10,
                  overflowX: "auto",
                  fontSize: 12,
                  borderRadius: 6,
                  border: "1px solid var(--rule)",
                }}
              >
                <code>{minted.join_command}</code>
              </pre>
            </div>
          </div>
        )}
      </div>

      <div className="cp-table-wrap">
        <table className="cp-table" aria-label="Pending host approvals">
          <thead>
            <tr>
              <th>Host</th>
              <th>Site</th>
              <th>Arch</th>
              <th>Runtimes</th>
              <th>WireGuard</th>
              <th>State</th>
              <th>Requested</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {pendingHosts.map((h) => (
              <tr key={h.host}>
                <td>
                  <strong>{h.host}</strong>
                </td>
                <td>
                  {h.region}/{h.zone}/{h.pool}
                </td>
                <td>{h.arch}</td>
                <td>{h.runtimes.length ? h.runtimes.join(", ") : "—"}</td>
                <td>
                  {h.wg_public_key ? (
                    <span className="cp-badge accent">
                      <ShieldCheck size={12} />
                      WG key
                    </span>
                  ) : (
                    "—"
                  )}
                </td>
                <td>
                  <span
                    className={
                      "cp-badge " +
                      (h.state === "approved"
                        ? "ok"
                        : h.state === "pending"
                          ? "warn"
                          : "")
                    }
                  >
                    {h.state}
                  </span>
                </td>
                <td>{formatTime(h.requested_at)}</td>
                <td>
                  {h.state === "pending" ? (
                    <div className="cp-actions">
                      <button
                        type="button"
                        className="cp-btn-sm"
                        disabled={!canMutate || busyHost === h.host}
                        onClick={() => void handleDecision(h.host, "approve")}
                      >
                        <CheckCircle2 size={13} />
                        Approve
                      </button>
                      <button
                        type="button"
                        className="cp-btn-sm cp-btn-danger"
                        disabled={!canMutate || busyHost === h.host}
                        onClick={() => void handleDecision(h.host, "reject")}
                      >
                        <XCircle size={13} />
                        Reject
                      </button>
                    </div>
                  ) : (
                    <span className="cp-meta">
                      {h.decided_by ? `by ${h.decided_by}` : "—"}
                    </span>
                  )}
                </td>
              </tr>
            ))}
            {!pendingHosts.length && (
              <tr>
                <td colSpan={8} className="cp-meta">
                  No pending or recent host join requests.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {tokens.length > 0 && (
        <div className="cp-table-wrap">
          <table className="cp-table" aria-label="Host join tokens">
            <thead>
              <tr>
                <th>Token ID</th>
                <th>Target Site</th>
                <th>Uses</th>
                <th>Expires</th>
                <th>Status</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {tokens.map((t) => (
                <tr key={t.id}>
                  <td>
                    <code>{t.id}</code>
                  </td>
                  <td>
                    {t.region}/{t.zone}/{t.pool}
                  </td>
                  <td>
                    {t.uses_count} / {t.max_uses}
                  </td>
                  <td>{formatTime(t.expires_at)}</td>
                  <td>
                    <span
                      className={
                        "cp-badge " +
                        (t.active ? "ok" : t.revoked_at ? "warn" : "")
                      }
                    >
                      {t.revoked_at
                        ? "revoked"
                        : t.active
                          ? "active"
                          : "expired"}
                    </span>
                  </td>
                  <td>
                    {t.active && canMutate ? (
                      <button
                        type="button"
                        className="cp-btn-sm cp-btn-danger"
                        disabled={busyToken === t.id}
                        onClick={() => void handleRevokeToken(t.id)}
                      >
                        <Trash2 size={13} />
                        Revoke
                      </button>
                    ) : (
                      <span className="cp-meta">—</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
