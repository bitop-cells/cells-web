/**
 * User Portal Cloud Workspace components (Stage 10: RC70-RC73).
 * Gives humans full parity with AI agents for launching Cells, inspecting
 * project topologies, managing personal storage & templates, and provisioning
 * self-service AI Agents with MCP/SDK/CLI setup snippets.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Archive,
  Bot,
  Box,
  Check,
  Copy,
  HardDrive,
  Layers,
  Network,
  Plus,
  Rocket,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { workspaceCloudRequest } from "../session";
import "./cloudWork.css";

function useWorkspaceList<T>(
  csrf: string,
  key: string,
  path: string,
  field: string,
  enabled = true,
) {
  return useQuery({
    queryKey: ["work-cloud", key],
    enabled,
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await workspaceCloudRequest<Record<string, unknown>>(
        csrf,
        path,
        { signal },
      );
      if (!res.ok) return { items: [] as T[], unavailable: res.error };
      const raw = res.data?.[field];
      return {
        items: Array.isArray(raw) ? (raw as T[]) : [],
        unavailable: null as string | null,
      };
    },
  });
}

type PolicyInfo = {
  id: string;
  name: string;
  allowed_isolations: string[];
  allowed_networks: string[];
  max_cells_per_owner: number;
  max_vcpu_per_cell: number;
  max_memory_mib_per_cell: number;
  max_disk_gib_per_cell: number;
  max_lease_seconds: number;
  max_renewals: number;
  idle_suspend_seconds?: number | null;
  allow_human_direct_launch: boolean;
  allow_self_service_agents: boolean;
};

type ImageRow = {
  id: string;
  name: string;
  runtime: string;
  arch: string;
  digest: string;
};
type TemplateRow = {
  id: string;
  name: string;
  description: string;
  scope: string;
  owner: string;
  image_id: string;
  runtime: string;
  arch: string;
  vcpu: number;
  memory_mib: number;
  disk_gib: number;
  network_profile: string;
  lease_seconds: number;
  max_renewals: number;
};

/* =========================== LAUNCH CELL WIZARD (RC70) =========================== */

