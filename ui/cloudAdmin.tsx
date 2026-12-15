/**
 * Cloud Platform Admin Console views (Stage 09: RC66-RC69).
 * Covers Alerts, Storage, Networking, Catalog, Identity & Policies, Pools, and Host Approvals.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Archive,
  CheckCircle2,
  Database,
  Globe,
  HardDrive,
  Layers,
  Network,
  Plus,
  RefreshCw,
  Shield,
  Trash2,
  Users,
  Waypoints,
} from "lucide-react";
import { adminCloudRequest } from "./session";
import "./cloudAdmin.css";

function useCloudList<T>(key: string, path: string, field: string) {
  return useQuery({
    queryKey: ["admin-cloud", key],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await adminCloudRequest<Record<string, unknown>>(path, {
        signal,
      });
      if (!res.ok)
        return { items: [] as T[], unavailable: res.error, status: res.status };
      const raw = res.data?.[field];
      const items = Array.isArray(raw) ? (raw as T[]) : [];
      return { items, unavailable: null as string | null, status: res.status };
    },
  });
}

function Notice({
  message,
  onRefresh,
}: {
  message: string | null;
  onRefresh?: () => void;
}) {
  if (!message) return null;
  return (
    <div className="cp-banner" role="status">
      <span>{message}</span>
      {onRefresh && (
        <button className="cp-btn-sm" onClick={onRefresh}>
          <RefreshCw />
          Retry
        </button>
      )}
    </div>
  );
}

/* =========================== ALERTS CONSOLE (RC66) =========================== */

type AlertRow = {
  fingerprint: string;
  category: string;
  severity: string;
  state: string;
  host: string;
  summary: string;
  first_seen_at?: number;
};

type AlertRuleRow = {
  id: string;
  category: string;
  warn_percent: number;
  critical_percent: number;
  enabled: boolean;
};

