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
  Download,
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

const SIZE_PRESETS = [
  { id: "nano", label: "nano", vcpu: 1, memoryMib: 512, diskGib: 1 },
  { id: "micro", label: "micro", vcpu: 1, memoryMib: 1024, diskGib: 4 },
  { id: "small", label: "small", vcpu: 2, memoryMib: 2048, diskGib: 16 },
  { id: "medium", label: "medium", vcpu: 4, memoryMib: 4096, diskGib: 32 },
] as const;

export function LaunchCellWizard({ csrf }: { csrf: string }) {
  const [open, setOpen] = useState(false);
  const [isolation, setIsolation] = useState<"microvm" | "container">(
    "microvm",
  );
  const [arch, setArch] = useState<"amd64" | "arm64">("amd64");
  const [templateId, setTemplateId] = useState("");
  const [imageId, setImageId] = useState("");
  const [sizePreset, setSizePreset] = useState<string>("nano");
  const [vcpu, setVcpu] = useState(1);
  const [memoryMib, setMemoryMib] = useState(512);
  const [diskGib, setDiskGib] = useState(1);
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

  const applyPreset = (presetId: string) => {
    const preset = SIZE_PRESETS.find((s) => s.id === presetId);
    if (!preset) return;
    setSizePreset(preset.id);
    setVcpu(preset.vcpu);
    setMemoryMib(preset.memoryMib);
    setDiskGib(preset.diskGib);
    setPreviewResult(null);
  };

  const applyTemplate = (id: string) => {
    setTemplateId(id);
    setPreviewResult(null);
    const tpl = (templates.data?.items ?? []).find((t) => t.id === id);
    if (!tpl) return;
    setIsolation(tpl.runtime === "container" ? "container" : "microvm");
    setArch(tpl.arch === "arm64" ? "arm64" : "amd64");
    setImageId(tpl.image_id);
    setSizePreset("custom");
    setVcpu(tpl.vcpu);
    setMemoryMib(tpl.memory_mib);
    setDiskGib(tpl.disk_gib);
    setNetwork(tpl.network_profile);
    setLeaseSeconds(tpl.lease_seconds);
  };

  const p = policy.data;
  const maxVcpu = p?.max_vcpu_per_cell ?? 16;
  const maxMem = p?.max_memory_mib_per_cell ?? 32768;
  const maxDisk = p?.max_disk_gib_per_cell ?? 256;
  const maxLease = p?.max_lease_seconds ?? 86400;

  const validateAndPreview = async () => {
    const errs: string[] = [];
    if (!Number.isInteger(vcpu) || vcpu < 1 || vcpu > maxVcpu) {
      errs.push(`vCPU must be between 1 and ${maxVcpu}`);
    }
    if (!Number.isInteger(memoryMib) || memoryMib < 256 || memoryMib > maxMem) {
      errs.push(`Memory must be between 256 and ${maxMem} MiB`);
    }
    if (!Number.isInteger(diskGib) || diskGib < 1 || diskGib > maxDisk) {
      errs.push(`Disk must be between 1 and ${maxDisk} GiB`);
    }
    if (
      !Number.isInteger(leaseSeconds) ||
      leaseSeconds < 60 ||
      leaseSeconds > maxLease
    ) {
      errs.push(`Lease must be between 60 and ${maxLease} seconds`);
    }
    if (p && !p.allowed_isolations.includes(isolation)) {
      errs.push(`Isolation "${isolation}" is not permitted by policy ${p.id}`);
    }
    if (p && !p.allowed_networks.includes(network)) {
      errs.push(`Network "${network}" is not permitted by policy ${p.id}`);
    }
    if (errs.length > 0) {
      setPreviewResult(`Invalid specification: ${errs.join("; ")}.`);
      return;
    }

    if (!templateId) {
      if (!p) {
        setPreviewResult(
          `Spec within default bounds (${isolation}/${arch}, ${vcpu} vCPU, ${memoryMib} MiB, ${diskGib} GiB, ${leaseSeconds}s). No platform policy is assigned to your user yet — ask an admin to assign a policy, or launch via your linked MCP agent / cells-ctl CLI.`,
        );
      } else {
        setPreviewResult(
          `Spec validated against policy ${p.name} (${isolation}/${arch}, ${vcpu} vCPU, ${memoryMib} MiB, ${diskGib} GiB, net=${network}, lease=${leaseSeconds}s). Copy the cells-ctl command below or launch via your linked MCP agent.`,
        );
      }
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
        ? `Template ${templateId} verified against control-plane policy. Use the cells-ctl CLI or your linked MCP agent to launch.`
        : res.error,
    );
  };

  const selectedImage = imageId || "ubuntu:24.04";
  const cliClass =
    sizePreset !== "custom"
      ? sizePreset
      : vcpu <= 1 && memoryMib <= 512
        ? "nano"
        : "micro";
  const cliCommand = `cells-ctl preview --image ${selectedImage} --class ${cliClass} --arch ${arch} --network ${network} --ttl ${leaseSeconds}`;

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
          Preview a Cell specification against your policy, or delegate launches
          to your linked AI agents.
        </span>
        <button className="wk-btn primary" onClick={() => setOpen(true)}>
          <Rocket size={16} />
          Plan & Preview Cell
        </button>
      </div>
    );
  }

  const availableImages = (images.data?.items ?? []).filter(
    (i) => i.runtime === isolation && i.arch === arch,
  );

  return (
    <section className="wk-card" aria-label="Cell specification planner">
      <div className="wk-card-head">
        <h3>Plan & Preview a Cell</h3>
        <button className="wk-btn" onClick={() => setOpen(false)}>
          Close
        </button>
      </div>
      {p ? (
        <div className="wk-notice">
          <ShieldCheck size={14} /> Policy <strong>{p.name}</strong>: up to{" "}
          {p.max_cells_per_owner} Cells · {p.max_vcpu_per_cell} vCPU ·{" "}
          {p.max_memory_mib_per_cell} MiB · networks:{" "}
          {p.allowed_networks.join(", ")}
        </div>
      ) : (
        !policy.isPending && (
          <div className="wk-notice">
            No platform policy is assigned to your account yet. Limits shown are
            client defaults; ask an administrator to assign a policy in Admin →
            Identity & Policies → Users.
          </div>
        )
      )}
      <div className="wk-presets" role="group" aria-label="Size presets">
        {SIZE_PRESETS.map((preset) => (
          <button
            key={preset.id}
            type="button"
            className="wk-preset"
            aria-pressed={sizePreset === preset.id}
            onClick={() => applyPreset(preset.id)}
          >
            {preset.label} ({preset.vcpu} vCPU · {preset.memoryMib} MiB ·{" "}
            {preset.diskGib} GiB)
          </button>
        ))}
      </div>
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
          <label htmlFor="wk-img">Base Image</label>
          <select
            id="wk-img"
            value={imageId}
            onChange={(e) => {
              setImageId(e.target.value);
              setPreviewResult(null);
            }}
          >
            <option value="">
              {availableImages.length === 0
                ? "Default worker image (ubuntu:24.04)"
                : "Select catalog image…"}
            </option>
            {availableImages.map((img) => (
              <option key={img.id} value={img.id}>
                {img.name} ({img.id})
              </option>
            ))}
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-iso">Isolation</label>
          <select
            id="wk-iso"
            value={isolation}
            onChange={(e) => {
              setIsolation(e.target.value as "microvm" | "container");
              setPreviewResult(null);
            }}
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
            onChange={(e) => {
              setArch(e.target.value as "amd64" | "arm64");
              setPreviewResult(null);
            }}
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
            onChange={(e) => {
              setSizePreset("custom");
              setVcpu(Number(e.target.value));
              setPreviewResult(null);
            }}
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
            onChange={(e) => {
              setSizePreset("custom");
              setMemoryMib(Number(e.target.value));
              setPreviewResult(null);
            }}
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
            onChange={(e) => {
              setSizePreset("custom");
              setDiskGib(Number(e.target.value));
              setPreviewResult(null);
            }}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wk-net">Network profile</label>
          <select
            id="wk-net"
            value={network}
            onChange={(e) => {
              setNetwork(e.target.value);
              setPreviewResult(null);
            }}
          >
            <option value="none">Isolated (none)</option>
            <option value="project">Private Project Mesh</option>
            <option value="internet">Outbound HTTPS</option>
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wk-lease">Lease (seconds, max {maxLease})</label>
          <input
            id="wk-lease"
            type="number"
            min={60}
            max={maxLease}
            value={leaseSeconds}
            onChange={(e) => {
              setLeaseSeconds(Number(e.target.value));
              setPreviewResult(null);
            }}
          />
        </div>
      </div>
      <pre className="wk-code">{cliCommand}</pre>
      {previewResult && <div className="wk-notice">{previewResult}</div>}
      <div className="wk-bar">
        <button className="wk-btn" onClick={() => void copyCmd()}>
          {copied ? <Check size={15} /> : <Copy size={15} />}
          {copied ? "Copied CLI command" : "Copy cells-ctl preview"}
        </button>
        <button
          className="wk-btn primary"
          onClick={() => void validateAndPreview()}
        >
          <Rocket size={15} />
          {templateId ? "Resolve Template" : "Validate Spec"}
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
              {m.member_cells.length === 0 ? (
                <div className="wk-notice">
                  No Cells joined to this project mesh yet. Join Cells via MCP{" "}
                  <code>set_project</code> / <code>connect_project</code> to see
                  the live topology graph here.
                </div>
              ) : (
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
              )}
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
                    {m.rules.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="wk-meta">
                          No directed TCP rules configured in this mesh yet.
                        </td>
                      </tr>
                    ) : (
                      m.rules.map((r, i) => (
                        <tr key={`${r.from_cell}-${r.to_cell}-${r.port}-${i}`}>
                          <td>{r.from_cell}</td>
                          <td>{r.to_cell}</td>
                          <td>:{r.port}</td>
                          <td>
                            <span className="wk-pill">{r.transport}</span>
                          </td>
                          <td>{r.active_streams}</td>
                        </tr>
                      ))
                    )}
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
            No persistent services deployed yet (e.g. databases, web apps, or
            background workers).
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