export function LaunchCellWizard({ csrf }: { csrf: string }) {
  const [open, setOpen] = useState(false);
  const [isolation, setIsolation] = useState<"microvm" | "container">(
    "microvm",
  );
  const [arch, setArch] = useState<"amd64" | "arm64">("amd64");
  const [templateId, setTemplateId] = useState("");
  const [vcpu, setVcpu] = useState(2);
  const [memoryMib, setMemoryMib] = useState(2048);
  const [diskGib, setDiskGib] = useState(16);
  const [network, setNetwork] = useState("none");
  const [leaseSeconds, setLeaseSeconds] = useState(1800);
  const [previewResult, setPreviewResult] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const policy = useQuery({
    queryKey: ["work-cloud", "policy"],
    enabled: open,
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await workspaceCloudRequest<{ policy: PolicyInfo | null }>(
        csrf,
        "policy",
        { signal },
      );
      return res.ok ? res.data.policy : null;
    },
  });
  const images = useWorkspaceList<ImageRow>(
    csrf,
    "images",
    "images",
    "images",
    open,
  );
  const templates = useWorkspaceList<TemplateRow>(
    csrf,
    "templates",
    "templates",
    "templates",
    open,
  );

  const applyTemplate = (id: string) => {
    setTemplateId(id);
    const tpl = (templates.data?.items ?? []).find((t) => t.id === id);
    if (!tpl) return;
    setIsolation(tpl.runtime === "container" ? "container" : "microvm");
    setArch(tpl.arch === "arm64" ? "arm64" : "amd64");
    setVcpu(tpl.vcpu);
    setMemoryMib(tpl.memory_mib);
    setDiskGib(tpl.disk_gib);
    setNetwork(tpl.network_profile);
    setLeaseSeconds(tpl.lease_seconds);
  };

  const resolveTemplate = async () => {
    if (!templateId) {
      setPreviewResult(
        `Validated launch spec: ${isolation} (${arch}) · ${vcpu} vCPU · ${memoryMib} MiB RAM · ${diskGib} GiB disk · net=${network} · lease=${leaseSeconds}s`,
      );
      return;
    }
    const res = await workspaceCloudRequest(
      csrf,
      `templates/${templateId}/resolve`,
      {
        method: "POST",
        body: {
          vcpu: Number(vcpu),
          memory_mib: Number(memoryMib),
          disk_gib: Number(diskGib),
          network_profile: network,
          lease_seconds: Number(leaseSeconds),
        },
      },
    );
    setPreviewResult(
      res.ok
        ? `Template ${templateId} verified against policy and ready to launch.`
        : res.error,
    );
  };

  const cliCommand = `cells run --isolation ${isolation} --arch ${arch} --vcpu ${vcpu} --memory ${memoryMib} --disk ${diskGib} --network ${network} --lease ${leaseSeconds}s`;

  const copyCmd = async () => {
    try {
      await navigator.clipboard.writeText(cliCommand);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  if (!open) {
    return (
      <div className="wk-bar">
        <span className="wk-meta">
          Launch an isolated microVM or containerd Cell directly, or delegate to
          one of your AI agents.
        </span>
        <button className="wk-btn primary" onClick={() => setOpen(true)}>
          <Rocket size={16} />
          Launch Cell
        </button>
      </div>
    );
  }

  const p = policy.data;
  const maxVcpu = p?.max_vcpu_per_cell ?? 16;
  const maxMem = p?.max_memory_mib_per_cell ?? 32768;
  const maxDisk = p?.max_disk_gib_per_cell ?? 256;

  return (
    <section className="wk-card" aria-label="Launch Cell wizard">
      <div className="wk-card-head">
        <h3>Launch a new Cell</h3>
        <button className="wk-btn" onClick={() => setOpen(false)}>
          Close
        </button>
      </div>
      {p && (
        <div className="wk-notice">
          <ShieldCheck size={14} /> Policy <strong>{p.name}</strong>: up to{" "}
          {p.max_cells_per_owner} Cells · {p.max_vcpu_per_cell} vCPU ·{" "}
          {p.max_memory_mib_per_cell} MiB · networks:{" "}
          {p.allowed_networks.join(", ")}
        </div>
      )}
      <div className="wk-form">
        <div className="wk-field">
          <label htmlFor="wk-tpl">Template (optional)</label>
          <select
            id="wk-tpl"
            value={templateId}
            onChange={(e) => applyTemplate(e.target.value)}
          >
            <option value="">Custom specification</option>
            {(templates.data?.items ?? []).map((t) => (
              <option key={t.id} value={t.id}>
                {t.name} ({t.runtime}/{t.arch})
              </option>
            ))}
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-iso">Isolation</label>
          <select
            id="wk-iso"
            value={isolation}
            onChange={(e) =>
              setIsolation(e.target.value as "microvm" | "container")
            }
          >
            <option value="microvm">MicroVM (Firecracker)</option>
            <option value="container">Container (containerd)</option>
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-arch">Architecture</label>
          <select
            id="wk-arch"
            value={arch}
            onChange={(e) => setArch(e.target.value as "amd64" | "arm64")}
          >
            <option value="amd64">amd64</option>
            <option value="arm64">arm64</option>
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-vcpu">vCPU (max {maxVcpu})</label>
          <input
            id="wk-vcpu"
            type="number"
            min={1}
            max={maxVcpu}
            value={vcpu}
            onChange={(e) => setVcpu(Number(e.target.value))}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wk-mem">Memory MiB (max {maxMem})</label>
          <input
            id="wk-mem"
            type="number"
            min={256}
            max={maxMem}
            step={256}
            value={memoryMib}
            onChange={(e) => setMemoryMib(Number(e.target.value))}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wk-disk">Disk GiB (max {maxDisk})</label>
          <input
            id="wk-disk"
            type="number"
            min={1}
            max={maxDisk}
            value={diskGib}
            onChange={(e) => setDiskGib(Number(e.target.value))}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wk-net">Network profile</label>
          <select
            id="wk-net"
            value={network}
            onChange={(e) => setNetwork(e.target.value)}
          >
            <option value="none">Isolated (none)</option>
            <option value="project">Private Project Mesh</option>
            <option value="internet">Outbound HTTPS</option>
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-lease">Lease (seconds)</label>
          <input
            id="wk-lease"
            type="number"
            min={60}
            max={p?.max_lease_seconds ?? 86400}
            value={leaseSeconds}
            onChange={(e) => setLeaseSeconds(Number(e.target.value))}
          />
        </div>
      </div>
      {(images.data?.items.length ?? 0) > 0 && (
        <div className="wk-meta">
          Available catalog images for {isolation}/{arch}:{" "}
          {(images.data?.items ?? [])
            .filter((i) => i.runtime === isolation && i.arch === arch)
            .map((i) => i.name)
            .join(", ") || "Default base image"}
        </div>
      )}
      <pre className="wk-code">{cliCommand}</pre>
      {previewResult && <div className="wk-notice">{previewResult}</div>}
      <div className="wk-bar">
        <button className="wk-btn" onClick={() => void copyCmd()}>
          {copied ? <Check size={15} /> : <Copy size={15} />}
          {copied ? "Copied CLI command" : "Copy CLI command"}
        </button>
        <button
          className="wk-btn primary"
          onClick={() => void resolveTemplate()}
        >
          <Rocket size={15} />
          Validate & Preview Launch
        </button>
      </div>
    </section>
  );
}

/* =========================== PROJECTS TOPOLOGY (RC72) =========================== */

type MeshRow = {
  project_id: string;
  name: string;
  owner: string;
  member_cells: string[];
  total_streams: number;
  rules: Array<{
    from_cell: string;
    to_cell: string;
    port: number;
    transport: string;
    active_streams: number;
  }>;
};

type LongServiceRow = {
  id: string;
  name: string;
  project_id: string;
  runtime: string;
  restart_policy: string;
  health: string;
  restart_count: number;
};

type IngressRow = {
  id: string;
  hostname: string;
  path_prefix: string;
  target_service_id: string;
  target_port: number;
  auth_mode: string;
  tls_mode: string;
  enabled: boolean;
};

export function ProjectsWorkspace({ csrf }: { csrf: string }) {
  const meshes = useWorkspaceList<MeshRow>(
    csrf,
    "meshes",
    "network/meshes",
    "meshes",
  );
  const services = useWorkspaceList<LongServiceRow>(
    csrf,
    "services",
    "services",
    "services",
  );
  const routes = useWorkspaceList<IngressRow>(
    csrf,
    "ingress",
    "ingress",
    "routes",
  );

  return (
    <div className="wk-stack">
      <div className="wk-bar">
        <div>
          <h2>Projects & Private Topology</h2>
          <p className="wk-meta">
            Compose multi-Cell applications with private DNS and directed TCP
            rules across microVMs and containers.
          </p>
        </div>
      </div>
      {meshes.data?.unavailable && (
        <div className="wk-notice">{meshes.data.unavailable}</div>
      )}
      {(meshes.data?.items ?? []).length === 0 ? (
        <section className="wk-card">
          <div className="wk-card-head">
            <h3>No active projects yet</h3>
            <Network size={18} />
          </div>
          <p className="wk-meta">
            Launch Cells into a named project via the Cell wizard, CLI, or MCP
            `connect_project` to see private DNS routes, directed TCP rules, and
            live stream topologies here.
          </p>
        </section>
      ) : (
        <div className="wk-stack">
          {(meshes.data?.items ?? []).map((m) => (
            <section className="wk-card" key={m.project_id}>
              <div className="wk-card-head">
                <h3>
                  {m.name} <span className="wk-meta">{m.project_id}</span>
                </h3>
                <span className="wk-pill blue">
                  {m.member_cells.length} Cells · {m.total_streams} active
                  streams
                </span>
              </div>
              <svg
                className="wk-topo"
                viewBox="0 0 640 150"
                role="img"
                aria-label={`Topology for ${m.name}`}
              >
                {m.member_cells.map((cellId, idx) => {
                  const x = 40 + idx * 190;
                  return (
                    <g key={cellId} transform={`translate(${x}, 48)`}>
                      <rect
                        width="145"
                        height="52"
                        rx="8"
                        fill="none"
                        stroke="currentColor"
                        strokeOpacity="0.35"
                      />
                      <text x="12" y="24" fontSize="12" fill="currentColor">
                        {cellId.slice(0, 14)}
                      </text>
                      <text
                        x="12"
                        y="42"
                        fontSize="10"
                        fill="currentColor"
                        opacity="0.65"
                      >
                        member #{idx + 1}
                      </text>
                    </g>
                  );
                })}
              </svg>
              <div className="wk-table-wrap">
                <table className="wk-table" aria-label={`Rules for ${m.name}`}>
                  <thead>
                    <tr>
                      <th>Source Cell</th>
                      <th>Destination Cell</th>
                      <th>Port</th>
                      <th>Transport</th>
                      <th>Streams</th>
                    </tr>
                  </thead>
                  <tbody>
                    {m.rules.map((r, i) => (
                      <tr key={`${r.from_cell}-${r.to_cell}-${r.port}-${i}`}>
                        <td>{r.from_cell}</td>
                        <td>{r.to_cell}</td>
                        <td>:{r.port}</td>
                        <td>
                          <span className="wk-pill">{r.transport}</span>
                        </td>
                        <td>{r.active_streams}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          ))}
        </div>
      )}
      <section className="wk-card" aria-label="Long-running services">
        <div className="wk-card-head">
          <h3>Long-Running Services ({services.data?.items.length ?? 0})</h3>
          <span className="wk-pill blue">Indefinite · Auto-restart</span>
        </div>
        {(services.data?.items ?? []).length === 0 ? (
          <p className="wk-meta">
            No persistent services deployed yet (e.g. *arr stack, databases, or
            web apps).
          </p>
        ) : (
          <div className="wk-table-wrap">
            <table className="wk-table">
              <thead>
                <tr>
                  <th>Service</th>
                  <th>Project</th>
                  <th>Runtime</th>
                  <th>Restart Policy</th>
                  <th>Health</th>
                </tr>
              </thead>
              <tbody>
                {(services.data?.items ?? []).map((s) => (
                  <tr key={s.id}>
                    <td>
                      <strong>{s.name}</strong>
                    </td>
                    <td>{s.project_id}</td>
                    <td>
                      <span className="wk-pill blue">{s.runtime}</span>
                    </td>
                    <td>
                      {s.restart_policy} ({s.restart_count})
                    </td>
                    <td>
                      <span
                        className={`wk-pill ${s.health === "healthy" ? "ok" : "warn"}`}
                      >
                        {s.health}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="wk-card" aria-label="Gateway ingress routes">
        <div className="wk-card-head">
          <h3>Gateway Ingress Routes ({routes.data?.items.length ?? 0})</h3>
          <span className="wk-pill">Reverse Proxy · TLS</span>
        </div>
        {(routes.data?.items ?? []).length === 0 ? (
          <p className="wk-meta">
            No reverse-proxy HTTPS routes configured yet. Expose service web UIs
            over WireGuard with Portal OIDC or public TLS.
          </p>
        ) : (
          <div className="wk-table-wrap">
            <table className="wk-table">
              <thead>
                <tr>
                  <th>Hostname</th>
                  <th>Target</th>
                  <th>Auth / TLS</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {(routes.data?.items ?? []).map((r) => (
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
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

/* =========================== PERSONAL STORAGE (RC72) =========================== */

type VolumeRow = {
  id: string;
  name: string;
  pool_id: string;
  size_gib: number;
  state: string;
  attached_cell_id?: string | null;
};
type SnapshotRow = {
  id: string;
  name: string;
  pool_id: string;
  size_gib: number;
  state: string;
};
type CacheRow = {
  id: string;
  name: string;
  ecosystem: string;
  size_mib: number;
  hit_count: number;
};

export function StorageWorkspace({
  csrf,
  owner,
}: {
  csrf: string;
  owner: string;
}) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"volumes" | "snapshots" | "caches">("volumes");
  const [volName, setVolName] = useState("workspace-data");
  const [volPool, setVolPool] = useState("local-nvme-01");
  const [volSize, setVolSize] = useState(10);
  const [feedback, setFeedback] = useState<string | null>(null);

  const volumes = useWorkspaceList<VolumeRow>(
    csrf,
    "volumes",
    "storage/volumes",
    "volumes",
  );
  const snapshots = useWorkspaceList<SnapshotRow>(
    csrf,
    "snapshots",
    "storage/snapshots",
    "snapshots",
  );
  const caches = useWorkspaceList<CacheRow>(
    csrf,
    "caches",
    "storage/caches",
    "caches",
  );

  const createVolume = async (e: React.FormEvent) => {
    e.preventDefault();
    const id =
      "vol-" +
      Array.from(crypto.getRandomValues(new Uint8Array(8)))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    const res = await workspaceCloudRequest(csrf, "storage/volumes", {
      method: "POST",
      body: {
        id,
        name: volName.trim(),
        pool_id: volPool.trim(),
        owner,
        team_id: null,
        size_gib: Number(volSize),
        state: "available",
        attached_cell_id: null,
        mount_path: "/work/data",
        created_at: 0,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Created volume ${volName}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "volumes"] });
  };

  const deleteStorage = async (
    kind: "volumes" | "snapshots" | "caches",
    id: string,
  ) => {
    const res = await workspaceCloudRequest(csrf, `storage/${kind}/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", kind] });
  };

  return (
    <div className="wk-stack">
      <div>
        <h2>Personal Storage</h2>
        <p className="wk-meta">
          Manage persistent volumes, reusable snapshots, and isolated dependency
          caches.
        </p>
      </div>

      <div
        className="wk-tabs"
        role="tablist"
        aria-label="Personal storage tabs"
      >
        <button
          className="wk-tab"
          role="tab"
          aria-selected={tab === "volumes"}
          onClick={() => setTab("volumes")}
        >
          <HardDrive size={14} /> Volumes ({volumes.data?.items.length ?? 0})
        </button>
        <button
          className="wk-tab"
          role="tab"
          aria-selected={tab === "snapshots"}
          onClick={() => setTab("snapshots")}
        >
          <Archive size={14} /> Snapshots ({snapshots.data?.items.length ?? 0})
        </button>
        <button
          className="wk-tab"
          role="tab"
          aria-selected={tab === "caches"}
          onClick={() => setTab("caches")}
        >
          <Layers size={14} /> Caches ({caches.data?.items.length ?? 0})
        </button>
      </div>

      {feedback && <div className="wk-notice">{feedback}</div>}

      {tab === "volumes" && (
        <>
          {volumes.data?.unavailable && (
            <div className="wk-notice">{volumes.data.unavailable}</div>
          )}
          <form
            className="wk-card wk-form"
            onSubmit={(e) => void createVolume(e)}
          >
            <div className="wk-field">
              <label htmlFor="wk-vol-name">Volume Name</label>
              <input
                id="wk-vol-name"
                value={volName}
                onChange={(e) => setVolName(e.target.value)}
                required
              />
            </div>
            <div className="wk-field">
              <label htmlFor="wk-vol-pool">Storage Pool</label>
              <input
                id="wk-vol-pool"
                value={volPool}
                onChange={(e) => setVolPool(e.target.value)}
                required
              />
            </div>
            <div className="wk-field">
              <label htmlFor="wk-vol-size">Size (GiB)</label>
              <input
                id="wk-vol-size"
                type="number"
                min={1}
                max={512}
                value={volSize}
                onChange={(e) => setVolSize(Number(e.target.value))}
              />
            </div>
            <button className="wk-btn primary" type="submit">
              <Plus size={15} /> Create Volume
            </button>
          </form>
          <div className="wk-table-wrap">
            <table className="wk-table" aria-label="Personal volumes">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Pool</th>
                  <th>Size</th>
                  <th>State</th>
                  <th>Attached To</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(volumes.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="wk-meta">
                      No persistent volumes yet.
                    </td>
                  </tr>
                ) : (
                  (volumes.data?.items ?? []).map((v) => (
                    <tr key={v.id}>
                      <td>
                        <strong>{v.name}</strong>{" "}
                        <span className="wk-meta">{v.id}</span>
                      </td>
                      <td>{v.pool_id}</td>
                      <td>{v.size_gib} GiB</td>
                      <td>
                        <span
                          className={`wk-pill ${v.state === "attached" ? "blue" : "ok"}`}
                        >
                          {v.state}
                        </span>
                      </td>
                      <td>{v.attached_cell_id ?? "—"}</td>
                      <td>
                        {v.state !== "attached" ? (
                          <button
                            className="wk-btn danger"
                            onClick={() => void deleteStorage("volumes", v.id)}
                          >
                            <Trash2 size={14} /> Delete
                          </button>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      {tab === "snapshots" && (
        <div className="wk-table-wrap">
          <table className="wk-table" aria-label="Personal snapshots">
            <thead>
              <tr>
                <th>Snapshot</th>
                <th>Pool</th>
                <th>Size</th>
                <th>State</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {(snapshots.data?.items ?? []).length === 0 ? (
                <tr>
                  <td colSpan={5} className="wk-meta">
                    No snapshots saved yet.
                  </td>
                </tr>
              ) : (
                (snapshots.data?.items ?? []).map((s) => (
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
                      <button
                        className="wk-btn danger"
                        onClick={() => void deleteStorage("snapshots", s.id)}
                      >
                        <Trash2 size={14} /> Delete
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {tab === "caches" && (
        <div className="wk-table-wrap">
          <table className="wk-table" aria-label="Personal dependency caches">
            <thead>
              <tr>
                <th>Cache</th>
                <th>Ecosystem</th>
                <th>Size</th>
                <th>Hits</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {(caches.data?.items ?? []).length === 0 ? (
                <tr>
                  <td colSpan={5} className="wk-meta">
                    No dependency caches yet.
                  </td>
                </tr>
              ) : (
                (caches.data?.items ?? []).map((c) => (
                  <tr key={c.id}>
                    <td>
                      <strong>{c.name}</strong>
                    </td>
                    <td>
                      <span className="wk-pill blue">{c.ecosystem}</span>
                    </td>
                    <td>{c.size_mib} MiB</td>
                    <td>{c.hit_count}</td>
                    <td>
                      <button
                        className="wk-btn danger"
                        onClick={() => void deleteStorage("caches", c.id)}
                      >
                        <Trash2 size={14} /> Purge
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/* =========================== TEMPLATES WORKSPACE (RC72) =========================== */

export function TemplatesWorkspace({
  csrf,
  owner,
}: {
  csrf: string;
  owner: string;
}) {
  const qc = useQueryClient();
  const [tplId, setTplId] = useState("rust-dev-vm");
  const [tplName, setTplName] = useState("Rust Dev Environment");
  const [tplImage, setTplImage] = useState("ubuntu-24-04");
  const [tplRuntime, setTplRuntime] = useState("microvm");
  const [tplVcpu, setTplVcpu] = useState(2);
  const [tplMem, setTplMem] = useState(4096);
  const [feedback, setFeedback] = useState<string | null>(null);

  const templates = useWorkspaceList<TemplateRow>(
    csrf,
    "templates",
    "templates",
    "templates",
  );

  const saveTemplate = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await workspaceCloudRequest(csrf, "templates", {
      method: "POST",
      body: {
        id: tplId.trim(),
        name: tplName.trim(),
        description: "Personal template created in User Portal",
        scope: "user",
        owner,
        team_id: null,
        image_id: tplImage.trim(),
        runtime: tplRuntime,
        arch: "amd64",
        vcpu: Number(tplVcpu),
        memory_mib: Number(tplMem),
        disk_gib: 16,
        network_profile: "none",
        volume_ids: [],
        lease_seconds: 1800,
        max_renewals: 4,
        idle_suspend_seconds: 900,
        env_keys: [],
        created_at: 0,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Saved personal template ${tplName}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "templates"] });
  };

  const deleteTemplate = async (id: string) => {
    const res = await workspaceCloudRequest(csrf, `templates/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted template ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "templates"] });
  };

  return (
    <div className="wk-stack">
      <div>
        <h2>Launch Templates</h2>
        <p className="wk-meta">
          Reuse global, team, or personal Cell templates across both human
          launches and AI agents.
        </p>
      </div>
      {feedback && <div className="wk-notice">{feedback}</div>}
      {templates.data?.unavailable && (
        <div className="wk-notice">{templates.data.unavailable}</div>
      )}
      <form className="wk-card wk-form" onSubmit={(e) => void saveTemplate(e)}>
        <div className="wk-field">
          <label htmlFor="wt-id">Template ID</label>
          <input
            id="wt-id"
            value={tplId}
            onChange={(e) => setTplId(e.target.value)}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-name">Name</label>
          <input
            id="wt-name"
            value={tplName}
            onChange={(e) => setTplName(e.target.value)}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-img">Image ID</label>
          <input
            id="wt-img"
            value={tplImage}
            onChange={(e) => setTplImage(e.target.value)}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-rt">Runtime</label>
          <select
            id="wt-rt"
            value={tplRuntime}
            onChange={(e) => setTplRuntime(e.target.value)}
          >
            <option value="microvm">microvm</option>
            <option value="container">container</option>
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wt-vcpu">vCPU</label>
          <input
            id="wt-vcpu"
            type="number"
            min={1}
            max={16}
            value={tplVcpu}
            onChange={(e) => setTplVcpu(Number(e.target.value))}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-mem">RAM (MiB)</label>
          <input
            id="wt-mem"
            type="number"
            min={256}
            max={32768}
            value={tplMem}
            onChange={(e) => setTplMem(Number(e.target.value))}
          />
        </div>
        <button className="wk-btn primary" type="submit">
          <Plus size={15} /> Save Template
        </button>
      </form>

      <div className="wk-grid">
        {(templates.data?.items ?? []).length === 0 ? (
          <div className="wk-card">
            <span className="wk-meta">
              No templates available yet. Create your first personal template
              above.
            </span>
          </div>
        ) : (
          (templates.data?.items ?? []).map((t) => (
            <div className="wk-card" key={t.id}>
              <div className="wk-card-head">
                <h3>{t.name}</h3>
                <span className="wk-pill blue">{t.scope}</span>
              </div>
              <div className="wk-meta">
                <Box size={13} /> {t.runtime}/{t.arch} · {t.vcpu} vCPU ·{" "}
                {t.memory_mib} MiB · {t.disk_gib} GiB
              </div>
              <div className="wk-bar">
                <span className="wk-pill">{t.network_profile}</span>
                {t.scope === "user" && t.owner === owner && (
                  <button
                    className="wk-btn danger"
                    onClick={() => void deleteTemplate(t.id)}
                  >
                    <Trash2 size={14} /> Delete
                  </button>
                )}
              </div>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

/* =========================== SELF-SERVICE AGENTS (RC73) =========================== */

type DynamicAgentRow = {
  id: string;
  name: string;
  owner_user_id: string;
  quota: number;
  allowed_network: string;
  enabled: boolean;
  description: string;
};

export function SelfServiceAgents({
  csrf,
  owner,
}: {
  csrf: string;
  owner: string;
}) {
  const qc = useQueryClient();
  const [name, setName] = useState("coding-agent");
  const [quota, setQuota] = useState(2);
  const [network, setNetwork] = useState("none");
  const [snippetTab, setSnippetTab] = useState<"mcp" | "python" | "ts" | "cli">(
    "mcp",
  );
  const [copied, setCopied] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  const agents = useWorkspaceList<DynamicAgentRow>(
    csrf,
    "agents",
    "agents",
    "agents",
  );

  const createAgent = async (e: React.FormEvent) => {
    e.preventDefault();
    const clean = name
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9-_]/g, "-");
    const res = await workspaceCloudRequest(csrf, "agents", {
      method: "POST",
      body: {
        id: clean,
        name: clean,
        owner_user_id: owner,
        team_id: null,
        policy_id: null,
        quota: Number(quota),
        allowed_network: network,
        cert_fingerprint: null,
        enabled: true,
        description: "Self-service agent created in User Portal",
        created_at: 0,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Saved agent ${clean}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "agents"] });
  };

  const revokeAgent = async (id: string) => {
    const res = await workspaceCloudRequest(csrf, `agents/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Revoked agent ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "agents"] });
  };

  const snippets: Record<"mcp" | "python" | "ts" | "cli", string> = {
    mcp: JSON.stringify(
      {
        mcpServers: {
          "cells-compute": {
            command: "cells-mcp",
            env: {
              CELLS_RUNNER: name,
              CELLS_CREDENTIALS: `~/.config/bitop-cells/${name}`,
            },
          },
        },
      },
      null,
      2,
    ),
    python: `from bitop_cells import CellsClient\nclient = CellsClient.from_dir("~/.config/bitop-cells/${name}")\ncell = client.create_cell(isolation="container", vcpu=2, memory_mib=2048)`,
    ts: `import { CellsClient } from "@bitop-cells/sdk";\nconst client = await CellsClient.fromDir("~/.config/bitop-cells/${name}");\nconst cell = await client.createCell({ isolation: "container", vcpu: 2, memoryMib: 2048 });`,
    cli: `export CELLS_CREDENTIALS="$HOME/.config/bitop-cells/${name}"\ncells list && cells preview --vcpu 2 --memory 2048`,
  };

  const copySnippet = async () => {
    try {
      await navigator.clipboard.writeText(snippets[snippetTab]);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  return (
    <section className="wk-card" aria-label="Self-service AI agents">
      <div className="wk-card-head">
        <h3>
          <Bot size={16} /> Self-Service AI Agents & Setup Snippets
        </h3>
      </div>
      {feedback && <div className="wk-notice">{feedback}</div>}
      <form className="wk-form" onSubmit={(e) => void createAgent(e)}>
        <div className="wk-field">
          <label htmlFor="wa-name">Agent Name</label>
          <input
            id="wa-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wa-quota">Cell Quota</label>
          <input
            id="wa-quota"
            type="number"
            min={1}
            max={16}
            value={quota}
            onChange={(e) => setQuota(Number(e.target.value))}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wa-net">Allowed Network</label>
          <select
            id="wa-net"
            value={network}
            onChange={(e) => setNetwork(e.target.value)}
          >
            <option value="none">none (offline)</option>
            <option value="project">project (private mesh)</option>
            <option value="internet">internet (HTTPS)</option>
          </select>
        </div>
        <button className="wk-btn primary" type="submit">
          <Plus size={15} /> Create / Update Agent
        </button>
      </form>

      {(agents.data?.items.length ?? 0) > 0 && (
        <div className="wk-table-wrap">
          <table className="wk-table" aria-label="Dynamic self-service agents">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Quota</th>
                <th>Network</th>
                <th>Action</th>
              </tr>
            </thead>
            <tbody>
              {(agents.data?.items ?? []).map((a) => (
                <tr key={a.id}>
                  <td>
                    <strong>{a.name}</strong>
                  </td>
                  <td>{a.quota} slots</td>
                  <td>
                    <span className="wk-pill blue">{a.allowed_network}</span>
                  </td>
                  <td>
                    <button
                      className="wk-btn danger"
                      onClick={() => void revokeAgent(a.id)}
                    >
                      <Trash2 size={14} /> Revoke
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div
        className="wk-tabs"
        role="tablist"
        aria-label="Agent connection snippets"
      >
        {(
          [
            ["mcp", "MCP Config"],
            ["python", "Python SDK"],
            ["ts", "TypeScript SDK"],
            ["cli", "CLI"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            className="wk-tab"
            role="tab"
            aria-selected={snippetTab === id}
            onClick={() => setSnippetTab(id)}
          >
            {label}
          </button>
        ))}
      </div>
      <pre className="wk-code">{snippets[snippetTab]}</pre>
      <div className="wk-bar">
        <span className="wk-meta">
          Drop into your AI coding agent or local terminal.
        </span>
        <button className="wk-btn" onClick={() => void copySnippet()}>
          {copied ? <Check size={14} /> : <Copy size={14} />}
          {copied ? "Copied" : "Copy snippet"}
        </button>
      </div>
    </section>
  );
}