export function AlertsConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"active" | "history" | "rules">("active");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [ruleId, setRuleId] = useState("cpu-pressure");
  const [ruleCategory, setRuleCategory] = useState("capacity_pressure");
  const [warnPct, setWarnPct] = useState(80);
  const [critPct, setCritPct] = useState(95);

  const active = useCloudList<AlertRow>("alerts-active", "alerts", "alerts");
  const history = useCloudList<AlertRow>(
    "alerts-history",
    "alerts/history",
    "alerts",
  );
  const rules = useCloudList<AlertRuleRow>(
    "alerts-rules",
    "alerts/rules",
    "rules",
  );

  const ackAlert = async (fingerprint: string) => {
    const key = Array.from(crypto.getRandomValues(new Uint8Array(16)))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    const res = await adminCloudRequest("alerts/ack", {
      method: "POST",
      body: { fingerprint, note: "Acknowledged from Cloud Admin Console" },
    });
    setFeedback(
      res.ok ? `Acknowledged ${fingerprint} (${key.slice(0, 8)})` : res.error,
    );
    void qc.invalidateQueries({ queryKey: ["admin-cloud"] });
  };

  const saveRule = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("alerts/rules", {
      method: "POST",
      body: {
        id: ruleId.trim(),
        category: ruleCategory,
        warn_percent: Number(warnPct),
        critical_percent: Number(critPct),
        enabled: true,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setFeedback(res.ok ? `Saved alert rule ${ruleId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "alerts-rules"] });
  };

  const rows =
    tab === "history"
      ? (history.data?.items ?? [])
      : (active.data?.items ?? []);

  return (
    <div className="cp-stack">
      <div className="cp-tabs" role="tablist" aria-label="Alert views">
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "active"}
          onClick={() => setTab("active")}
        >
          Active alerts ({active.data?.items.length ?? 0})
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "history"}
          onClick={() => setTab("history")}
        >
          History
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "rules"}
          onClick={() => setTab("rules")}
        >
          Thresholds & Rules ({rules.data?.items.length ?? 0})
        </button>
      </div>
      {feedback && <Notice message={feedback} />}
      {tab !== "rules" ? (
        <>
          <Notice
            message={
              tab === "active"
                ? (active.data?.unavailable ?? null)
                : (history.data?.unavailable ?? null)
            }
            onRefresh={() => void active.refetch()}
          />
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Operator alerts">
              <thead>
                <tr>
                  <th>Severity</th>
                  <th>State</th>
                  <th>Category</th>
                  <th>Host</th>
                  <th>Summary</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {rows.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No alerts in this view.
                    </td>
                  </tr>
                ) : (
                  rows.map((a) => (
                    <tr key={a.fingerprint}>
                      <td>
                        <span
                          className={`cp-badge ${a.severity === "critical" ? "warn" : "accent"}`}
                        >
                          <AlertTriangle />
                          {a.severity}
                        </span>
                      </td>
                      <td>
                        <span
                          className={`cp-badge ${a.state === "resolved" ? "ok" : ""}`}
                        >
                          {a.state}
                        </span>
                      </td>
                      <td className="mono">{a.category}</td>
                      <td className="mono">{a.host}</td>
                      <td>{a.summary}</td>
                      <td>
                        {canMutate && a.state === "firing" ? (
                          <button
                            className="cp-btn-sm"
                            onClick={() => void ackAlert(a.fingerprint)}
                          >
                            Acknowledge
                          </button>
                        ) : (
                          <span className="cp-meta">—</span>
                        )}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <>
          <Notice
            message={rules.data?.unavailable ?? null}
            onRefresh={() => void rules.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveRule(e)}>
              <div className="cp-field">
                <label htmlFor="rule-id">Rule ID</label>
                <input
                  id="rule-id"
                  value={ruleId}
                  onChange={(e) => setRuleId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="rule-cat">Category</label>
                <select
                  id="rule-cat"
                  value={ruleCategory}
                  onChange={(e) => setRuleCategory(e.target.value)}
                >
                  <option value="capacity_pressure">capacity_pressure</option>
                  <option value="host_unavailable">host_unavailable</option>
                  <option value="stuck_deletion">stuck_deletion</option>
                  <option value="operation_failures">operation_failures</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="rule-warn">Warning %</label>
                <input
                  id="rule-warn"
                  type="number"
                  min={1}
                  max={99}
                  value={warnPct}
                  onChange={(e) => setWarnPct(Number(e.target.value))}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="rule-crit">Critical %</label>
                <input
                  id="rule-crit"
                  type="number"
                  min={2}
                  max={100}
                  value={critPct}
                  onChange={(e) => setCritPct(Number(e.target.value))}
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Rule
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Alert threshold rules">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Category</th>
                  <th>Warning</th>
                  <th>Critical</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {(rules.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={5} className="cp-meta">
                      No custom alert threshold rules configured yet.
                    </td>
                  </tr>
                ) : (
                  (rules.data?.items ?? []).map((r) => (
                    <tr key={r.id}>
                      <td className="mono">{r.id}</td>
                      <td className="mono">{r.category}</td>
                      <td>{r.warn_percent}%</td>
                      <td>{r.critical_percent}%</td>
                      <td>
                        <span className={`cp-badge ${r.enabled ? "ok" : ""}`}>
                          {r.enabled ? "Enabled" : "Disabled"}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  );
}

/* =========================== STORAGE CONSOLE (RC67) =========================== */

type StoragePoolRow = {
  id: string;
  name: string;
  region: string;
  zone: string;
  backend: string;
  total_gib: number;
  used_gib: number;
  reserved_gib: number;
  status: string;
};

type VolumeRow = {
  id: string;
  name: string;
  pool_id: string;
  owner: string;
  size_gib: number;
  state: string;
  attached_cell_id?: string | null;
};

type SnapshotRow = {
  id: string;
  name: string;
  pool_id: string;
  owner: string;
  size_gib: number;
  state: string;
};

type CacheRow = {
  id: string;
  name: string;
  ecosystem: string;
  owner: string;
  size_mib: number;
  hit_count: number;
};

type OrphanRow = {
  id: string;
  host: string;
  pool_id: string;
  path: string;
  size_mib: number;
  reason: string;
  reclaimed_at?: number | null;
};

export function StorageConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<
    "volumes" | "snapshots" | "caches" | "pools" | "orphans"
  >("volumes");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [poolId, setPoolId] = useState("local-nvme-01");
  const [poolName, setPoolName] = useState("Local NVMe Pool");
  const [poolRegion, setPoolRegion] = useState("homelab");
  const [poolZone, setPoolZone] = useState("lan");
  const [poolBackend, setPoolBackend] = useState("local-ext4");
  const [poolTotal, setPoolTotal] = useState(512);

  const pools = useCloudList<StoragePoolRow>(
    "storage-pools",
    "storage/pools",
    "pools",
  );
  const volumes = useCloudList<VolumeRow>(
    "storage-volumes",
    "storage/volumes",
    "volumes",
  );
  const snapshots = useCloudList<SnapshotRow>(
    "storage-snapshots",
    "storage/snapshots",
    "snapshots",
  );
  const caches = useCloudList<CacheRow>(
    "storage-caches",
    "storage/caches",
    "caches",
  );
  const orphans = useCloudList<OrphanRow>(
    "storage-orphans",
    "storage/orphans",
    "orphans",
  );

  const savePool = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("storage/pools", {
      method: "POST",
      body: {
        id: poolId.trim(),
        name: poolName.trim(),
        region: poolRegion.trim(),
        zone: poolZone.trim(),
        backend: poolBackend,
        total_gib: Number(poolTotal),
        used_gib: 0,
        reserved_gib: 0,
        status: "healthy",
      },
    });
    setFeedback(res.ok ? `Saved storage pool ${poolId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "storage-pools"] });
  };

  const deleteItem = async (
    kind: "volumes" | "snapshots" | "caches",
    id: string,
  ) => {
    const res = await adminCloudRequest(`storage/${kind}/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", `storage-${kind}`] });
  };

  const reclaimOrphan = async (id: string) => {
    const res = await adminCloudRequest(`storage/orphans/${id}/reclaim`, {
      method: "POST",
      body: {},
    });
    setFeedback(res.ok ? `Reclaimed orphaned disk ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "storage-orphans"] });
  };

  return (
    <div className="cp-stack">
      <div className="cp-grid">
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Storage pools</h3>
            <Database />
          </div>
          <strong>{pools.data?.items.length ?? 0}</strong>
          <span className="cp-meta">
            Local ext4, ZFS, and S3 object backends
          </span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Persistent volumes</h3>
            <HardDrive />
          </div>
          <strong>{volumes.data?.items.length ?? 0}</strong>
          <span className="cp-meta">Tenant-owned durable volumes</span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Snapshots & caches</h3>
            <Archive />
          </div>
          <strong>
            {(snapshots.data?.items.length ?? 0) +
              (caches.data?.items.length ?? 0)}
          </strong>
          <span className="cp-meta">
            {snapshots.data?.items.length ?? 0} snapshots ·{" "}
            {caches.data?.items.length ?? 0} caches
          </span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Orphaned disks</h3>
            <AlertTriangle />
          </div>
          <strong>
            {(orphans.data?.items ?? []).filter((o) => !o.reclaimed_at).length}
          </strong>
          <span className="cp-meta">Pending operator reclamation</span>
        </div>
      </div>

      <div className="cp-tabs" role="tablist" aria-label="Storage sections">
        {(
          [
            ["volumes", "Volumes"],
            ["snapshots", "Snapshots"],
            ["caches", "Dependency Caches"],
            ["pools", "Storage Pools"],
            ["orphans", "Orphan Reclamation"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            className="cp-tab"
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      {feedback && <Notice message={feedback} />}

      {tab === "volumes" && (
        <>
          <Notice
            message={volumes.data?.unavailable ?? null}
            onRefresh={() => void volumes.refetch()}
          />
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Persistent volumes">
              <thead>
                <tr>
                  <th>Volume</th>
                  <th>Pool</th>
                  <th>Owner</th>
                  <th>Size</th>
                  <th>State</th>
                  <th>Attached Cell</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(volumes.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={7} className="cp-meta">
                      No persistent volumes registered.
                    </td>
                  </tr>
                ) : (
                  (volumes.data?.items ?? []).map((v) => (
                    <tr key={v.id}>
                      <td>
                        <strong>{v.name}</strong>{" "}
                        <span className="cp-meta mono">{v.id}</span>
                      </td>
                      <td className="mono">{v.pool_id}</td>
                      <td className="mono">{v.owner}</td>
                      <td>{v.size_gib} GiB</td>
                      <td>
                        <span
                          className={`cp-badge ${v.state === "attached" ? "accent" : "ok"}`}
                        >
                          {v.state}
                        </span>
                      </td>
                      <td className="mono">{v.attached_cell_id ?? "—"}</td>
                      <td>
                        {canMutate && v.state !== "attached" ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteItem("volumes", v.id)}
                          >
                            <Trash2 />
                            Delete
                          </button>
                        ) : (
                          <span className="cp-meta">—</span>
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
        <>
          <Notice
            message={snapshots.data?.unavailable ?? null}
            onRefresh={() => void snapshots.refetch()}
          />
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Snapshots">
              <thead>
                <tr>
                  <th>Snapshot</th>
                  <th>Pool</th>
                  <th>Owner</th>
                  <th>Size</th>
                  <th>State</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(snapshots.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No snapshots stored yet.
                    </td>
                  </tr>
                ) : (
                  (snapshots.data?.items ?? []).map((s) => (
                    <tr key={s.id}>
                      <td>
                        <strong>{s.name}</strong>{" "}
                        <span className="cp-meta mono">{s.id}</span>
                      </td>
                      <td className="mono">{s.pool_id}</td>
                      <td className="mono">{s.owner}</td>
                      <td>{s.size_gib} GiB</td>
                      <td>
                        <span className="cp-badge ok">{s.state}</span>
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteItem("snapshots", s.id)}
                          >
                            <Trash2 />
                            Delete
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

      {tab === "caches" && (
        <>
          <Notice
            message={caches.data?.unavailable ?? null}
            onRefresh={() => void caches.refetch()}
          />
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Dependency caches">
              <thead>
                <tr>
                  <th>Cache</th>
                  <th>Ecosystem</th>
                  <th>Owner</th>
                  <th>Size</th>
                  <th>Hits</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(caches.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No dependency caches recorded yet.
                    </td>
                  </tr>
                ) : (
                  (caches.data?.items ?? []).map((c) => (
                    <tr key={c.id}>
                      <td>
                        <strong>{c.name}</strong>{" "}
                        <span className="cp-meta mono">{c.id}</span>
                      </td>
                      <td>
                        <span className="cp-badge accent">{c.ecosystem}</span>
                      </td>
                      <td className="mono">{c.owner}</td>
                      <td>{c.size_mib} MiB</td>
                      <td>{c.hit_count}</td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteItem("caches", c.id)}
                          >
                            <Trash2 />
                            Purge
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

      {tab === "pools" && (
        <>
          <Notice
            message={pools.data?.unavailable ?? null}
            onRefresh={() => void pools.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void savePool(e)}>
              <div className="cp-field">
                <label htmlFor="sp-id">Pool ID</label>
                <input
                  id="sp-id"
                  value={poolId}
                  onChange={(e) => setPoolId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="sp-name">Name</label>
                <input
                  id="sp-name"
                  value={poolName}
                  onChange={(e) => setPoolName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="sp-region">Region</label>
                <input
                  id="sp-region"
                  value={poolRegion}
                  onChange={(e) => setPoolRegion(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="sp-zone">Zone</label>
                <input
                  id="sp-zone"
                  value={poolZone}
                  onChange={(e) => setPoolZone(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="sp-backend">Backend</label>
                <select
                  id="sp-backend"
                  value={poolBackend}
                  onChange={(e) => setPoolBackend(e.target.value)}
                >
                  <option value="local-ext4">local-ext4</option>
                  <option value="zfs">zfs</option>
                  <option value="s3-object">s3-object</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="sp-total">Total GiB</label>
                <input
                  id="sp-total"
                  type="number"
                  min={1}
                  value={poolTotal}
                  onChange={(e) => setPoolTotal(Number(e.target.value))}
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Pool
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Storage pools">
              <thead>
                <tr>
                  <th>Pool</th>
                  <th>Site</th>
                  <th>Backend</th>
                  <th>Used / Total</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {(pools.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={5} className="cp-meta">
                      No storage pools configured yet.
                    </td>
                  </tr>
                ) : (
                  (pools.data?.items ?? []).map((p) => (
                    <tr key={p.id}>
                      <td>
                        <strong>{p.name}</strong>{" "}
                        <span className="cp-meta mono">{p.id}</span>
                      </td>
                      <td className="mono">
                        {p.region} / {p.zone}
                      </td>
                      <td className="mono">{p.backend}</td>
                      <td>
                        {p.used_gib} / {p.total_gib} GiB
                      </td>
                      <td>
                        <span
                          className={`cp-badge ${p.status === "healthy" ? "ok" : "warn"}`}
                        >
                          {p.status}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      {tab === "orphans" && (
        <>
          <Notice
            message={orphans.data?.unavailable ?? null}
            onRefresh={() => void orphans.refetch()}
          />
          <div className="cp-table-wrap">
            <table
              className="cp-table"
              aria-label="Orphaned and quarantined disks"
            >
              <thead>
                <tr>
                  <th>Host</th>
                  <th>Path</th>
                  <th>Reason</th>
                  <th>Size</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(orphans.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No orphaned or quarantined disks detected.
                    </td>
                  </tr>
                ) : (
                  (orphans.data?.items ?? []).map((o) => (
                    <tr key={o.id}>
                      <td className="mono">{o.host}</td>
                      <td className="mono">{o.path}</td>
                      <td>
                        <span className="cp-badge warn">{o.reason}</span>
                      </td>
                      <td>{o.size_mib} MiB</td>
                      <td>
                        <span
                          className={`cp-badge ${o.reclaimed_at ? "ok" : "warn"}`}
                        >
                          {o.reclaimed_at ? "Reclaimed" : "Quarantined"}
                        </span>
                      </td>
                      <td>
                        {canMutate && !o.reclaimed_at ? (
                          <button
                            className="cp-btn-sm"
                            onClick={() => void reclaimOrphan(o.id)}
                          >
                            Reclaim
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
    </div>
  );
}

/* =========================== NETWORKING CONSOLE (RC68) =========================== */

type EgressPolicyRow = {
  id: string;
  name: string;
  mode: string;
  allowed_domains: string[];
  allowed_cidrs: string[];
  allowed_ports: number[];
  block_private_cidrs: boolean;
};

type WgPeerRow = {
  host: string;
  region: string;
  zone: string;
  pool: string;
  mesh_ip: string;
  endpoint?: string | null;
  rtt_ms?: number | null;
  direct_routing_enabled: boolean;
  status: string;
};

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

type IngressRouteRow = {
  id: string;
  hostname: string;
  path_prefix: string;
  project_id: string;
  owner: string;
  target_service_id: string;
  target_port: number;
  tls_mode: string;
  auth_mode: string;
  enabled: boolean;
};

type LongServiceRow = {
  id: string;
  name: string;
  project_id: string;
  owner: string;
  runtime: string;
  restart_policy: string;
  desired_running: boolean;
  health: string;
  restart_count: number;
};

export function NetworkingConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<
    "meshes" | "ingress" | "services" | "egress" | "wireguard"
  >("meshes");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [egId, setEgId] = useState("dev-egress");
  const [egName, setEgName] = useState("Developer Allowlist");
  const [egMode, setEgMode] = useState("allowlist");
  const [egDomains, setEgDomains] = useState(
    "github.com, crates.io, registry.npmjs.org",
  );
  // WireGuard Mesh form + bootstrap/sync state
  const [wgSubnet, setWgSubnet] = useState("10.90.0");
  const [wgPort, setWgPort] = useState(51820);
  const [wgHost, setWgHost] = useState("bitop-coder-01-lan");
  const [wgRegion, setWgRegion] = useState("homelab");
  const [wgZone, setWgZone] = useState("lan");
  const [wgPool, setWgPool] = useState("coders");
  const [wgPubkey, setWgPubkey] = useState("");
  const [wgMeshIp, setWgMeshIp] = useState("10.90.0.1");
  const [wgEndpoint, setWgEndpoint] = useState("10.10.10.15:51820");
  const [wgDirect, setWgDirect] = useState(true);
  const [wgConfigView, setWgConfigView] = useState<{
    host: string;
    config: string;
  } | null>(null);
  const [wgBusy, setWgBusy] = useState(false);
  // Project Mesh form state
  const [meshId, setMeshId] = useState("homelab-mesh");
  const [meshName, setMeshName] = useState("Homelab Private Mesh");
  const [meshOwner, setMeshOwner] = useState("nick-work");
  // Ingress form state
  const [ingId, setIngId] = useState("app-route");
  const [ingHost, setIngHost] = useState("app.cells.bitop.dev");
  const [ingPath, setIngPath] = useState("/");
  const [ingSvcId, setIngSvcId] = useState("app-svc");
  const [ingPort, setIngPort] = useState(8080);
  const [ingOwner, setIngOwner] = useState("nick-work");
  const [ingTls, setIngTls] = useState("auto_acme");
  const [ingAuth, setIngAuth] = useState("portal_oidc");

  const meshes = useCloudList<MeshRow>(
    "net-meshes",
    "network/meshes",
    "meshes",
  );
  const ingress = useCloudList<IngressRouteRow>(
    "net-ingress",
    "ingress",
    "routes",
  );
  const longServices = useCloudList<LongServiceRow>(
    "net-services",
    "services",
    "services",
  );
  const egress = useCloudList<EgressPolicyRow>(
    "net-egress",
    "network/egress",
    "policies",
  );
  const peers = useCloudList<WgPeerRow>("net-wg", "network/wireguard", "peers");

  const saveEgress = async (e: React.FormEvent) => {
    e.preventDefault();
    const domains = egDomains
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const res = await adminCloudRequest("network/egress", {
      method: "POST",
      body: {
        id: egId.trim(),
        name: egName.trim(),
        description: "Managed from Admin Console",
        mode: egMode,
        allowed_domains: domains,
        allowed_cidrs: [],
        allowed_ports: [443],
        block_private_cidrs: true,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setFeedback(res.ok ? `Saved egress policy ${egId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-egress"] });
  };

  const deleteEgress = async (id: string) => {
    const res = await adminCloudRequest(`network/egress/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted egress policy ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-egress"] });
  };

  const bootstrapWireguard = async () => {
    setWgBusy(true);
    setFeedback(null);
    const res = await adminCloudRequest<Record<string, unknown>>(
      "network/wireguard/bootstrap",
      {
        method: "POST",
        body: {
          subnet_prefix: wgSubnet.trim(),
          listen_port: wgPort,
        },
      },
    );
    setWgBusy(false);
    if (res.ok) {
      const results = Array.isArray(res.data?.results)
        ? (res.data.results as Array<Record<string, unknown>>)
        : [];
      const applied = results.filter((r) => r.applied === true).length;
      const synced = results.filter((r) => r.synced === true).length;
      setFeedback(
        `WireGuard fleet mesh configured (${synced} synced, ${applied} live-applied on workers).`,
      );
    } else {
      setFeedback(res.error);
    }
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-wg"] });
  };

  const syncWireguard = async () => {
    setWgBusy(true);
    setFeedback(null);
    const res = await adminCloudRequest<Record<string, unknown>>(
      "network/wireguard/sync",
      { method: "POST" },
    );
    setWgBusy(false);
    if (res.ok) {
      const results = Array.isArray(res.data?.results)
        ? (res.data.results as Array<Record<string, unknown>>)
        : [];
      const applied = results.filter((r) => r.applied === true).length;
      setFeedback(
        `Synced WireGuard peers to ${results.length} hosts (${applied} live-applied).`,
      );
    } else {
      setFeedback(res.error);
    }
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-wg"] });
  };

  const saveWgPeer = async (e: React.FormEvent) => {
    e.preventDefault();
    const ip = wgMeshIp.trim();
    const cidr = ip.includes(":") ? `${ip}/128` : `${ip}/32`;
    const body: Record<string, unknown> = {
      host: wgHost.trim(),
      region: wgRegion.trim(),
      zone: wgZone.trim(),
      pool: wgPool.trim(),
      public_key: wgPubkey.trim(),
      mesh_ip: ip,
      allowed_ips: [cidr],
      direct_routing_enabled: wgDirect,
      status: "pending",
      updated_at: Math.floor(Date.now() / 1000),
    };
    if (wgEndpoint.trim()) {
      body.endpoint = wgEndpoint.trim();
    }
    const res = await adminCloudRequest("network/wireguard", {
      method: "POST",
      body,
    });
    setFeedback(res.ok ? `Saved WireGuard peer ${wgHost}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-wg"] });
  };

  const deleteWgPeer = async (host: string) => {
    const res = await adminCloudRequest(`network/wireguard/${host}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Removed WireGuard peer ${host}` : res.error);
    if (wgConfigView?.host === host) setWgConfigView(null);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-wg"] });
  };

  const viewWgConfig = async (host: string) => {
    const res = await adminCloudRequest<{ host: string; config: string }>(
      `network/wireguard/${host}/config`,
    );
    if (res.ok && res.data) {
      setWgConfigView({ host: res.data.host, config: res.data.config });
    } else if (!res.ok) {
      setFeedback(res.error);
    }
  };

  const saveMesh = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("network/meshes", {
      method: "POST",
      body: {
        project_id: meshId.trim(),
        name: meshName.trim(),
        owner: meshOwner.trim(),
        member_cells: [],
        rules: [],
        total_streams: 0,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setFeedback(res.ok ? `Saved project mesh ${meshId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-meshes"] });
  };

  const deleteMesh = async (projectId: string) => {
    const res = await adminCloudRequest(`network/meshes/${projectId}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted project mesh ${projectId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-meshes"] });
  };

  const saveIngress = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("ingress", {
      method: "POST",
      body: {
        id: ingId.trim(),
        hostname: ingHost.trim(),
        path_prefix: ingPath.trim() || "/",
        project_id: meshId.trim() || "homelab-mesh",
        owner: ingOwner.trim(),
        target_service_id: ingSvcId.trim(),
        target_port: ingPort,
        websocket: false,
        tls_mode: ingTls,
        auth_mode: ingAuth,
        allowed_teams: [],
        enabled: true,
        updated_at: Math.floor(Date.now() / 1000),
      },
    });
    setFeedback(res.ok ? `Saved ingress route ${ingHost}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-ingress"] });
  };

  const deleteIngress = async (id: string) => {
    const res = await adminCloudRequest(`ingress/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted ingress route ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "net-ingress"] });
  };

  return (
    <div className="cp-stack">
      <div className="cp-grid">
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Project meshes</h3>
            <Network />
          </div>
          <strong>{meshes.data?.items.length ?? 0}</strong>
          <span className="cp-meta">Private DNS & directed TCP overlays</span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Egress policies</h3>
            <Globe />
          </div>
          <strong>{egress.data?.items.length ?? 0}</strong>
          <span className="cp-meta">Deny-by-default domain/CIDR profiles</span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>WireGuard peers</h3>
            <Waypoints />
          </div>
          <strong>{peers.data?.items.length ?? 0}</strong>
          <span className="cp-meta">Encrypted multi-region L3 node mesh</span>
        </div>
      </div>

      <div className="cp-tabs" role="tablist" aria-label="Networking views">
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "meshes"}
          onClick={() => setTab("meshes")}
        >
          Project Meshes & Streams
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "ingress"}
          onClick={() => setTab("ingress")}
        >
          Gateway Ingress ({ingress.data?.items.length ?? 0})
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "services"}
          onClick={() => setTab("services")}
        >
          Long-Running Services ({longServices.data?.items.length ?? 0})
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "egress"}
          onClick={() => setTab("egress")}
        >
          Egress Policies
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "wireguard"}
          onClick={() => setTab("wireguard")}
        >
          WireGuard Mesh
        </button>
      </div>

      {feedback && <Notice message={feedback} />}

      {tab === "meshes" && (
        <>
          <Notice
            message={meshes.data?.unavailable ?? null}
            onRefresh={() => void meshes.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveMesh(e)}>
              <div className="cp-field">
                <label htmlFor="mesh-id">Project ID</label>
                <input
                  id="mesh-id"
                  value={meshId}
                  onChange={(e) => setMeshId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="mesh-name">Mesh Name</label>
                <input
                  id="mesh-name"
                  value={meshName}
                  onChange={(e) => setMeshName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="mesh-owner">Owner</label>
                <input
                  id="mesh-owner"
                  value={meshOwner}
                  onChange={(e) => setMeshOwner(e.target.value)}
                  required
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Create Mesh
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Project meshes">
              <thead>
                <tr>
                  <th>Project</th>
                  <th>Owner</th>
                  <th>Members</th>
                  <th>Rules</th>
                  <th>Active Streams</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(meshes.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No active project meshes reported.
                    </td>
                  </tr>
                ) : (
                  (meshes.data?.items ?? []).map((m) => (
                    <tr key={m.project_id}>
                      <td>
                        <strong>{m.name}</strong>{" "}
                        <span className="cp-meta mono">{m.project_id}</span>
                      </td>
                      <td className="mono">{m.owner}</td>
                      <td>{m.member_cells.length} Cells</td>
                      <td>{m.rules.length} directed rules</td>
                      <td>
                        <span className="cp-badge accent">
                          {m.total_streams} streams
                        </span>
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteMesh(m.project_id)}
                          >
                            <Trash2 />
                            Delete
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

      {tab === "egress" && (
        <>
          <Notice
            message={egress.data?.unavailable ?? null}
            onRefresh={() => void egress.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveEgress(e)}>
              <div className="cp-field">
                <label htmlFor="eg-id">Policy ID</label>
                <input
                  id="eg-id"
                  value={egId}
                  onChange={(e) => setEgId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="eg-name">Name</label>
                <input
                  id="eg-name"
                  value={egName}
                  onChange={(e) => setEgName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="eg-mode">Mode</label>
                <select
                  id="eg-mode"
                  value={egMode}
                  onChange={(e) => setEgMode(e.target.value)}
                >
                  <option value="deny_all">deny_all</option>
                  <option value="allowlist">allowlist</option>
                  <option value="proxy_only">proxy_only</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="eg-domains">
                  Allowed Domains (comma-separated)
                </label>
                <input
                  id="eg-domains"
                  value={egDomains}
                  onChange={(e) => setEgDomains(e.target.value)}
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Policy
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Egress policies">
              <thead>
                <tr>
                  <th>Policy</th>
                  <th>Mode</th>
                  <th>Allowed Domains</th>
                  <th>Private CIDRs</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(egress.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={5} className="cp-meta">
                      No egress policies configured yet.
                    </td>
                  </tr>
                ) : (
                  (egress.data?.items ?? []).map((p) => (
                    <tr key={p.id}>
                      <td>
                        <strong>{p.name}</strong>{" "}
                        <span className="cp-meta mono">{p.id}</span>
                      </td>
                      <td>
                        <span className="cp-badge accent">{p.mode}</span>
                      </td>
                      <td className="mono">
                        {p.allowed_domains.join(", ") || "None"}
                      </td>
                      <td>{p.block_private_cidrs ? "Blocked" : "Custom"}</td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteEgress(p.id)}
                          >
                            <Trash2 />
                            Delete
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

      {tab === "ingress" && (
        <>
          <Notice
            message={ingress.data?.unavailable ?? null}
            onRefresh={() => void ingress.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveIngress(e)}>
              <div className="cp-field">
                <label htmlFor="ing-id">Route ID</label>
                <input
                  id="ing-id"
                  value={ingId}
                  onChange={(e) => setIngId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-host">Hostname</label>
                <input
                  id="ing-host"
                  value={ingHost}
                  onChange={(e) => setIngHost(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-path">Path Prefix</label>
                <input
                  id="ing-path"
                  value={ingPath}
                  onChange={(e) => setIngPath(e.target.value)}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-svc">Target Service ID</label>
                <input
                  id="ing-svc"
                  value={ingSvcId}
                  onChange={(e) => setIngSvcId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-port">Port</label>
                <input
                  id="ing-port"
                  type="number"
                  min={1}
                  max={65535}
                  value={ingPort}
                  onChange={(e) => setIngPort(Number(e.target.value))}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-owner">Owner</label>
                <input
                  id="ing-owner"
                  value={ingOwner}
                  onChange={(e) => setIngOwner(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="ing-tls">TLS Mode</label>
                <select
                  id="ing-tls"
                  value={ingTls}
                  onChange={(e) => setIngTls(e.target.value)}
                >
                  <option value="auto_acme">auto_acme</option>
                  <option value="internal_ca">internal_ca</option>
                  <option value="passthrough">passthrough</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="ing-auth">Auth Mode</label>
                <select
                  id="ing-auth"
                  value={ingAuth}
                  onChange={(e) => setIngAuth(e.target.value)}
                >
                  <option value="portal_oidc">portal_oidc</option>
                  <option value="team_only">team_only</option>
                  <option value="mtls">mtls</option>
                  <option value="public">public</option>
                </select>
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Route
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Gateway ingress routes">
              <thead>
                <tr>
                  <th>Route</th>
                  <th>Target Service</th>
                  <th>Owner</th>
                  <th>TLS / Auth</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(ingress.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No gateway ingress routes configured yet.
                    </td>
                  </tr>
                ) : (
                  (ingress.data?.items ?? []).map((r) => (
                    <tr key={r.id}>
                      <td className="mono">
                        https://{r.hostname}
                        {r.path_prefix}
                      </td>
                      <td className="mono">
                        {r.target_service_id}:{r.target_port}
                      </td>
                      <td className="mono">{r.owner}</td>
                      <td>
                        <span className="cp-badge accent">{r.tls_mode}</span>{" "}
                        <span className="cp-badge">{r.auth_mode}</span>
                      </td>
                      <td>
                        <span className={`cp-badge ${r.enabled ? "ok" : ""}`}>
                          {r.enabled ? "Active" : "Disabled"}
                        </span>
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteIngress(r.id)}
                          >
                            <Trash2 />
                            Delete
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

      {tab === "services" && (
        <>
          <Notice
            message={longServices.data?.unavailable ?? null}
            onRefresh={() => void longServices.refetch()}
          />
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Long-running services">
              <thead>
                <tr>
                  <th>Service</th>
                  <th>Project / Owner</th>
                  <th>Runtime</th>
                  <th>Restart Policy</th>
                  <th>Health</th>
                </tr>
              </thead>
              <tbody>
                {(longServices.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={5} className="cp-meta">
                      No long-running services registered yet.
                    </td>
                  </tr>
                ) : (
                  (longServices.data?.items ?? []).map((s) => (
                    <tr key={s.id}>
                      <td>
                        <strong>{s.name}</strong>{" "}
                        <span className="cp-meta mono">{s.id}</span>
                      </td>
                      <td className="mono">
                        {s.project_id} · {s.owner}
                      </td>
                      <td>
                        <span className="cp-badge accent">{s.runtime}</span>
                      </td>
                      <td className="mono">
                        {s.restart_policy} ({s.restart_count} restarts)
                      </td>
                      <td>
                        <span
                          className={`cp-badge ${s.health === "healthy" ? "ok" : "warn"}`}
                        >
                          {s.health}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      {tab === "wireguard" && (
        <>
          <Notice
            message={peers.data?.unavailable ?? null}
            onRefresh={() => void peers.refetch()}
          />
          {canMutate && (
            <>
              <div className="cp-form">
                <div className="cp-field">
                  <label htmlFor="wg-subnet">Mesh Subnet Prefix</label>
                  <input
                    id="wg-subnet"
                    value={wgSubnet}
                    onChange={(e) => setWgSubnet(e.target.value)}
                    placeholder="10.90.0"
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-port">UDP Port</label>
                  <input
                    id="wg-port"
                    type="number"
                    min={1}
                    max={65535}
                    value={wgPort}
                    onChange={(e) => setWgPort(Number(e.target.value))}
                  />
                </div>
                <button
                  className="primary"
                  type="button"
                  disabled={wgBusy}
                  onClick={() => void bootstrapWireguard()}
                >
                  <Waypoints />
                  {wgBusy ? "Configuring…" : "Auto-Configure Fleet Mesh"}
                </button>
                <button
                  className="cp-btn-sm"
                  type="button"
                  disabled={wgBusy}
                  onClick={() => void syncWireguard()}
                >
                  <RefreshCw />
                  Sync Mesh to Workers
                </button>
              </div>
              <form className="cp-form" onSubmit={(e) => void saveWgPeer(e)}>
                <div className="cp-field">
                  <label htmlFor="wg-host">Host Alias</label>
                  <input
                    id="wg-host"
                    value={wgHost}
                    onChange={(e) => setWgHost(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-region">Region</label>
                  <input
                    id="wg-region"
                    value={wgRegion}
                    onChange={(e) => setWgRegion(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-zone">Zone</label>
                  <input
                    id="wg-zone"
                    value={wgZone}
                    onChange={(e) => setWgZone(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-pool">Pool</label>
                  <input
                    id="wg-pool"
                    value={wgPool}
                    onChange={(e) => setWgPool(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-ip">Mesh IP</label>
                  <input
                    id="wg-ip"
                    value={wgMeshIp}
                    onChange={(e) => setWgMeshIp(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-ep">Endpoint (optional)</label>
                  <input
                    id="wg-ep"
                    value={wgEndpoint}
                    onChange={(e) => setWgEndpoint(e.target.value)}
                    placeholder="10.10.10.15:51820"
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-pub">Curve25519 Public Key</label>
                  <input
                    id="wg-pub"
                    value={wgPubkey}
                    onChange={(e) => setWgPubkey(e.target.value)}
                    placeholder="44-char base64 key="
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="wg-direct">Routing</label>
                  <select
                    id="wg-direct"
                    value={wgDirect ? "direct" : "relay"}
                    onChange={(e) => setWgDirect(e.target.value === "direct")}
                  >
                    <option value="direct">Direct WireGuard</option>
                    <option value="relay">NAT / Relay Fallback</option>
                  </select>
                </div>
                <button className="primary" type="submit">
                  <Plus />
                  Save Peer
                </button>
              </form>
            </>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="WireGuard peers">
              <thead>
                <tr>
                  <th>Host</th>
                  <th>Region / Zone</th>
                  <th>Mesh IP</th>
                  <th>Endpoint</th>
                  <th>Direct Routing</th>
                  <th>RTT</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(peers.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={8} className="cp-meta">
                      No WireGuard mesh peers enrolled yet. Click Auto-Configure
                      Fleet Mesh or add a peer above.
                    </td>
                  </tr>
                ) : (
                  (peers.data?.items ?? []).map((p) => (
                    <tr key={p.host}>
                      <td className="mono">{p.host}</td>
                      <td className="mono">
                        {p.region} / {p.zone}
                      </td>
                      <td className="mono">{p.mesh_ip}</td>
                      <td className="mono">{p.endpoint ?? "NAT / Relay"}</td>
                      <td>
                        {p.direct_routing_enabled
                          ? "Direct WG"
                          : "Relay fallback"}
                      </td>
                      <td>{p.rtt_ms != null ? `${p.rtt_ms} ms` : "—"}</td>
                      <td>
                        <span
                          className={`cp-badge ${p.status === "healthy" ? "ok" : "warn"}`}
                        >
                          {p.status}
                        </span>
                      </td>
                      <td>
                        <button
                          className="cp-btn-sm"
                          onClick={() => void viewWgConfig(p.host)}
                        >
                          Config
                        </button>{" "}
                        {canMutate && (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() => void deleteWgPeer(p.host)}
                          >
                            <Trash2 />
                            Delete
                          </button>
                        )}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          {wgConfigView && (
            <div className="cp-card">
              <div className="cp-card-head">
                <h3>Rendered peer config for {wgConfigView.host}</h3>
                <button
                  className="cp-btn-sm"
                  onClick={() => setWgConfigView(null)}
                >
                  Close
                </button>
              </div>
              <pre className="mono" style={{ overflowX: "auto", margin: 0 }}>
                {wgConfigView.config || "# No other peers configured yet"}
              </pre>
            </div>
          )}
        </>
      )}
    </div>
  );
}

/* =========================== CATALOG CONSOLE (RC68) =========================== */

type ImageRow = {
  id: string;
  name: string;
  runtime: string;
  kind: string;
  arch: string;
  reference: string;
  digest: string;
  size_mib: number;
  visibility: string;
  enabled: boolean;
};

type TemplateRow = {
  id: string;
  name: string;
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
};

export function CatalogConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"images" | "templates">("images");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [imgId, setImgId] = useState("ubuntu-24-04-ct");
  const [imgName, setImgName] = useState("Ubuntu 24.04 Container");
  const [imgRuntime, setImgRuntime] = useState("container");
  const [imgArch, setImgArch] = useState("amd64");
  const [imgRef, setImgRef] = useState(
    "oci://ghcr.io/bitop-cells/ubuntu-24.04",
  );
  const [imgDigest, setImgDigest] = useState("sha256:" + "0".repeat(64));

  const images = useCloudList<ImageRow>("cat-images", "images", "images");
  const templates = useCloudList<TemplateRow>(
    "cat-templates",
    "templates",
    "templates",
  );

  const [tplId, setTplId] = useState("ubuntu-dev");
  const [tplName, setTplName] = useState("Ubuntu 24.04 Dev");
  const [tplImageId, setTplImageId] = useState("ubuntu-2404");
  const [tplRuntime, setTplRuntime] = useState("microvm");
  const [tplArch, setTplArch] = useState("amd64");

  const saveImage = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("images", {
      method: "POST",
      body: {
        id: imgId.trim(),
        name: imgName.trim(),
        runtime: imgRuntime,
        kind: "base",
        arch: imgArch,
        reference: imgRef.trim(),
        digest: imgDigest.trim(),
        size_mib: 512,
        default_vcpu: 2,
        default_memory_mib: 2048,
        default_disk_gib: 16,
        visibility: "global",
        enabled: true,
        description: "Registered from Admin Console",
      },
    });
    setFeedback(res.ok ? `Saved image ${imgId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "cat-images"] });
  };

  const saveTemplate = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("templates", {
      method: "POST",
      body: {
        id: tplId.trim(),
        name: tplName.trim(),
        description: "Global launch template from Admin Console",
        scope: "global",
        owner: "operator",
        image_id: tplImageId.trim(),
        runtime: tplRuntime,
        arch: tplArch,
        vcpu: 2,
        memory_mib: 2048,
        disk_gib: 16,
        network_profile: "none",
        volume_ids: [],
        lease_seconds: 1800,
        max_renewals: 4,
        idle_suspend_seconds: 900,
        env_keys: [],
      },
    });
    setFeedback(res.ok ? `Saved template ${tplId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "cat-templates"] });
  };

  const deleteCatalogItem = async (
    kind: "images" | "templates",
    id: string,
  ) => {
    const res = await adminCloudRequest(`${kind}/${id}`, { method: "DELETE" });
    setFeedback(res.ok ? `Deleted ${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", `cat-${kind}`] });
  };

  return (
    <div className="cp-stack">
      <div className="cp-tabs" role="tablist" aria-label="Catalog views">
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "images"}
          onClick={() => setTab("images")}
        >
          Base & Dev Images ({images.data?.items.length ?? 0})
        </button>
        <button
          className="cp-tab"
          role="tab"
          aria-selected={tab === "templates"}
          onClick={() => setTab("templates")}
        >
          Launch Templates ({templates.data?.items.length ?? 0})
        </button>
      </div>
      {feedback && <Notice message={feedback} />}

      {tab === "images" ? (
        <>
          <Notice
            message={images.data?.unavailable ?? null}
            onRefresh={() => void images.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveImage(e)}>
              <div className="cp-field">
                <label htmlFor="img-id">Image ID</label>
                <input
                  id="img-id"
                  value={imgId}
                  onChange={(e) => setImgId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="img-name">Display Name</label>
                <input
                  id="img-name"
                  value={imgName}
                  onChange={(e) => setImgName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="img-rt">Runtime</label>
                <select
                  id="img-rt"
                  value={imgRuntime}
                  onChange={(e) => setImgRuntime(e.target.value)}
                >
                  <option value="microvm">microvm</option>
                  <option value="container">container (containerd)</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="img-arch">Arch</label>
                <select
                  id="img-arch"
                  value={imgArch}
                  onChange={(e) => setImgArch(e.target.value)}
                >
                  <option value="amd64">amd64</option>
                  <option value="arm64">arm64</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="img-ref">Reference</label>
                <input
                  id="img-ref"
                  value={imgRef}
                  onChange={(e) => setImgRef(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="img-digest">Pinned SHA-256 Digest</label>
                <input
                  id="img-digest"
                  value={imgDigest}
                  onChange={(e) => setImgDigest(e.target.value)}
                  required
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Register Image
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Catalog images">
              <thead>
                <tr>
                  <th>Image</th>
                  <th>Runtime</th>
                  <th>Arch</th>
                  <th>Digest</th>
                  <th>Status</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(images.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No catalog images registered yet.
                    </td>
                  </tr>
                ) : (
                  (images.data?.items ?? []).map((img) => (
                    <tr key={img.id}>
                      <td>
                        <strong>{img.name}</strong>{" "}
                        <span className="cp-meta mono">{img.id}</span>
                      </td>
                      <td>
                        <span className="cp-badge accent">{img.runtime}</span>
                      </td>
                      <td className="mono">{img.arch}</td>
                      <td className="mono">{img.digest.slice(0, 19)}…</td>
                      <td>
                        <span
                          className={`cp-badge ${img.enabled ? "ok" : "warn"}`}
                        >
                          {img.enabled ? "Enabled" : "Disabled"}
                        </span>
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() =>
                              void deleteCatalogItem("images", img.id)
                            }
                          >
                            <Trash2 />
                            Delete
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
      ) : (
        <>
          <Notice
            message={templates.data?.unavailable ?? null}
            onRefresh={() => void templates.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveTemplate(e)}>
              <div className="cp-field">
                <label htmlFor="cat-tpl-id">Template ID</label>
                <input
                  id="cat-tpl-id"
                  value={tplId}
                  onChange={(e) => setTplId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="cat-tpl-name">Display Name</label>
                <input
                  id="cat-tpl-name"
                  value={tplName}
                  onChange={(e) => setTplName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="cat-tpl-img">Image ID</label>
                <input
                  id="cat-tpl-img"
                  value={tplImageId}
                  onChange={(e) => setTplImageId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="cat-tpl-rt">Runtime</label>
                <select
                  id="cat-tpl-rt"
                  value={tplRuntime}
                  onChange={(e) => setTplRuntime(e.target.value)}
                >
                  <option value="microvm">microvm</option>
                  <option value="container">container</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="cat-tpl-arch">Arch</label>
                <select
                  id="cat-tpl-arch"
                  value={tplArch}
                  onChange={(e) => setTplArch(e.target.value)}
                >
                  <option value="amd64">amd64</option>
                  <option value="arm64">arm64</option>
                </select>
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Template
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Launch templates">
              <thead>
                <tr>
                  <th>Template</th>
                  <th>Scope</th>
                  <th>Runtime / Arch</th>
                  <th>Resources</th>
                  <th>Network</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(templates.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No reusable launch templates configured yet.
                    </td>
                  </tr>
                ) : (
                  (templates.data?.items ?? []).map((t) => (
                    <tr key={t.id}>
                      <td>
                        <strong>{t.name}</strong>{" "}
                        <span className="cp-meta mono">{t.id}</span>
                      </td>
                      <td>
                        <span className="cp-badge">{t.scope}</span>
                      </td>
                      <td className="mono">
                        {t.runtime} / {t.arch}
                      </td>
                      <td className="mono">
                        {t.vcpu} vCPU · {t.memory_mib} MiB · {t.disk_gib} GiB
                      </td>
                      <td>
                        <span className="cp-badge accent">
                          {t.network_profile}
                        </span>
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() =>
                              void deleteCatalogItem("templates", t.id)
                            }
                          >
                            <Trash2 />
                            Delete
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
    </div>
  );
}

/* =========================== IDENTITY & POLICIES (RC69) =========================== */

type PolicyRow = {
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

type TeamRow = {
  id: string;
  name: string;
  max_cells: number;
  max_vcpu: number;
  max_memory_mib: number;
  max_storage_gib: number;
  default_policy_id?: string | null;
};
type UserRow = {
  id: string;
  email: string;
  display_name: string;
  role: string;
  max_agents: number;
  enabled: boolean;
  policy_id?: string | null;
};
type AgentRow = {
  id: string;
  name: string;
  owner_user_id: string;
  quota: number;
  allowed_network: string;
  enabled: boolean;
};
type BackupRow = {
  backup_id: string;
  target: string;
  state: string;
  operations_count: number;
  size_bytes: number;
  completed_at: number;
};

export function IdentityConsole({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [tab, setTab] = useState<
    "policies" | "teams" | "users" | "agents" | "backups"
  >("policies");
  const [feedback, setFeedback] = useState<string | null>(null);

  // Policy form
  const [polId, setPolId] = useState("dev-default");
  const [polName, setPolName] = useState("Default Developer Policy");
  const [polCells, setPolCells] = useState(4);
  const [polVcpu, setPolVcpu] = useState(4);
  const [polMem, setPolMem] = useState(8192);
  const [polLease, setPolLease] = useState(3600);
  const [polHuman, setPolHuman] = useState(true);
  const [polAgents, setPolAgents] = useState(true);
  const [teamId, setTeamId] = useState("engineering");
  const [teamName, setTeamName] = useState("Engineering");
  const [teamCells, setTeamCells] = useState(12);
  const [userId, setUserId] = useState("nick-work");
  const [userEmail, setUserEmail] = useState("nick@bitop.dev");
  const [userDisplay, setUserDisplay] = useState("Nick");
  const [userRole, setUserRole] = useState("member");
  const [userMaxAgents, setUserMaxAgents] = useState(4);

  const policies = useCloudList<PolicyRow>(
    "cp-policies",
    "policies",
    "policies",
  );
  const teams = useCloudList<TeamRow>("cp-teams", "teams", "teams");
  const users = useCloudList<UserRow>("cp-users", "users", "users");
  const agents = useCloudList<AgentRow>("cp-agents", "agents", "agents");
  const backups = useCloudList<BackupRow>("cp-backups", "backups", "backups");

  const savePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("policies", {
      method: "POST",
      body: {
        id: polId.trim(),
        name: polName.trim(),
        description: "Platform policy managed in Admin Console",
        allowed_isolations: ["microvm", "container"],
        allowed_networks: ["none", "project", "internet"],
        egress_policy_id: null,
        allowed_image_ids: [],
        max_cells_per_owner: Number(polCells),
        max_vcpu_per_cell: Number(polVcpu),
        max_memory_mib_per_cell: Number(polMem),
        max_disk_gib_per_cell: 64,
        max_lease_seconds: Number(polLease),
        max_renewals: 6,
        idle_suspend_seconds: 900,
        allow_human_direct_launch: polHuman,
        allow_self_service_agents: polAgents,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Saved policy ${polId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "cp-policies"] });
  };

  const deleteResource = async (kind: string, id: string) => {
    const res = await adminCloudRequest(`${kind}/${id}`, { method: "DELETE" });
    setFeedback(res.ok ? `Deleted ${kind}/${id}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", `cp-${kind}`] });
  };

  const saveTeam = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("teams", {
      method: "POST",
      body: {
        id: teamId.trim(),
        name: teamName.trim(),
        description: "Team managed from Admin Console",
        max_cells: Number(teamCells),
        max_vcpu: 16,
        max_memory_mib: 32768,
        max_storage_gib: 256,
        default_policy_id: polId.trim() || null,
        created_at: 0,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Saved team ${teamId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "cp-teams"] });
  };

  const saveUser = async (e: React.FormEvent) => {
    e.preventDefault();
    const res = await adminCloudRequest("users", {
      method: "POST",
      body: {
        id: userId.trim(),
        email: userEmail.trim(),
        display_name: userDisplay.trim(),
        role: userRole,
        team_ids: [],
        policy_id: polId.trim() || null,
        max_agents: Number(userMaxAgents),
        enabled: true,
        created_at: 0,
        updated_at: 0,
      },
    });
    setFeedback(res.ok ? `Saved user ${userId}` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "cp-users"] });
  };

  return (
    <div className="cp-stack">
      <div className="cp-grid">
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Policies</h3>
            <Shield />
          </div>
          <strong>{policies.data?.items.length ?? 0}</strong>
          <span className="cp-meta">
            Isolation, lease, egress & quota rules
          </span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Teams</h3>
            <Layers />
          </div>
          <strong>{teams.data?.items.length ?? 0}</strong>
          <span className="cp-meta">
            Shared team budgets & default policies
          </span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Users & Agents</h3>
            <Users />
          </div>
          <strong>
            {users.data?.items.length ?? 0} / {agents.data?.items.length ?? 0}
          </strong>
          <span className="cp-meta">Humans and mTLS-pinned AI runners</span>
        </div>
        <div className="cp-card">
          <div className="cp-card-head">
            <h3>Verified Backups</h3>
            <CheckCircle2 />
          </div>
          <strong>
            {
              (backups.data?.items ?? []).filter((b) => b.state === "verified")
                .length
            }
          </strong>
          <span className="cp-meta">Encrypted offsite restore drills</span>
        </div>
      </div>

      <div
        className="cp-tabs"
        role="tablist"
        aria-label="Identity and policy views"
      >
        {(
          [
            ["policies", "Policies"],
            ["teams", "Teams & Budgets"],
            ["users", "Users"],
            ["agents", "AI Agents"],
            ["backups", "Backups & Recovery"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            className="cp-tab"
            role="tab"
            aria-selected={tab === id}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
      </div>

      {feedback && <Notice message={feedback} />}

      {tab === "policies" && (
        <>
          <Notice
            message={policies.data?.unavailable ?? null}
            onRefresh={() => void policies.refetch()}
          />
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void savePolicy(e)}>
              <div className="cp-field">
                <label htmlFor="pol-id">Policy ID</label>
                <input
                  id="pol-id"
                  value={polId}
                  onChange={(e) => setPolId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="pol-name">Name</label>
                <input
                  id="pol-name"
                  value={polName}
                  onChange={(e) => setPolName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="pol-cells">Max Cells / Owner</label>
                <input
                  id="pol-cells"
                  type="number"
                  min={1}
                  max={64}
                  value={polCells}
                  onChange={(e) => setPolCells(Number(e.target.value))}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="pol-vcpu">Max vCPU</label>
                <input
                  id="pol-vcpu"
                  type="number"
                  min={1}
                  max={64}
                  value={polVcpu}
                  onChange={(e) => setPolVcpu(Number(e.target.value))}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="pol-mem">Max RAM (MiB)</label>
                <input
                  id="pol-mem"
                  type="number"
                  min={256}
                  value={polMem}
                  onChange={(e) => setPolMem(Number(e.target.value))}
                />
              </div>
              <div className="cp-field">
                <label htmlFor="pol-lease">Max Lease (s)</label>
                <input
                  id="pol-lease"
                  type="number"
                  min={60}
                  value={polLease}
                  onChange={(e) => setPolLease(Number(e.target.value))}
                />
              </div>
              <label className="cp-check">
                <input
                  type="checkbox"
                  checked={polHuman}
                  onChange={(e) => setPolHuman(e.target.checked)}
                />
                Human direct launch
              </label>
              <label className="cp-check">
                <input
                  type="checkbox"
                  checked={polAgents}
                  onChange={(e) => setPolAgents(e.target.checked)}
                />
                Self-service agents
              </label>
              <button className="primary" type="submit">
                <Plus />
                Save Policy
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Platform policies">
              <thead>
                <tr>
                  <th>Policy</th>
                  <th>Isolations</th>
                  <th>Networks</th>
                  <th>Caps</th>
                  <th>Human / Agents</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {(policies.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="cp-meta">
                      No dynamic policies stored yet.
                    </td>
                  </tr>
                ) : (
                  (policies.data?.items ?? []).map((p) => (
                    <tr key={p.id}>
                      <td>
                        <strong>{p.name}</strong>{" "}
                        <span className="cp-meta mono">{p.id}</span>
                      </td>
                      <td className="mono">
                        {p.allowed_isolations.join(", ")}
                      </td>
                      <td className="mono">{p.allowed_networks.join(", ")}</td>
                      <td className="mono">
                        {p.max_cells_per_owner} Cells · {p.max_vcpu_per_cell}{" "}
                        vCPU · {p.max_memory_mib_per_cell} MiB
                      </td>
                      <td>
                        {p.allow_human_direct_launch ? "Human ✓" : "Human ✕"} ·{" "}
                        {p.allow_self_service_agents ? "Agents ✓" : "Agents ✕"}
                      </td>
                      <td>
                        {canMutate ? (
                          <button
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() =>
                              void deleteResource("policies", p.id)
                            }
                          >
                            <Trash2 />
                            Delete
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

      {tab === "teams" && (
        <>
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveTeam(e)}>
              <div className="cp-field">
                <label htmlFor="tm-id">Team ID</label>
                <input
                  id="tm-id"
                  value={teamId}
                  onChange={(e) => setTeamId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="tm-name">Team Name</label>
                <input
                  id="tm-name"
                  value={teamName}
                  onChange={(e) => setTeamName(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="tm-cells">Cell Cap</label>
                <input
                  id="tm-cells"
                  type="number"
                  min={1}
                  value={teamCells}
                  onChange={(e) => setTeamCells(Number(e.target.value))}
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save Team
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Teams">
              <thead>
                <tr>
                  <th>Team</th>
                  <th>Cell Cap</th>
                  <th>vCPU / RAM / Storage</th>
                  <th>Default Policy</th>
                </tr>
              </thead>
              <tbody>
                {(teams.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={4} className="cp-meta">
                      No teams configured yet.
                    </td>
                  </tr>
                ) : (
                  (teams.data?.items ?? []).map((t) => (
                    <tr key={t.id}>
                      <td>
                        <strong>{t.name}</strong>{" "}
                        <span className="cp-meta mono">{t.id}</span>
                      </td>
                      <td>{t.max_cells}</td>
                      <td className="mono">
                        {t.max_vcpu} vCPU · {t.max_memory_mib} MiB ·{" "}
                        {t.max_storage_gib} GiB
                      </td>
                      <td className="mono">{t.default_policy_id ?? "—"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      {tab === "users" && (
        <>
          {canMutate && (
            <form className="cp-form" onSubmit={(e) => void saveUser(e)}>
              <div className="cp-field">
                <label htmlFor="usr-id">User Handle</label>
                <input
                  id="usr-id"
                  value={userId}
                  onChange={(e) => setUserId(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="usr-email">Email</label>
                <input
                  id="usr-email"
                  type="email"
                  value={userEmail}
                  onChange={(e) => setUserEmail(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="usr-name">Display Name</label>
                <input
                  id="usr-name"
                  value={userDisplay}
                  onChange={(e) => setUserDisplay(e.target.value)}
                  required
                />
              </div>
              <div className="cp-field">
                <label htmlFor="usr-role">Role</label>
                <select
                  id="usr-role"
                  value={userRole}
                  onChange={(e) => setUserRole(e.target.value)}
                >
                  <option value="member">member</option>
                  <option value="team_admin">team_admin</option>
                  <option value="platform_admin">platform_admin</option>
                  <option value="viewer">viewer</option>
                </select>
              </div>
              <div className="cp-field">
                <label htmlFor="usr-agents">Max Agents</label>
                <input
                  id="usr-agents"
                  type="number"
                  min={0}
                  max={32}
                  value={userMaxAgents}
                  onChange={(e) => setUserMaxAgents(Number(e.target.value))}
                />
              </div>
              <button className="primary" type="submit">
                <Plus />
                Save User
              </button>
            </form>
          )}
          <div className="cp-table-wrap">
            <table className="cp-table" aria-label="Users">
              <thead>
                <tr>
                  <th>User</th>
                  <th>Email</th>
                  <th>Role</th>
                  <th>Max Agents</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {(users.data?.items ?? []).length === 0 ? (
                  <tr>
                    <td colSpan={5} className="cp-meta">
                      No dynamic user records yet.
                    </td>
                  </tr>
                ) : (
                  (users.data?.items ?? []).map((u) => (
                    <tr key={u.id}>
                      <td>
                        <strong>{u.display_name}</strong>{" "}
                        <span className="cp-meta mono">{u.id}</span>
                      </td>
                      <td className="mono">{u.email}</td>
                      <td>
                        <span className="cp-badge accent">{u.role}</span>
                      </td>
                      <td>{u.max_agents}</td>
                      <td>
                        <span
                          className={`cp-badge ${u.enabled ? "ok" : "warn"}`}
                        >
                          {u.enabled ? "Enabled" : "Disabled"}
                        </span>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </>
      )}

      {tab === "agents" && (
        <div className="cp-table-wrap">
          <table className="cp-table" aria-label="AI agents">
            <thead>
              <tr>
                <th>Agent</th>
                <th>Owner</th>
                <th>Quota</th>
                <th>Network</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {(agents.data?.items ?? []).length === 0 ? (
                <tr>
                  <td colSpan={5} className="cp-meta">
                    No dynamic AI agent runners registered yet.
                  </td>
                </tr>
              ) : (
                (agents.data?.items ?? []).map((a) => (
                  <tr key={a.id}>
                    <td>
                      <strong>{a.name}</strong>{" "}
                      <span className="cp-meta mono">{a.id}</span>
                    </td>
                    <td className="mono">{a.owner_user_id}</td>
                    <td>{a.quota} slots</td>
                    <td>
                      <span className="cp-badge accent">
                        {a.allowed_network}
                      </span>
                    </td>
                    <td>
                      <span className={`cp-badge ${a.enabled ? "ok" : "warn"}`}>
                        {a.enabled ? "Active" : "Revoked"}
                      </span>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}

      {tab === "backups" && (
        <div className="cp-table-wrap">
          <table className="cp-table" aria-label="Encrypted backups">
            <thead>
              <tr>
                <th>Backup ID</th>
                <th>Target</th>
                <th>Operations</th>
                <th>State</th>
              </tr>
            </thead>
            <tbody>
              {(backups.data?.items ?? []).length === 0 ? (
                <tr>
                  <td colSpan={4} className="cp-meta">
                    No offsite encrypted backup records reported yet.
                  </td>
                </tr>
              ) : (
                (backups.data?.items ?? []).map((b) => (
                  <tr key={b.backup_id}>
                    <td className="mono">{b.backup_id}</td>
                    <td className="mono">{b.target}</td>
                    <td>{b.operations_count}</td>
                    <td>
                      <span
                        className={`cp-badge ${b.state === "verified" ? "ok" : "warn"}`}
                      >
                        {b.state}
                      </span>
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
