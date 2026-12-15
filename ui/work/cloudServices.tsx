/**
 * Member Cloud CRUD components (RC92):
 * - Long-Running Services CRUD (create, pause/resume desired_running, health/restarts, delete)
 * - Gateway Ingress Routes CRUD (create with anti-hijacking hints, delete)
 * - Member Snapshots CRUD (create from volume, restore, delete) & RWX Volume attach/detach + quota bar
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Archive,
  Globe,
  Link2,
  Pause,
  Play,
  Plus,
  RotateCcw,
  Server,
  ShieldCheck,
  Trash2,
  Unlink,
} from "lucide-react";
import { workspaceCloudRequest } from "../session";

export type LongServiceRow = {
  id: string;
  name: string;
  project_id: string;
  owner?: string;
  runtime: string;
  image_id?: string;
  vcpu?: number;
  memory_mib?: number;
  disk_gib?: number;
  restart_policy: string;
  desired_running?: boolean;
  health: string;
  restart_count: number;
};

export type IngressRow = {
  id: string;
  hostname: string;
  path_prefix: string;
  project_id?: string;
  target_service_id: string;
  target_port: number;
  websocket?: boolean;
  auth_mode: string;
  tls_mode: string;
  enabled: boolean;
};

export type VolumeSummary = {
  id: string;
  name: string;
  pool_id: string;
  size_gib: number;
  state: string;
  access_mode?: string;
  attached_cell_id?: string | null;
};

export type SnapshotSummary = {
  id: string;
  name: string;
  pool_id: string;
  source_volume_id?: string | null;
  size_gib: number;
  state: string;
};

function validSlug(v: string): boolean {
  return /^[a-z0-9](?:[a-z0-9-_]{0,46}[a-z0-9])?$/.test(v);
}

function validHostname(v: string): boolean {
  if (v.length < 3 || v.length > 253) return false;
  if (v.startsWith(".") || v.endsWith(".") || v.includes("*")) return false;
  if (!/^[a-z0-9.-]+$/.test(v)) return false;
  const parts = v.split(".");
  if (parts.length < 2) return false;
  return (
    parts.every(
      (p) =>
        p.length >= 1 &&
        p.length <= 63 &&
        !p.startsWith("-") &&
        !p.endsWith("-"),
    ) && /[a-z]/.test(parts[parts.length - 1])
  );
}

export function MemberServicesAndIngress({
  csrf,
  owner,
  knownProjects,
}: {
  csrf: string;
  owner: string;
  knownProjects: string[];
}) {
  const qc = useQueryClient();

  const services = useQuery({
    queryKey: ["work-cloud", "services"],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await workspaceCloudRequest<Record<string, unknown>>(
        csrf,
        "services",
        { signal },
      );
      if (!res.ok)
        return { items: [] as LongServiceRow[], unavailable: res.error };
      const raw = res.data?.services;
      return {
        items: Array.isArray(raw) ? (raw as LongServiceRow[]) : [],
        unavailable: null as string | null,
      };
    },
  });

  const routes = useQuery({
    queryKey: ["work-cloud", "ingress"],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await workspaceCloudRequest<Record<string, unknown>>(
        csrf,
        "ingress",
        { signal },
      );
      if (!res.ok) return { items: [] as IngressRow[], unavailable: res.error };
      const raw = res.data?.ingress_routes ?? res.data?.routes;
      return {
        items: Array.isArray(raw) ? (raw as IngressRow[]) : [],
        unavailable: null as string | null,
      };
    },
  });

  // Service creation form state (always empty placeholders, never pre-filled IDs).
  const [svcFeedback, setSvcFeedback] = useState<string | null>(null);
  const [svcId, setSvcId] = useState("");
  const [svcName, setSvcName] = useState("");
  const [svcProject, setSvcProject] = useState("");
  const [svcRuntime, setSvcRuntime] = useState<"microvm" | "container">(
    "microvm",
  );
  const [svcImage, setSvcImage] = useState("ubuntu:24.04");
  const [svcVcpu, setSvcVcpu] = useState(1);
  const [svcMem, setSvcMem] = useState(1024);
  const [svcDisk, setSvcDisk] = useState(8);
  const [svcRestart, setSvcRestart] = useState<
    "always" | "on_failure" | "never"
  >("always");
  const [svcProbePort, setSvcProbePort] = useState(8080);
  const [svcProbePath, setSvcProbePath] = useState("/healthz");

  // Ingress creation form state.
  const [rtFeedback, setRtFeedback] = useState<string | null>(null);
  const [rtId, setRtId] = useState("");
  const [rtHost, setRtHost] = useState("");
  const [rtPath, setRtPath] = useState("/");
  const [rtProject, setRtProject] = useState("");
  const [rtTargetSvc, setRtTargetSvc] = useState("");
  const [rtPort, setRtPort] = useState(8080);
  const [rtAuth, setRtAuth] = useState<"portal_oidc" | "mtls" | "public">(
    "portal_oidc",
  );
  const [rtTls, setRtTls] = useState<
    "auto_acme" | "internal_ca" | "passthrough"
  >("auto_acme");
  const [rtWs, setRtWs] = useState(true);

  const serviceItems = services.data?.items ?? [];
  const routeItems = routes.data?.items ?? [];

  const createService = async (e: React.FormEvent) => {
    e.preventDefault();
    const id = svcId.trim().toLowerCase();
    const name = (svcName.trim() || id).toLowerCase();
    const project = (svcProject.trim() || knownProjects[0] || "").toLowerCase();
    if (!validSlug(id)) {
      setSvcFeedback(
        "Service ID must be lowercase letters, digits, hyphens, or underscores.",
      );
      return;
    }
    if (!validSlug(project)) {
      setSvcFeedback(
        "Enter a valid lowercase project ID (e.g. web-app) to bind this service.",
      );
      return;
    }
    const now = Math.floor(Date.now() / 1000);
    const res = await workspaceCloudRequest(csrf, "services", {
      method: "POST",
      body: {
        id,
        name,
        project_id: project,
        owner,
        team_id: null,
        runtime: svcRuntime,
        image_id: svcImage.trim() || "ubuntu:24.04",
        vcpu: Number(svcVcpu),
        memory_mib: Number(svcMem),
        disk_gib: Number(svcDisk),
        restart_policy: svcRestart,
        desired_running: true,
        auto_recover_on_reboot: true,
        health_probe:
          svcProbePort > 0
            ? {
                protocol: svcProbePath.trim() ? "http" : "tcp",
                port: Number(svcProbePort),
                path: svcProbePath.trim() || null,
                interval_seconds: 15,
                timeout_seconds: 5,
                failure_threshold: 3,
              }
            : null,
        shared_mounts: [],
        egress_gateway_cell: null,
        current_cell_id: null,
        host: null,
        health: "starting",
        restart_count: 0,
        backoff_seconds: 0,
        updated_at: now,
      },
    });
    setSvcFeedback(res.ok ? `Created service ${id}` : res.error);
    if (res.ok) {
      setSvcId("");
      setSvcName("");
    }
    void qc.invalidateQueries({ queryKey: ["work-cloud", "services"] });
  };

  const toggleDesired = async (svc: LongServiceRow) => {
    const nextRunning = svc.desired_running === false;
    const res = await workspaceCloudRequest(csrf, `services/${svc.id}`, {
      method: "PATCH",
      body: { desired_running: nextRunning },
    });
    setSvcFeedback(
      res.ok
        ? `${nextRunning ? "Resumed" : "Paused"} service ${svc.name}`
        : res.error,
    );
    void qc.invalidateQueries({ queryKey: ["work-cloud", "services"] });
  };

  const deleteService = async (id: string) => {
    if (
      !window.confirm(
        `Delete service "${id}"? Running instances and attached probes will stop.`,
      )
    ) {
      return;
    }
    const res = await workspaceCloudRequest(csrf, `services/${id}`, {
      method: "DELETE",
    });
    setSvcFeedback(res.ok ? `Deleted service ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "services"] });
  };

  const hostValidationWarning =
    rtHost.trim() && !validHostname(rtHost.trim().toLowerCase())
      ? "Hostname must be a lowercase FQDN with at least two labels (no wildcards, ports, or schemes)."
      : null;

  const createRoute = async (e: React.FormEvent) => {
    e.preventDefault();
    const id = rtId.trim().toLowerCase();
    const hostname = rtHost.trim().toLowerCase();
    const pathPrefix = rtPath.trim() || "/";
    const targetSvc = rtTargetSvc.trim() || serviceItems[0]?.id || "";
    const matchedSvc = serviceItems.find((s) => s.id === targetSvc);
    const project = (
      rtProject.trim() ||
      matchedSvc?.project_id ||
      knownProjects[0] ||
      ""
    ).toLowerCase();

    if (!validSlug(id)) {
      setRtFeedback(
        "Route ID must be lowercase letters, digits, hyphens, or underscores.",
      );
      return;
    }
    if (!validHostname(hostname)) {
      setRtFeedback(
        "Anti-hijacking check failed: hostname must be a lowercase FQDN with >= 2 labels (no wildcards, schemes, or bare IPs).",
      );
      return;
    }
    if (!pathPrefix.startsWith("/") || pathPrefix.includes("..")) {
      setRtFeedback("Path prefix must start with '/' and cannot contain '..'.");
      return;
    }
    if (!targetSvc) {
      setRtFeedback(
        "Select or enter a target service ID owned by your account.",
      );
      return;
    }
    if (!validSlug(project)) {
      setRtFeedback("Enter a valid lowercase project ID.");
      return;
    }
    const res = await workspaceCloudRequest(csrf, "ingress", {
      method: "POST",
      body: {
        id,
        hostname,
        path_prefix: pathPrefix,
        project_id: project,
        owner,
        target_service_id: targetSvc,
        target_port: Number(rtPort),
        websocket: rtWs,
        tls_mode: rtTls,
        auth_mode: rtAuth,
        allowed_teams: [],
        enabled: true,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setRtFeedback(
      res.ok ? `Created ingress route ${hostname}${pathPrefix}` : res.error,
    );
    if (res.ok) {
      setRtId("");
      setRtHost("");
      setRtPath("/");
    }
    void qc.invalidateQueries({ queryKey: ["work-cloud", "ingress"] });
  };

  const deleteRoute = async (id: string) => {
    if (!window.confirm(`Delete ingress route "${id}"?`)) return;
    const res = await workspaceCloudRequest(csrf, `ingress/${id}`, {
      method: "DELETE",
    });
    setRtFeedback(res.ok ? `Deleted ingress route ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "ingress"] });
  };

  return (
    <>
      <section className="wk-card" aria-label="Long-running services">
        <div className="wk-card-head">
          <h3>
            <Server size={15} /> Long-Running Services ({serviceItems.length})
          </h3>
          <span className="wk-pill blue">Indefinite · Auto-restart</span>
        </div>
        {services.data?.unavailable && (
          <div className="wk-notice">{services.data.unavailable}</div>
        )}
        {svcFeedback && (
          <div className="wk-notice" role="status">
            {svcFeedback}
          </div>
        )}
        <form
          className="wk-form"
          aria-label="Create long-running service"
          onSubmit={(e) => void createService(e)}
        >
          <div className="wk-field">
            <label htmlFor="wk-svc-id">Service ID</label>
            <input
              id="wk-svc-id"
              value={svcId}
              placeholder="e.g. api-server"
              onChange={(e) => {
                setSvcId(e.target.value);
                setSvcFeedback(null);
              }}
              required
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-name">Service Name</label>
            <input
              id="wk-svc-name"
              value={svcName}
              placeholder="e.g. api"
              onChange={(e) => setSvcName(e.target.value)}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-proj">Project ID</label>
            <input
              id="wk-svc-proj"
              value={svcProject}
              placeholder={knownProjects[0] || "e.g. web-app"}
              onChange={(e) => setSvcProject(e.target.value)}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-rt">Runtime</label>
            <select
              id="wk-svc-rt"
              value={svcRuntime}
              onChange={(e) =>
                setSvcRuntime(e.target.value as "microvm" | "container")
              }
            >
              <option value="microvm">microvm</option>
              <option value="container">container</option>
            </select>
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-img">Image</label>
            <input
              id="wk-svc-img"
              value={svcImage}
              placeholder="ubuntu:24.04"
              onChange={(e) => setSvcImage(e.target.value)}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-vcpu">vCPU</label>
            <input
              id="wk-svc-vcpu"
              type="number"
              min={1}
              max={16}
              value={svcVcpu}
              onChange={(e) => setSvcVcpu(Number(e.target.value))}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-mem">Memory (MiB)</label>
            <input
              id="wk-svc-mem"
              type="number"
              min={256}
              max={32768}
              step={256}
              value={svcMem}
              onChange={(e) => setSvcMem(Number(e.target.value))}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-disk">Disk (GiB)</label>
            <input
              id="wk-svc-disk"
              type="number"
              min={1}
              max={256}
              value={svcDisk}
              onChange={(e) => setSvcDisk(Number(e.target.value))}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-restart">Restart Policy</label>
            <select
              id="wk-svc-restart"
              value={svcRestart}
              onChange={(e) =>
                setSvcRestart(
                  e.target.value as "always" | "on_failure" | "never",
                )
              }
            >
              <option value="always">always</option>
              <option value="on_failure">on_failure</option>
              <option value="never">never</option>
            </select>
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-port">Health Port</label>
            <input
              id="wk-svc-port"
              type="number"
              min={0}
              max={65535}
              value={svcProbePort}
              onChange={(e) => setSvcProbePort(Number(e.target.value))}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-svc-path">Health Path</label>
            <input
              id="wk-svc-path"
              value={svcProbePath}
              placeholder="/healthz"
              onChange={(e) => setSvcProbePath(e.target.value)}
            />
          </div>
          <button className="wk-btn primary" type="submit">
            <Plus size={14} /> Create Service
          </button>
        </form>
        {serviceItems.length === 0 ? (
          <p className="wk-meta">
            No persistent services deployed yet (e.g. databases, web apps, or
            background workers). Create one above to keep it reconciled with
            health checks and auto-restart.
          </p>
        ) : (
          <div className="wk-table-wrap">
            <table className="wk-table" aria-label="Member services">
              <thead>
                <tr>
                  <th>Service</th>
                  <th>Project</th>
                  <th>Runtime</th>
                  <th>State &amp; Restarts</th>
                  <th>Health</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {serviceItems.map((s) => {
                  const paused = s.desired_running === false;
                  return (
                    <tr key={s.id}>
                      <td>
                        <strong>{s.name}</strong>{" "}
                        <span className="wk-meta">{s.id}</span>
                      </td>
                      <td>{s.project_id}</td>
                      <td>
                        <span className="wk-pill blue">{s.runtime}</span>
                      </td>
                      <td>
                        {paused ? "Paused" : "Running"} · {s.restart_policy} (
                        {s.restart_count} restarts)
                      </td>
                      <td>
                        <span
                          className={`wk-pill ${s.health === "healthy" ? "ok" : "warn"}`}
                        >
                          {s.health}
                        </span>
                      </td>
                      <td>
                        <div className="wk-presets">
                          <button
                            type="button"
                            className="wk-btn"
                            onClick={() => void toggleDesired(s)}
                          >
                            {paused ? <Play size={13} /> : <Pause size={13} />}
                            {paused ? "Resume" : "Pause"}
                          </button>
                          <button
                            type="button"
                            className="wk-btn danger"
                            onClick={() => void deleteService(s.id)}
                          >
                            <Trash2 size={13} /> Delete
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="wk-card" aria-label="Gateway ingress routes">
        <div className="wk-card-head">
          <h3>
            <Globe size={15} /> Gateway Ingress Routes ({routeItems.length})
          </h3>
          <span className="wk-pill">Reverse Proxy · TLS</span>
        </div>
        <div className="wk-notice">
          <ShieldCheck size={14} /> Anti-hijacking protection: hostnames must be
          lowercase FQDNs (no wildcards or ports), routes can only target
          services owned by <strong>{owner}</strong>, and duplicate
          hostname/path pairs across tenants are rejected.
        </div>
        {routes.data?.unavailable && (
          <div className="wk-notice">{routes.data.unavailable}</div>
        )}
        {rtFeedback && (
          <div className="wk-notice" role="status">
            {rtFeedback}
          </div>
        )}
        {hostValidationWarning && (
          <div className="wk-notice" role="alert">
            {hostValidationWarning}
          </div>
        )}
        <form
          className="wk-form"
          aria-label="Create ingress route"
          onSubmit={(e) => void createRoute(e)}
        >
          <div className="wk-field">
            <label htmlFor="wk-rt-id">Route ID</label>
            <input
              id="wk-rt-id"
              value={rtId}
              placeholder="e.g. web-main"
              onChange={(e) => {
                setRtId(e.target.value);
                setRtFeedback(null);
              }}
              required
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-host">Hostname (FQDN)</label>
            <input
              id="wk-rt-host"
              value={rtHost}
              placeholder="e.g. app.cells.example.com"
              onChange={(e) => {
                setRtHost(e.target.value);
                setRtFeedback(null);
              }}
              required
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-path">Path Prefix</label>
            <input
              id="wk-rt-path"
              value={rtPath}
              placeholder="/"
              onChange={(e) => setRtPath(e.target.value)}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-svc">Target Service</label>
            {serviceItems.length > 0 ? (
              <select
                id="wk-rt-svc"
                value={rtTargetSvc || serviceItems[0]?.id || ""}
                onChange={(e) => setRtTargetSvc(e.target.value)}
              >
                {serviceItems.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name} ({s.id})
                  </option>
                ))}
              </select>
            ) : (
              <input
                id="wk-rt-svc"
                value={rtTargetSvc}
                placeholder="e.g. api-server"
                onChange={(e) => setRtTargetSvc(e.target.value)}
                required
              />
            )}
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-proj">Project ID</label>
            <input
              id="wk-rt-proj"
              value={rtProject}
              placeholder={knownProjects[0] || "e.g. web-app"}
              onChange={(e) => setRtProject(e.target.value)}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-port">Target Port</label>
            <input
              id="wk-rt-port"
              type="number"
              min={1}
              max={65535}
              value={rtPort}
              onChange={(e) => setRtPort(Number(e.target.value))}
            />
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-auth">Auth Mode</label>
            <select
              id="wk-rt-auth"
              value={rtAuth}
              onChange={(e) =>
                setRtAuth(e.target.value as "portal_oidc" | "mtls" | "public")
              }
            >
              <option value="portal_oidc">Portal OIDC</option>
              <option value="mtls">mTLS</option>
              <option value="public">Public</option>
            </select>
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-tls">TLS Mode</label>
            <select
              id="wk-rt-tls"
              value={rtTls}
              onChange={(e) =>
                setRtTls(
                  e.target.value as "auto_acme" | "internal_ca" | "passthrough",
                )
              }
            >
              <option value="auto_acme">Auto ACME</option>
              <option value="internal_ca">Internal CA</option>
              <option value="passthrough">Passthrough</option>
            </select>
          </div>
          <div className="wk-field">
            <label htmlFor="wk-rt-ws">
              <input
                id="wk-rt-ws"
                type="checkbox"
                checked={rtWs}
                onChange={(e) => setRtWs(e.target.checked)}
              />{" "}
              WebSockets
            </label>
          </div>
          <button
            className="wk-btn primary"
            type="submit"
            disabled={Boolean(hostValidationWarning)}
          >
            <Plus size={14} /> Create Route
          </button>
        </form>
        {routeItems.length === 0 ? (
          <p className="wk-meta">
            No reverse-proxy HTTPS routes configured yet. Expose service web UIs
            over WireGuard with Portal OIDC or public TLS.
          </p>
        ) : (
          <div className="wk-table-wrap">
            <table className="wk-table" aria-label="Member ingress routes">
              <thead>
                <tr>
                  <th>Hostname</th>
                  <th>Target</th>
                  <th>Auth / TLS</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {routeItems.map((r) => (
                  <tr key={r.id}>
                    <td>
                      https://{r.hostname}
                      {r.path_prefix}
                    </td>
                    <td>
                      {r.target_service_id}:{r.target_port}
                    </td>
                    <td>
                      <span className="wk-pill">{r.auth_mode}</span>{" "}
                      <span className="wk-pill blue">{r.tls_mode}</span>
                    </td>
                    <td>
                      <span className={`wk-pill ${r.enabled ? "ok" : ""}`}>
                        {r.enabled ? "Active" : "Disabled"}
                      </span>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="wk-btn danger"
                        onClick={() => void deleteRoute(r.id)}
                      >
                        <Trash2 size={13} /> Delete
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}

export function StorageQuotaBar({
  usedGib,
  maxGib,
}: {
  usedGib: number;
  maxGib: number;
}) {
  const safeMax = Math.max(1, maxGib);
  const pct = Math.min(100, Math.round((usedGib / safeMax) * 100));
  return (
    <section className="wk-card" aria-label="Personal storage quota">
      <div className="wk-card-head">
        <h3>Storage Quota</h3>
        <span className={`wk-pill ${pct >= 85 ? "warn" : "ok"}`}>
          {usedGib} / {safeMax} GiB ({pct}%)
        </span>
      </div>
      <div
        className="wk-quota-track"
        role="progressbar"
        aria-label="Personal storage usage"
        aria-valuenow={usedGib}
        aria-valuemin={0}
        aria-valuemax={safeMax}
      >
        <div
          className={`wk-quota-fill ${pct >= 85 ? "warn" : ""}`}
          style={{ width: `${pct}%` }}
        />
      </div>
    </section>
  );
}

export function VolumeAttachControl({
  csrf,
  volume,
  liveCells,
  onDone,
}: {
  csrf: string;
  volume: VolumeSummary;
  liveCells: Array<{ id: string; name: string }>;
  onDone: (msg: string) => void;
}) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [cellId, setCellId] = useState(liveCells[0]?.id ?? "");
  const [mountPath, setMountPath] = useState("/workspace/shared");

  if (volume.state === "attached") {
    return (
      <button
        type="button"
        className="wk-btn"
        onClick={async () => {
          const res = await workspaceCloudRequest(
            csrf,
            `storage/volumes/${volume.id}/detach`,
            { method: "POST" },
          );
          onDone(res.ok ? `Detached volume ${volume.name}` : res.error);
          void qc.invalidateQueries({ queryKey: ["work-cloud", "volumes"] });
        }}
      >
        <Unlink size={13} /> Detach
      </button>
    );
  }

  if (!open) {
    return (
      <button type="button" className="wk-btn" onClick={() => setOpen(true)}>
        <Link2 size={13} /> Attach
      </button>
    );
  }

  return (
    <form
      className="wk-presets"
      onSubmit={async (e) => {
        e.preventDefault();
        const target = cellId.trim();
        if (!/^c-[a-f0-9]{32}$/.test(target)) {
          onDone("Select a valid Cell ID (c- followed by 32 hex chars).");
          return;
        }
        const res = await workspaceCloudRequest(
          csrf,
          `storage/volumes/${volume.id}/attach`,
          {
            method: "POST",
            body: {
              cell_id: target,
              mount_path: mountPath.trim() || "/workspace/shared",
            },
          },
        );
        setOpen(false);
        onDone(res.ok ? `Attached ${volume.name} to ${target}` : res.error);
        void qc.invalidateQueries({ queryKey: ["work-cloud", "volumes"] });
      }}
    >
      {liveCells.length > 0 ? (
        <select
          aria-label={`Target Cell for ${volume.name}`}
          value={cellId}
          onChange={(e) => setCellId(e.target.value)}
        >
          {liveCells.map((c) => (
            <option key={c.id} value={c.id}>
              {c.name}
            </option>
          ))}
        </select>
      ) : (
        <input
          aria-label={`Target Cell ID for ${volume.name}`}
          value={cellId}
          placeholder="c-..."
          onChange={(e) => setCellId(e.target.value)}
        />
      )}
      <input
        aria-label={`Mount path for ${volume.name}`}
        value={mountPath}
        placeholder="/workspace/shared"
        onChange={(e) => setMountPath(e.target.value)}
      />
      <button type="submit" className="wk-btn primary">
        Confirm
      </button>
      <button type="button" className="wk-btn" onClick={() => setOpen(false)}>
        Cancel
      </button>
    </form>
  );
}

export function MemberSnapshotsPanel({
  csrf,
  owner,
  volumes,
  snapshots,
  onFeedback,
}: {
  csrf: string;
  owner: string;
  volumes: VolumeSummary[];
  snapshots: SnapshotSummary[];
  onFeedback: (msg: string) => void;
}) {
  const qc = useQueryClient();
  const [snapName, setSnapName] = useState("");
  const [sourceVolId, setSourceVolId] = useState("");
  const [restoreId, setRestoreId] = useState<string | null>(null);
  const [restoreHost, setRestoreHost] = useState("");
  const [restoreTargetName, setRestoreTargetName] = useState("");

  const effectiveVol =
    volumes.find((v) => v.id === sourceVolId) ?? volumes[0] ?? null;

  const createSnapshot = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!effectiveVol) {
      onFeedback("Create a volume first before taking a snapshot.");
      return;
    }
    const id =
      "snap-" +
      Array.from(crypto.getRandomValues(new Uint8Array(6)))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    const res = await workspaceCloudRequest(csrf, "storage/snapshots", {
      method: "POST",
      body: {
        id,
        name: snapName.trim(),
        source_volume_id: effectiveVol.id,
        pool_id: effectiveVol.pool_id,
        owner,
        size_gib: effectiveVol.size_gib,
      },
    });
    onFeedback(res.ok ? `Created snapshot ${snapName.trim()}` : res.error);
    if (res.ok) setSnapName("");
    void qc.invalidateQueries({ queryKey: ["work-cloud", "snapshots"] });
  };

  const restoreSnapshot = async (snap: SnapshotSummary) => {
    const targetVolId =
      "vol-" +
      Array.from(crypto.getRandomValues(new Uint8Array(8)))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    const res = await workspaceCloudRequest(
      csrf,
      `storage/snapshots/${snap.id}/restore`,
      {
        method: "POST",
        body: {
          host: restoreHost.trim() || "worker-01",
          target_volume_id: targetVolId,
          target_volume_name:
            restoreTargetName.trim() || `${snap.name}-restored`,
          pool_id: snap.pool_id,
        },
      },
    );
    setRestoreId(null);
    setRestoreHost("");
    setRestoreTargetName("");
    onFeedback(
      res.ok
        ? `Restored snapshot ${snap.name} into volume ${targetVolId}`
        : res.error,
    );
    void qc.invalidateQueries({ queryKey: ["work-cloud", "volumes"] });
  };

  const deleteSnapshot = async (id: string) => {
    if (!window.confirm(`Delete snapshot "${id}"?`)) return;
    const res = await workspaceCloudRequest(csrf, `storage/snapshots/${id}`, {
      method: "DELETE",
    });
    onFeedback(res.ok ? `Deleted snapshot ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "snapshots"] });
  };

  return (
    <div className="wk-stack">
      <form
        className="wk-card wk-form"
        aria-label="Create snapshot from volume"
        onSubmit={(e) => void createSnapshot(e)}
      >
        <div className="wk-field">
          <label htmlFor="wk-snap-name">Snapshot Name</label>
          <input
            id="wk-snap-name"
            value={snapName}
            placeholder="e.g. pre-migration"
            onChange={(e) => setSnapName(e.target.value)}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wk-snap-vol">Source Volume</label>
          <select
            id="wk-snap-vol"
            value={effectiveVol?.id ?? ""}
            disabled={volumes.length === 0}
            onChange={(e) => setSourceVolId(e.target.value)}
            required
          >
            {volumes.length === 0 ? (
              <option value="">No volumes available</option>
            ) : (
              volumes.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name} ({v.size_gib} GiB · {v.pool_id})
                </option>
              ))
            )}
          </select>
        </div>
        <button
          className="wk-btn primary"
          type="submit"
          disabled={volumes.length === 0}
        >
          <Archive size={14} /> Create Snapshot
        </button>
      </form>

      <div className="wk-table-wrap">
        <table className="wk-table" aria-label="Personal snapshots">
          <thead>
            <tr>
              <th>Snapshot</th>
              <th>Pool</th>
              <th>Size</th>
              <th>State</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {snapshots.length === 0 ? (
              <tr>
                <td colSpan={5} className="wk-meta">
                  No snapshots saved yet. Take a snapshot from any persistent
                  volume above.
                </td>
              </tr>
            ) : (
              snapshots.map((s) => (
                <tr key={s.id}>
                  <td>
                    <strong>{s.name}</strong>{" "}
                    <span className="wk-meta">{s.id}</span>
                  </td>
                  <td>{s.pool_id}</td>
                  <td>{s.size_gib} GiB</td>
                  <td>
                    <span className="wk-pill ok">{s.state}</span>
                  </td>
                  <td>
                    {restoreId === s.id ? (
                      <div className="wk-presets">
                        <input
                          aria-label="Target host alias"
                          value={restoreHost}
                          placeholder="host alias (e.g. worker-01)"
                          onChange={(e) => setRestoreHost(e.target.value)}
                        />
                        <input
                          aria-label="Restored volume name"
                          value={restoreTargetName}
                          placeholder="new volume name"
                          onChange={(e) => setRestoreTargetName(e.target.value)}
                        />
                        <button
                          type="button"
                          className="wk-btn primary"
                          onClick={() => void restoreSnapshot(s)}
                        >
                          Confirm Restore
                        </button>
                        <button
                          type="button"
                          className="wk-btn"
                          onClick={() => setRestoreId(null)}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div className="wk-presets">
                        <button
                          type="button"
                          className="wk-btn"
                          onClick={() => setRestoreId(s.id)}
                        >
                          <RotateCcw size={13} /> Restore
                        </button>
                        <button
                          type="button"
                          className="wk-btn danger"
                          onClick={() => void deleteSnapshot(s.id)}
                        >
                          <Trash2 size={13} /> Delete
                        </button>
                      </div>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
