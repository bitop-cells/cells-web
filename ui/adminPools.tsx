/**
 * Admin Compute Pools CRUD console (RC92).
 * Manages control-plane compute pool definitions (isolation classes, GPU flags,
 * vCPU/RAM overcommit ratios, protected headroom) via /api/admin/cloud/pools.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Layers3, Pencil, Plus, RefreshCw, Trash2 } from "lucide-react";
import { adminCloudRequest } from "./session";
import "./cloudAdmin.css";

type PoolSpecRow = {
  id: string;
  name: string;
  region: string;
  zone: string;
  isolations: string[];
  gpu_enabled: boolean;
  cpu_overcommit_bps: number;
  memory_overcommit_bps: number;
  protected_vcpu: number;
  protected_memory_mib: number;
  protected_disk_gib: number;
  accepting: boolean;
  updated_at?: number;
};

export function AdminPoolsConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [feedback, setFeedback] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);

  // Empty placeholders by default — never pre-fill live record IDs!
  const [poolId, setPoolId] = useState("");
  const [name, setName] = useState("");
  const [region, setRegion] = useState("");
  const [zone, setZone] = useState("");
  const [allowMicrovm, setAllowMicrovm] = useState(true);
  const [allowContainer, setAllowContainer] = useState(true);
  const [gpuEnabled, setGpuEnabled] = useState(false);
  const [cpuOvercommitBps, setCpuOvercommitBps] = useState(15000);
  const [memOvercommitBps, setMemOvercommitBps] = useState(10000);
  const [protectedVcpu, setProtectedVcpu] = useState(2);
  const [protectedMemMib, setProtectedMemMib] = useState(2048);
  const [protectedDiskGib, setProtectedDiskGib] = useState(16);
  const [accepting, setAccepting] = useState(true);

  const pools = useQuery({
    queryKey: ["admin-cloud", "pools"],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await adminCloudRequest<{ pools?: PoolSpecRow[] }>("pools", {
        signal,
      });
      if (!res.ok)
        return { items: [] as PoolSpecRow[], unavailable: res.error };
      return {
        items: Array.isArray(res.data?.pools) ? res.data.pools : [],
        unavailable: null as string | null,
      };
    },
  });

  const resetForm = () => {
    setEditingId(null);
    setPoolId("");
    setName("");
    setRegion("");
    setZone("");
    setAllowMicrovm(true);
    setAllowContainer(true);
    setGpuEnabled(false);
    setCpuOvercommitBps(15000);
    setMemOvercommitBps(10000);
    setProtectedVcpu(2);
    setProtectedMemMib(2048);
    setProtectedDiskGib(16);
    setAccepting(true);
  };

  const beginEdit = (p: PoolSpecRow) => {
    setEditingId(p.id);
    setPoolId(p.id);
    setName(p.name);
    setRegion(p.region);
    setZone(p.zone);
    setAllowMicrovm(p.isolations.includes("microvm"));
    setAllowContainer(p.isolations.includes("container"));
    setGpuEnabled(p.gpu_enabled);
    setCpuOvercommitBps(p.cpu_overcommit_bps);
    setMemOvercommitBps(p.memory_overcommit_bps);
    setProtectedVcpu(p.protected_vcpu);
    setProtectedMemMib(p.protected_memory_mib);
    setProtectedDiskGib(p.protected_disk_gib);
    setAccepting(p.accepting);
    setFeedback(null);
  };

  const savePool = async (e: React.FormEvent) => {
    e.preventDefault();
    const id = poolId.trim().toLowerCase();
    if (!id) {
      setFeedback("Enter a compute pool ID before saving.");
      return;
    }
    const isolations: string[] = [];
    if (allowMicrovm) isolations.push("microvm");
    if (allowContainer) isolations.push("container");
    if (isolations.length === 0) {
      setFeedback(
        "Select at least one isolation class (microvm or container).",
      );
      return;
    }
    const existingIds = (pools.data?.items ?? []).map((p) => p.id);
    if (editingId !== id && existingIds.includes(id)) {
      if (
        !window.confirm(
          `A compute pool with ID "${id}" already exists. Overwrite it?`,
        )
      ) {
        setFeedback(`Cancelled overwriting existing compute pool "${id}".`);
        return;
      }
    }
    const res = await adminCloudRequest("pools", {
      method: "POST",
      body: {
        id,
        name: name.trim(),
        region: region.trim().toLowerCase(),
        zone: zone.trim().toLowerCase(),
        isolations,
        gpu_enabled: gpuEnabled,
        cpu_overcommit_bps: Number(cpuOvercommitBps),
        memory_overcommit_bps: Number(memOvercommitBps),
        protected_vcpu: Number(protectedVcpu),
        protected_memory_mib: Number(protectedMemMib),
        protected_disk_gib: Number(protectedDiskGib),
        accepting,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setFeedback(res.ok ? `Saved compute pool ${id}` : res.error);
    if (res.ok) resetForm();
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "pools"] });
  };

  const deletePool = async (id: string) => {
    if (!window.confirm(`Delete compute pool definition "${id}"?`)) return;
    const res = await adminCloudRequest(`pools/${id}`, { method: "DELETE" });
    setFeedback(res.ok ? `Deleted compute pool ${id}` : res.error);
    if (res.ok && editingId === id) resetForm();
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "pools"] });
  };

  const rows = pools.data?.items ?? [];

  return (
    <section className="cp-stack" aria-label="Control-plane compute pools">
      <h2 className="section">
        <Layers3 /> Managed Compute Pools ({rows.length})
      </h2>
      {pools.data?.unavailable && (
        <div className="cp-banner" role="status">
          <span>{pools.data.unavailable}</span>
          <button
            type="button"
            className="cp-btn-sm"
            onClick={() => void pools.refetch()}
          >
            <RefreshCw />
            Retry
          </button>
        </div>
      )}
      {feedback && (
        <div className="cp-banner" role="status">
          <span>{feedback}</span>
        </div>
      )}
      {canMutate && (
        <form
          className="cp-form"
          aria-label={
            editingId ? `Edit pool ${editingId}` : "Create compute pool"
          }
          onSubmit={(e) => void savePool(e)}
        >
          <div className="cp-field">
            <label htmlFor="pool-id">Pool ID</label>
            <input
              id="pool-id"
              value={poolId}
              placeholder="e.g. us-east-main"
              readOnly={editingId !== null}
              onChange={(e) => setPoolId(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-name">Display Name</label>
            <input
              id="pool-name"
              value={name}
              placeholder="e.g. US East Main"
              onChange={(e) => setName(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-region">Region</label>
            <input
              id="pool-region"
              value={region}
              placeholder="e.g. us-east"
              onChange={(e) => setRegion(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-zone">Zone</label>
            <input
              id="pool-zone"
              value={zone}
              placeholder="e.g. az1"
              onChange={(e) => setZone(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-cpu-oc">
              CPU Overcommit ({(cpuOvercommitBps / 10000).toFixed(2)}x)
            </label>
            <input
              id="pool-cpu-oc"
              type="number"
              min={10000}
              max={40000}
              step={500}
              value={cpuOvercommitBps}
              onChange={(e) => setCpuOvercommitBps(Number(e.target.value))}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-mem-oc">
              Memory Overcommit ({(memOvercommitBps / 10000).toFixed(2)}x)
            </label>
            <input
              id="pool-mem-oc"
              type="number"
              min={10000}
              max={20000}
              step={500}
              value={memOvercommitBps}
              onChange={(e) => setMemOvercommitBps(Number(e.target.value))}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-prot-vcpu">Protected vCPU</label>
            <input
              id="pool-prot-vcpu"
              type="number"
              min={0}
              max={256}
              value={protectedVcpu}
              onChange={(e) => setProtectedVcpu(Number(e.target.value))}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-prot-mem">Protected RAM (MiB)</label>
            <input
              id="pool-prot-mem"
              type="number"
              min={0}
              max={1048576}
              step={256}
              value={protectedMemMib}
              onChange={(e) => setProtectedMemMib(Number(e.target.value))}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="pool-prot-disk">Protected Disk (GiB)</label>
            <input
              id="pool-prot-disk"
              type="number"
              min={0}
              max={65536}
              value={protectedDiskGib}
              onChange={(e) => setProtectedDiskGib(Number(e.target.value))}
            />
          </div>
          <div className="cp-field">
            <label>Isolations &amp; Flags</label>
            <div className="inline">
              <label>
                <input
                  type="checkbox"
                  checked={allowMicrovm}
                  onChange={(e) => setAllowMicrovm(e.target.checked)}
                />{" "}
                microvm
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={allowContainer}
                  onChange={(e) => setAllowContainer(e.target.checked)}
                />{" "}
                container
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={gpuEnabled}
                  onChange={(e) => setGpuEnabled(e.target.checked)}
                />{" "}
                GPU
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={accepting}
                  onChange={(e) => setAccepting(e.target.checked)}
                />{" "}
                Accepting
              </label>
            </div>
          </div>
          <div className="inline">
            <button className="primary" type="submit">
              <Plus /> {editingId ? "Update Pool" : "Save Pool"}
            </button>
            {editingId && (
              <button type="button" onClick={resetForm}>
                Cancel edit
              </button>
            )}
          </div>
        </form>
      )}
      <div className="cp-table-wrap">
        <table className="cp-table" aria-label="Managed compute pools">
          <thead>
            <tr>
              <th>Pool</th>
              <th>Location</th>
              <th>Isolations</th>
              <th>Overcommit</th>
              <th>Headroom</th>
              <th>Status</th>
              {canMutate && <th>Actions</th>}
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td colSpan={canMutate ? 7 : 6} className="cp-meta">
                  No control-plane compute pools configured yet.
                </td>
              </tr>
            ) : (
              rows.map((p) => (
                <tr key={p.id}>
                  <td>
                    <strong>{p.name}</strong>{" "}
                    <span className="cp-meta mono">{p.id}</span>
                  </td>
                  <td className="mono">
                    {p.region} / {p.zone}
                  </td>
                  <td>
                    {p.isolations.map((iso) => (
                      <span key={iso} className="cp-badge accent">
                        {iso}
                      </span>
                    ))}{" "}
                    {p.gpu_enabled && <span className="cp-badge ok">GPU</span>}
                  </td>
                  <td className="mono">
                    CPU {(p.cpu_overcommit_bps / 10000).toFixed(2)}x · RAM{" "}
                    {(p.memory_overcommit_bps / 10000).toFixed(2)}x
                  </td>
                  <td className="mono">
                    {p.protected_vcpu} vCPU · {p.protected_memory_mib} MiB ·{" "}
                    {p.protected_disk_gib} GiB
                  </td>
                  <td>
                    <span className={`cp-badge ${p.accepting ? "ok" : "warn"}`}>
                      {p.accepting ? "Accepting" : "Paused"}
                    </span>
                  </td>
                  {canMutate && (
                    <td>
                      <div className="inline">
                        <button
                          type="button"
                          className="cp-btn-sm"
                          onClick={() => beginEdit(p)}
                        >
                          <Pencil /> Edit
                        </button>
                        <button
                          type="button"
                          className="cp-btn-sm"
                          onClick={() => void deletePool(p.id)}
                        >
                          <Trash2 /> Delete
                        </button>
                      </div>
                    </td>
                  )}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