type StoragePoolOption = {
  id: string;
  name: string;
  backend: string;
  region: string;
  zone: string;
  total_gib: number;
  used_gib: number;
  reserved_gib: number;
};

export function StorageWorkspace({ csrf }: { csrf: string; owner: string }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"volumes" | "snapshots" | "caches">("volumes");
  const [volName, setVolName] = useState("");
  const [volPool, setVolPool] = useState("");
  const [volSize, setVolSize] = useState(10);
  const [feedback, setFeedback] = useState<string | null>(null);

  const pools = useWorkspaceList<StoragePoolOption>(
    csrf,
    "storage-pools",
    "storage/pools",
    "pools",
  );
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

  const activePools = pools.data?.items ?? [];
  const effectivePool = volPool || activePools[0]?.id || "";

  const createVolume = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!effectivePool) {
      setFeedback(
        "No healthy storage pools are configured yet. Ask an administrator to register one in Admin → Storage → Storage Pools.",
      );
      return;
    }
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
        pool_id: effectivePool,
        size_gib: Number(volSize),
      },
    });
    setFeedback(res.ok ? `Created volume ${volName.trim()}` : res.error);
    if (res.ok) setVolName("");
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
          {!pools.isPending && activePools.length === 0 && (
            <div className="wk-notice">
              No active storage pools are available yet. Ask an administrator to
              register a storage pool in Admin → Storage → Storage Pools before
              creating volumes.
            </div>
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
                placeholder="e.g. workspace-data"
                onChange={(e) => {
                  setVolName(e.target.value);
                  setFeedback(null);
                }}
                required
              />
            </div>
            <div className="wk-field">
              <label htmlFor="wk-vol-pool">Storage Pool</label>
              <select
                id="wk-vol-pool"
                value={effectivePool}
                disabled={activePools.length === 0}
                onChange={(e) => {
                  setVolPool(e.target.value);
                  setFeedback(null);
                }}
                required
              >
                {activePools.length === 0 ? (
                  <option value="">No storage pools available</option>
                ) : (
                  activePools.map((pool) => (
                    <option key={pool.id} value={pool.id}>
                      {pool.name} ({pool.id} ·{" "}
                      {Math.max(0, pool.total_gib - pool.reserved_gib)} GiB
                      free)
                    </option>
                  ))
                )}
              </select>
            </div>
            <div className="wk-field">
              <label htmlFor="wk-vol-size">Size (GiB)</label>
              <input
                id="wk-vol-size"
                type="number"
                min={1}
                max={512}
                value={volSize}
                onChange={(e) => {
                  setVolSize(Number(e.target.value));
                  setFeedback(null);
                }}
              />
            </div>
            <button
              className="wk-btn primary"
              type="submit"
              disabled={activePools.length === 0}
            >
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
  const [tplId, setTplId] = useState("");
  const [tplName, setTplName] = useState("");
  const [tplImage, setTplImage] = useState("");
  const [tplRuntime, setTplRuntime] = useState("microvm");
  const [tplVcpu, setTplVcpu] = useState(2);
  const [tplMem, setTplMem] = useState(4096);
  const [feedback, setFeedback] = useState<string | null>(null);

  const images = useWorkspaceList<ImageRow>(csrf, "images", "images", "images");
  const templates = useWorkspaceList<TemplateRow>(
    csrf,
    "templates",
    "templates",
    "templates",
  );

  const catalogImages = images.data?.items ?? [];
  const effectiveImage = tplImage || catalogImages[0]?.id || "";

  const saveTemplate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!effectiveImage) {
      setFeedback(
        "No catalog images are registered yet. Ask an administrator to register a base image in Admin → Catalog → Base & Dev Images.",
      );
      return;
    }
    const chosenImg = catalogImages.find((i) => i.id === effectiveImage);
    const res = await workspaceCloudRequest(csrf, "templates", {
      method: "POST",
      body: {
        id: tplId.trim(),
        name: tplName.trim(),
        description: "Personal template created in User Portal",
        scope: "user",
        owner,
        image_id: effectiveImage,
        runtime: chosenImg?.runtime ?? tplRuntime,
        arch: chosenImg?.arch ?? "amd64",
        vcpu: Number(tplVcpu),
        memory_mib: Number(tplMem),
        disk_gib: 16,
        network_profile: "none",
        volume_ids: [],
        lease_seconds: 1800,
        max_renewals: 4,
        idle_suspend_seconds: 900,
        env_keys: [],
      },
    });
    setFeedback(
      res.ok ? `Saved personal template ${tplName.trim()}` : res.error,
    );
    if (res.ok) {
      setTplId("");
      setTplName("");
    }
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
      {!images.isPending && catalogImages.length === 0 && (
        <div className="wk-notice">
          No base images are registered in the catalog yet. Ask an administrator
          to register pinned images in Admin → Catalog before creating
          templates.
        </div>
      )}
      <form className="wk-card wk-form" onSubmit={(e) => void saveTemplate(e)}>
        <div className="wk-field">
          <label htmlFor="wt-id">Template ID</label>
          <input
            id="wt-id"
            value={tplId}
            placeholder="e.g. rust-dev-vm"
            onChange={(e) => {
              setTplId(e.target.value);
              setFeedback(null);
            }}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-name">Name</label>
          <input
            id="wt-name"
            value={tplName}
            placeholder="e.g. Rust Dev Environment"
            onChange={(e) => {
              setTplName(e.target.value);
              setFeedback(null);
            }}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wt-img">Base Image</label>
          <select
            id="wt-img"
            value={effectiveImage}
            disabled={catalogImages.length === 0}
            onChange={(e) => {
              setTplImage(e.target.value);
              const img = catalogImages.find((i) => i.id === e.target.value);
              if (img) setTplRuntime(img.runtime);
              setFeedback(null);
            }}
            required
          >
            {catalogImages.length === 0 ? (
              <option value="">No catalog images available</option>
            ) : (
              catalogImages.map((img) => (
                <option key={img.id} value={img.id}>
                  {img.name} ({img.id} · {img.runtime}/{img.arch})
                </option>
              ))
            )}
          </select>
        </div>
        <div className="wk-field">
          <label htmlFor="wt-rt">Runtime</label>
          <select
            id="wt-rt"
            value={tplRuntime}
            onChange={(e) => {
              setTplRuntime(e.target.value);
              setFeedback(null);
            }}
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
            onChange={(e) => {
              setTplVcpu(Number(e.target.value));
              setFeedback(null);
            }}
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
            onChange={(e) => {
              setTplMem(Number(e.target.value));
              setFeedback(null);
            }}
          />
        </div>
        <button
          className="wk-btn primary"
          type="submit"
          disabled={catalogImages.length === 0}
        >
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

type AgentBundleResponse = {
  agent_id: string;
  principal: string;
  cert_fingerprint: string;
  files: {
    key_der_b64: string;
    cert_der_b64: string;
    ca_der_b64: string;
    server_der_b64: string;
    rotation_json: string;
  };
  mcp_config: Record<string, unknown>;
};

export function SelfServiceAgents({
  csrf,
  owner,
}: {
  csrf: string;
  owner: string;
}) {
  const qc = useQueryClient();
  const [name, setName] = useState("");
  const [quota, setQuota] = useState(2);
  const [network, setNetwork] = useState("none");
  const [snippetTab, setSnippetTab] = useState<"mcp" | "python" | "ts" | "cli">(
    "mcp",
  );
  const [copied, setCopied] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [mintingId, setMintingId] = useState<string | null>(null);
  const [bundle, setBundle] = useState<AgentBundleResponse | null>(null);
  const [bundleCopied, setBundleCopied] = useState(false);

  const policy = useQuery({
    queryKey: ["work-cloud", "policy"],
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
    if (!clean) {
      setFeedback("Enter an agent name first.");
      return;
    }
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
    if (res.ok) setName("");
    void qc.invalidateQueries({ queryKey: ["work-cloud", "agents"] });
  };

  const revokeAgent = async (id: string) => {
    const res = await workspaceCloudRequest(csrf, `agents/${id}`, {
      method: "DELETE",
    });
    if (res.ok && bundle?.agent_id === id) setBundle(null);
    setFeedback(res.ok ? `Revoked agent ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["work-cloud", "agents"] });
  };

  const triggerBundleDownload = (data: AgentBundleResponse) => {
    try {
      const blob = new Blob([JSON.stringify(data, null, 2)], {
        type: "application/json",
      });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `bitop-cells-${data.agent_id}-mcp-bundle.json`;
      document.body.appendChild(link);
      link.click();
      document.body.removeChild(link);
      URL.revokeObjectURL(url);
    } catch {
      // Inline display below remains available if browser blocks auto-download.
    }
  };

  const downloadBundle = async (id: string) => {
    setMintingId(id);
    setFeedback(null);
    try {
      const res = await workspaceCloudRequest<AgentBundleResponse>(
        csrf,
        `agents/${id}/bundle`,
        { method: "POST" },
      );
      if (!res.ok) {
        setBundle(null);
        setFeedback(res.error);
        return;
      }
      setBundle(res.data);
      triggerBundleDownload(res.data);
      setFeedback(
        `Minted credential bundle for ${res.data.principal} (SHA-256: ${res.data.cert_fingerprint.slice(0, 16)}…).`,
      );
      void qc.invalidateQueries({ queryKey: ["work-cloud", "agents"] });
    } finally {
      setMintingId(null);
    }
  };

  const copyBundleMcpConfig = async () => {
    if (!bundle) return;
    try {
      await navigator.clipboard.writeText(
        JSON.stringify(bundle.mcp_config, null, 2),
      );
      setBundleCopied(true);
      window.setTimeout(() => setBundleCopied(false), 1800);
    } catch {
      setBundleCopied(false);
    }
  };

  const samplePrincipal =
    name.trim() || agents.data?.items[0]?.id || "ci-pilot";
  const sampleDir = `$HOME/.config/bitop-cells/${samplePrincipal}`;

  const snippets: Record<"mcp" | "python" | "ts" | "cli", string> = {
    mcp: JSON.stringify(
      {
        mcpServers: {
          "cells-compute": {
            command: "cells-mcp",
            env: {
              CELLS_RUNNER_DIR: `~/.config/bitop-cells/${samplePrincipal}`,
              CELLS_RUNNER_PRINCIPAL: samplePrincipal,
              CELLS_API_ADDRESS: "127.0.0.1:7443",
            },
          },
        },
      },
      null,
      2,
    ),
    python: `from bitop_cells import Client, command_id, request_id\n\nclient = Client(\n    runner_dir="${sampleDir}",\n    principal="${samplePrincipal}",\n    api_address="127.0.0.1:7443",\n)\ncell = client.create_cell(image="ubuntu:24.04", size="nano", network="isolated", request_id=request_id())\nout = client.exec_cell(cell["cell_id"], cell["generation"], command_id("check"), ["uname", "-a"])`,
    ts: `import { Client, commandId, requestId } from "@bitop/cells";\n\nconst client = new Client({\n  runnerDir: "${sampleDir}",\n  principal: "${samplePrincipal}",\n  apiAddress: "127.0.0.1:7443",\n});\nconst cell = await client.createCell({ image: "ubuntu:24.04", size: "nano", network: "isolated", requestId: requestId() });\nconst out = await client.execCell(cell.cell_id, cell.generation, commandId("check"), ["uname", "-a"]);`,
    cli: `export CELLS_API_ADDRESS="127.0.0.1:7443"\ncells-ctl --json overview\ncells-ctl preview --image ubuntu:24.04 --class nano --network none`,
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

  const canCreateAgent = policy.data?.allow_self_service_agents === true;

  return (
    <section className="wk-card" aria-label="Self-service AI agents">
      <div className="wk-card-head">
        <h3>
          <Bot size={16} /> Self-Service AI Agents & Setup Snippets
        </h3>
      </div>
      {!policy.isPending && !policy.data && (
        <div className="wk-notice">
          Your account does not have a control-plane user record or assigned
          policy yet. Ask an administrator to create your user in Admin →
          Identity & Policies → Users to enable self-service agent creation.
        </div>
      )}
      {policy.data && !policy.data.allow_self_service_agents && (
        <div className="wk-notice">
          Self-service AI agent creation is disabled by your policy (
          {policy.data.name}).
        </div>
      )}
      {feedback && <div className="wk-notice">{feedback}</div>}
      <form className="wk-form" onSubmit={(e) => void createAgent(e)}>
        <div className="wk-field">
          <label htmlFor="wa-name">Agent Name</label>
          <input
            id="wa-name"
            value={name}
            placeholder="e.g. coding-agent"
            onChange={(e) => {
              setName(e.target.value);
              setFeedback(null);
            }}
            required
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wa-quota">Cell Quota</label>
          <input
            id="wa-quota"
            type="number"
            min={1}
            max={policy.data?.max_cells_per_owner ?? 16}
            value={quota}
            onChange={(e) => {
              setQuota(Number(e.target.value));
              setFeedback(null);
            }}
          />
        </div>
        <div className="wk-field">
          <label htmlFor="wa-net">Allowed Network</label>
          <select
            id="wa-net"
            value={network}
            onChange={(e) => {
              setNetwork(e.target.value);
              setFeedback(null);
            }}
          >
            <option value="none">none (offline)</option>
            <option value="project">project (private mesh)</option>
            <option value="internet">internet (HTTPS)</option>
          </select>
        </div>
        <button
          className="wk-btn primary"
          type="submit"
          disabled={!canCreateAgent}
        >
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
                    <div className="wk-bar">
                      <button
                        type="button"
                        className="wk-btn"
                        disabled={!a.enabled || mintingId === a.id}
                        onClick={() => void downloadBundle(a.id)}
                      >
                        <Download size={14} />
                        {mintingId === a.id
                          ? "Minting…"
                          : "Download MCP Bundle"}
                      </button>
                      <button
                        type="button"
                        className="wk-btn danger"
                        onClick={() => void revokeAgent(a.id)}
                      >
                        <Trash2 size={14} /> Revoke
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {bundle && (
        <div className="wk-card" aria-label="Minted MCP credential bundle">
          <div className="wk-card-head">
            <h3>
              Minted Bundle: <code>{bundle.principal}</code>
            </h3>
            <span className="wk-pill ok">
              SHA-256 {bundle.cert_fingerprint.slice(0, 16)}…
            </span>
          </div>
          <p className="wk-meta">
            Save the downloaded bundle files (<code>key.der</code>,{" "}
            <code>cert.der</code>, <code>ca.der</code>, <code>server.der</code>,{" "}
            <code>rotation.json</code>) to{" "}
            <code>~/.config/bitop-cells/{bundle.agent_id}</code> with{" "}
            <code>chmod 600 key.der</code>, then configure{" "}
            <code>cells-mcp</code> below. Minting again rotates the certificate
            and immediately invalidates this one.
          </p>
          <pre className="wk-code">
            {JSON.stringify(bundle.mcp_config, null, 2)}
          </pre>
          <div className="wk-bar">
            <button
              type="button"
              className="wk-btn"
              onClick={() => triggerBundleDownload(bundle)}
            >
              <Download size={14} /> Save Bundle JSON Again
            </button>
            <button
              type="button"
              className="wk-btn"
              onClick={() => void copyBundleMcpConfig()}
            >
              {bundleCopied ? <Check size={14} /> : <Copy size={14} />}
              {bundleCopied ? "Copied MCP config" : "Copy MCP config"}
            </button>
            <button
              type="button"
              className="wk-btn"
              onClick={() => setBundle(null)}
            >
              Dismiss
            </button>
          </div>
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
