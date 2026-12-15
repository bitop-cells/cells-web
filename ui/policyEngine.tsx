/**
 * Cloud Policy Engine (RC105): IAM/Cedar Policy Editor & Interactive Simulator.
 * Standalone panel embedded inside the Admin Console Policies view.
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { z } from "zod";
import {
  AlertTriangle,
  CheckCircle2,
  Code2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Trash2,
  XCircle,
} from "lucide-react";
import { adminCloudRequest } from "./session";
import "./policyEngine.css";

export const POLICY_SCOPES = [
  "org_scp",
  "team",
  "user",
  "agent_boundary",
  "resource",
] as const;
export type PolicyScope = (typeof POLICY_SCOPES)[number];

export const STATEMENT_EFFECTS = [
  "permit",
  "forbid",
  "require_approval",
] as const;
export type StatementEffect = (typeof STATEMENT_EFFECTS)[number];

export const PRINCIPAL_KINDS = [
  "user",
  "agent",
  "team",
  "operator",
  "service",
] as const;
export type PrincipalKind = (typeof PRINCIPAL_KINDS)[number];

export const CONDITION_OPS = [
  "string_equals",
  "string_not_equals",
  "string_in",
  "string_prefix",
  "numeric_lte",
  "numeric_gte",
  "numeric_lt",
  "numeric_gt",
  "bool_equals",
  "ip_in_cidr",
] as const;
export type ConditionOp = (typeof CONDITION_OPS)[number];

export const KNOWN_ACTIONS = [
  "compute:launch",
  "compute:stop",
  "compute:delete",
  "compute:exec",
  "compute:ssh",
  "storage:volume_create",
  "storage:volume_attach_rwx",
  "storage:snapshot_create",
  "network:sdn_create",
  "network:egress_custom",
  "network:ingress_create",
  "gpu:attach",
  "secret:attach",
  "service:create_long_running",
] as const;

export const SCOPE_META: Record<
  PolicyScope,
  { label: string; badgeClass: string; targetPlaceholder: string }
> = {
  org_scp: {
    label: "Org SCP",
    badgeClass: "pe-badge-scp",
    targetPlaceholder: "(org-wide, no target)",
  },
  team: {
    label: "Team",
    badgeClass: "pe-badge-team",
    targetPlaceholder: "e.g. platform-eng",
  },
  user: {
    label: "User",
    badgeClass: "pe-badge-user",
    targetPlaceholder: "e.g. alice",
  },
  agent_boundary: {
    label: "Agent Boundary",
    badgeClass: "pe-badge-boundary",
    targetPlaceholder: "e.g. coder-bot or owner user id",
  },
  resource: {
    label: "Resource",
    badgeClass: "pe-badge-resource",
    targetPlaceholder: "e.g. volume:vol-shared-1",
  },
};

export const policyConditionSchema = z.discriminatedUnion("op", [
  z.object({
    op: z.literal("string_equals"),
    key: z.string().min(1),
    value: z.string(),
  }),
  z.object({
    op: z.literal("string_not_equals"),
    key: z.string().min(1),
    value: z.string(),
  }),
  z.object({
    op: z.literal("string_in"),
    key: z.string().min(1),
    values: z.array(z.string()).min(1),
  }),
  z.object({
    op: z.literal("string_prefix"),
    key: z.string().min(1),
    prefix: z.string().min(1),
  }),
  z.object({
    op: z.literal("numeric_lte"),
    key: z.string().min(1),
    value: z.number().int(),
  }),
  z.object({
    op: z.literal("numeric_gte"),
    key: z.string().min(1),
    value: z.number().int(),
  }),
  z.object({
    op: z.literal("numeric_lt"),
    key: z.string().min(1),
    value: z.number().int(),
  }),
  z.object({
    op: z.literal("numeric_gt"),
    key: z.string().min(1),
    value: z.number().int(),
  }),
  z.object({
    op: z.literal("bool_equals"),
    key: z.string().min(1),
    value: z.boolean(),
  }),
  z.object({
    op: z.literal("ip_in_cidr"),
    key: z.string().min(1),
    cidr: z.string().min(3),
  }),
]);

export type PolicyCondition = z.infer<typeof policyConditionSchema>;

export const policyStatementSchema = z.object({
  sid: z
    .string()
    .regex(/^[a-z0-9]([a-z0-9_-]{0,61}[a-z0-9])?$/, "Invalid statement sid"),
  effect: z.enum(STATEMENT_EFFECTS),
  actions: z
    .array(
      z
        .string()
        .regex(
          /^(\*|[a-z0-9_]+:([a-z0-9_]+|\*))$/,
          "Action must be '*', 'domain:*', or 'domain:verb'",
        ),
    )
    .min(1),
  resources: z.array(z.string().min(1)).min(1),
  principals: z.array(z.string().min(1)).min(1).default(["*"]),
  conditions: z.array(policyConditionSchema).default([]),
  description: z.string().max(400).nullable().optional(),
});

export type PolicyStatement = z.infer<typeof policyStatementSchema>;

export const policyDocumentSchema = z
  .object({
    id: z
      .string()
      .regex(/^[a-z0-9]([a-z0-9_-]{0,61}[a-z0-9])?$/, "Invalid policy id"),
    name: z.string().min(1).max(80),
    scope: z.enum(POLICY_SCOPES),
    target_id: z.string().nullable().optional(),
    enabled: z.boolean().default(true),
    priority: z.number().int().min(-10000).max(10000).default(0),
    enforcing_ceiling: z.boolean().default(false),
    statements: z.array(policyStatementSchema).min(1).max(64),
    description: z.string().max(400).nullable().optional(),
  })
  .superRefine((doc, ctx) => {
    if (
      doc.scope === "org_scp" &&
      doc.target_id &&
      doc.target_id.trim() !== ""
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["target_id"],
        message: "Org SCP policies must not set target_id",
      });
    }
    if (
      doc.scope !== "org_scp" &&
      (!doc.target_id || doc.target_id.trim() === "")
    ) {
      ctx.addIssue({
        code: "custom",
        path: ["target_id"],
        message: `Scope '${doc.scope}' requires a non-empty target_id`,
      });
    }
    if (doc.enforcing_ceiling && doc.scope !== "org_scp") {
      ctx.addIssue({
        code: "custom",
        path: ["enforcing_ceiling"],
        message: "enforcing_ceiling is only valid for org_scp policies",
      });
    }
    const seen = new Set<string>();
    for (const st of doc.statements) {
      if (seen.has(st.sid)) {
        ctx.addIssue({
          code: "custom",
          path: ["statements"],
          message: `Duplicate statement sid '${st.sid}'`,
        });
      }
      seen.add(st.sid);
    }
  });

export type PolicyDocument = z.infer<typeof policyDocumentSchema>;

export type StoredIamPolicy = PolicyDocument & {
  created_by?: string;
  created_at?: number;
  updated_at?: number;
};

export const matchedStatementSchema = z.object({
  policy_id: z.string(),
  sid: z.string(),
  scope: z.enum(POLICY_SCOPES),
  effect: z.enum(STATEMENT_EFFECTS),
});

export const policyTraceEntrySchema = z.object({
  policy_id: z.string(),
  policy_name: z.string(),
  scope: z.enum(POLICY_SCOPES),
  applicable: z.boolean(),
  status: z.string(),
  matched_sids: z.array(z.string()),
});

export const evalResultSchema = z.object({
  decision: z.enum(["permit", "deny", "require_approval"]),
  reason: z.string(),
  matched_forbids: z.array(matchedStatementSchema),
  matched_approvals: z.array(matchedStatementSchema),
  matched_permits: z.array(matchedStatementSchema),
  trace: z.object({
    evaluated_policies: z.array(policyTraceEntrySchema),
    explanation: z.string(),
  }),
});

export type EvalResult = z.infer<typeof evalResultSchema>;

export type EditableCondition = {
  op: ConditionOp;
  key: string;
  rawValue: string;
};

export type EditableStatement = {
  sid: string;
  effect: StatementEffect;
  actionsText: string;
  resourcesText: string;
  principalsText: string;
  conditions: EditableCondition[];
  description: string;
};

export function splitCsv(input: string): string[] {
  return input
    .split(",")
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

export function conditionToEditable(c: PolicyCondition): EditableCondition {
  switch (c.op) {
    case "string_equals":
    case "string_not_equals":
      return { op: c.op, key: c.key, rawValue: c.value };
    case "string_in":
      return { op: c.op, key: c.key, rawValue: c.values.join(", ") };
    case "string_prefix":
      return { op: c.op, key: c.key, rawValue: c.prefix };
    case "numeric_lte":
    case "numeric_gte":
    case "numeric_lt":
    case "numeric_gt":
      return { op: c.op, key: c.key, rawValue: String(c.value) };
    case "bool_equals":
      return { op: c.op, key: c.key, rawValue: c.value ? "true" : "false" };
    case "ip_in_cidr":
      return { op: c.op, key: c.key, rawValue: c.cidr };
  }
}

export function editableToCondition(
  c: EditableCondition,
): { ok: true; value: PolicyCondition } | { ok: false; error: string } {
  const key = c.key.trim();
  const raw = c.rawValue.trim();
  if (!key) return { ok: false, error: "Condition key is required" };
  switch (c.op) {
    case "string_equals":
    case "string_not_equals":
      return { ok: true, value: { op: c.op, key, value: raw } };
    case "string_in": {
      const values = splitCsv(raw);
      if (values.length === 0) {
        return {
          ok: false,
          error: `Condition '${key}' requires at least one value`,
        };
      }
      return { ok: true, value: { op: "string_in", key, values } };
    }
    case "string_prefix":
      if (!raw)
        return {
          ok: false,
          error: `Condition '${key}' requires a non-empty prefix`,
        };
      return { ok: true, value: { op: "string_prefix", key, prefix: raw } };
    case "numeric_lte":
    case "numeric_gte":
    case "numeric_lt":
    case "numeric_gt": {
      const num = Number(raw);
      if (!raw || !Number.isInteger(num)) {
        return {
          ok: false,
          error: `Condition '${key}' requires an integer value`,
        };
      }
      return { ok: true, value: { op: c.op, key, value: num } };
    }
    case "bool_equals":
      if (raw !== "true" && raw !== "false") {
        return {
          ok: false,
          error: `Condition '${key}' must be 'true' or 'false'`,
        };
      }
      return {
        ok: true,
        value: { op: "bool_equals", key, value: raw === "true" },
      };
    case "ip_in_cidr":
      if (!raw.includes("/")) {
        return {
          ok: false,
          error: `Condition '${key}' requires CIDR notation (e.g. 10.0.0.0/8)`,
        };
      }
      return { ok: true, value: { op: "ip_in_cidr", key, cidr: raw } };
  }
}

export function statementToEditable(s: PolicyStatement): EditableStatement {
  return {
    sid: s.sid,
    effect: s.effect,
    actionsText: s.actions.join(", "),
    resourcesText: s.resources.join(", "),
    principalsText: (s.principals ?? ["*"]).join(", "),
    conditions: (s.conditions ?? []).map(conditionToEditable),
    description: s.description ?? "",
  };
}

export function buildPolicyFromForm(input: {
  id: string;
  name: string;
  scope: PolicyScope;
  targetId: string;
  enabled: boolean;
  priority: number;
  enforcingCeiling: boolean;
  description: string;
  statements: EditableStatement[];
}): { ok: true; policy: PolicyDocument } | { ok: false; error: string } {
  const statements: PolicyStatement[] = [];
  for (const st of input.statements) {
    const conditions: PolicyCondition[] = [];
    for (const c of st.conditions) {
      const converted = editableToCondition(c);
      if (!converted.ok) return converted;
      conditions.push(converted.value);
    }
    const built: PolicyStatement = {
      sid: st.sid.trim(),
      effect: st.effect,
      actions: splitCsv(st.actionsText),
      resources: splitCsv(st.resourcesText),
      principals:
        splitCsv(st.principalsText).length > 0
          ? splitCsv(st.principalsText)
          : ["*"],
      conditions,
      ...(st.description.trim() ? { description: st.description.trim() } : {}),
    };
    statements.push(built);
  }

  const candidate: Record<string, unknown> = {
    id: input.id.trim(),
    name: input.name.trim(),
    scope: input.scope,
    enabled: input.enabled,
    priority: input.priority,
    enforcing_ceiling:
      input.scope === "org_scp" ? input.enforcingCeiling : false,
    statements,
  };
  if (input.scope !== "org_scp") {
    candidate.target_id = input.targetId.trim();
  }
  if (input.description.trim()) {
    candidate.description = input.description.trim();
  }

  const parsed = policyDocumentSchema.safeParse(candidate);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    return {
      ok: false,
      error: first
        ? `${first.path.join(".") || "policy"}: ${first.message}`
        : "Invalid policy document",
    };
  }
  return { ok: true, policy: parsed.data };
}

export function parsePolicyJson(
  rawJson: string,
): { ok: true; policy: PolicyDocument } | { ok: false; error: string } {
  let obj: unknown;
  try {
    obj = JSON.parse(rawJson);
  } catch (err) {
    return {
      ok: false,
      error:
        err instanceof Error ? `Invalid JSON: ${err.message}` : "Invalid JSON",
    };
  }
  const parsed = policyDocumentSchema.safeParse(obj);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    return {
      ok: false,
      error: first
        ? `${first.path.join(".") || "policy"}: ${first.message}`
        : "Schema validation failed",
    };
  }
  return { ok: true, policy: parsed.data };
}

export type SimulatorContextInput = {
  vcpu: string;
  memoryMib: string;
  diskGib: string;
  leaseSeconds: string;
  gpuCount: string;
  isolation: string;
  network: string;
  egressDomain: string;
  sourceIp: string;
  longRunning: "" | "true" | "false";
  rwxShared: "" | "true" | "false";
  publicIngress: "" | "true" | "false";
};

export function buildSimulatorContext(
  input: SimulatorContextInput,
): Record<string, string | number | boolean> {
  const ctx: Record<string, string | number | boolean> = {};
  const addInt = (k: string, raw: string) => {
    const trimmed = raw.trim();
    if (!trimmed) return;
    const n = Number(trimmed);
    if (Number.isInteger(n)) ctx[k] = n;
  };
  const addStr = (k: string, raw: string) => {
    const trimmed = raw.trim();
    if (trimmed) ctx[k] = trimmed;
  };
  const addBool = (k: string, raw: "" | "true" | "false") => {
    if (raw === "true") ctx[k] = true;
    else if (raw === "false") ctx[k] = false;
  };

  addInt("vcpu", input.vcpu);
  addInt("memory_mib", input.memoryMib);
  addInt("disk_gib", input.diskGib);
  addInt("lease_seconds", input.leaseSeconds);
  addInt("gpu_count", input.gpuCount);
  addStr("isolation", input.isolation);
  addStr("network", input.network);
  addStr("egress_domain", input.egressDomain);
  addStr("source_ip", input.sourceIp);
  addBool("long_running", input.longRunning);
  addBool("rwx_shared", input.rwxShared);
  addBool("public_ingress", input.publicIngress);
  return ctx;
}

function defaultStatement(): EditableStatement {
  return {
    sid: "allow-dev-compute",
    effect: "permit",
    actionsText: "compute:launch, compute:stop",
    resourcesText: "cell:*",
    principalsText: "*",
    conditions: [{ op: "numeric_lte", key: "vcpu", rawValue: "8" }],
    description: "",
  };
}

export function PolicyEnginePanel({ canMutate }: { canMutate: boolean }) {
  const qc = useQueryClient();
  const [scopeFilter, setScopeFilter] = useState<"all" | PolicyScope>("all");
  const [feedback, setFeedback] = useState<string | null>(null);
  const [editorError, setEditorError] = useState<string | null>(null);

  // Guided Policy Editor state
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorMode, setEditorMode] = useState<"builder" | "json">("builder");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [polId, setPolId] = useState("");
  const [polName, setPolName] = useState("");
  const [polScope, setPolScope] = useState<PolicyScope>("user");
  const [polTarget, setPolTarget] = useState("");
  const [polEnabled, setPolEnabled] = useState(true);
  const [polPriority, setPolPriority] = useState(0);
  const [polCeiling, setPolCeiling] = useState(false);
  const [polDesc, setPolDesc] = useState("");
  const [statements, setStatements] = useState<EditableStatement[]>([
    defaultStatement(),
  ]);
  const [rawJson, setRawJson] = useState("");

  // Policy Simulator state
  const [simPrincipalKind, setSimPrincipalKind] =
    useState<PrincipalKind>("user");
  const [simPrincipalId, setSimPrincipalId] = useState("alice");
  const [simTeams, setSimTeams] = useState("eng");
  const [simOwnerUser, setSimOwnerUser] = useState("alice");
  const [simBreakGlass, setSimBreakGlass] = useState(false);
  const [simAction, setSimAction] = useState<string>("compute:launch");
  const [simCustomAction, setSimCustomAction] = useState("");
  const [simResourceKind, setSimResourceKind] = useState("cell");
  const [simResourceId, setSimResourceId] = useState("dev-01");
  const [simResourceOwner, setSimResourceOwner] = useState("alice");
  const [simResourceTeam, setSimResourceTeam] = useState("eng");
  const [simResourceRegion, setSimResourceRegion] = useState("us-east");
  const [simCtx, setSimCtx] = useState<SimulatorContextInput>({
    vcpu: "4",
    memoryMib: "4096",
    diskGib: "20",
    leaseSeconds: "3600",
    gpuCount: "",
    isolation: "microvm",
    network: "project",
    egressDomain: "",
    sourceIp: "",
    longRunning: "",
    rwxShared: "",
    publicIngress: "",
  });
  const [simIncludeDraft, setSimIncludeDraft] = useState(false);
  const [simBusy, setSimBusy] = useState(false);
  const [simError, setSimError] = useState<string | null>(null);
  const [simResult, setSimResult] = useState<EvalResult | null>(null);

  const policiesQuery = useQuery({
    queryKey: ["admin-cloud", "iam-policies"],
    retry: false,
    queryFn: async ({ signal }) => {
      const res = await adminCloudRequest<{ policies?: StoredIamPolicy[] }>(
        "iam/policies",
        { signal },
      );
      if (!res.ok) {
        return {
          items: [] as StoredIamPolicy[],
          unavailable: res.error,
        };
      }
      return {
        items: Array.isArray(res.data?.policies) ? res.data.policies : [],
        unavailable: null as string | null,
      };
    },
  });

  const allPolicies = policiesQuery.data?.items ?? [];
  const filteredPolicies =
    scopeFilter === "all"
      ? allPolicies
      : allPolicies.filter((p) => p.scope === scopeFilter);

  const resetEditor = () => {
    setEditingId(null);
    setPolId("");
    setPolName("");
    setPolScope("user");
    setPolTarget("");
    setPolEnabled(true);
    setPolPriority(0);
    setPolCeiling(false);
    setPolDesc("");
    setStatements([defaultStatement()]);
    setRawJson("");
    setEditorError(null);
    setEditorMode("builder");
  };

  const loadPolicyIntoEditor = (p: StoredIamPolicy) => {
    setEditingId(p.id);
    setPolId(p.id);
    setPolName(p.name);
    setPolScope(p.scope);
    setPolTarget(p.target_id ?? "");
    setPolEnabled(p.enabled);
    setPolPriority(p.priority);
    setPolCeiling(p.enforcing_ceiling);
    setPolDesc(p.description ?? "");
    setStatements(p.statements.map(statementToEditable));
    const cleanDoc: PolicyDocument = {
      id: p.id,
      name: p.name,
      scope: p.scope,
      ...(p.scope !== "org_scp" && p.target_id
        ? { target_id: p.target_id }
        : {}),
      enabled: p.enabled,
      priority: p.priority,
      enforcing_ceiling: p.enforcing_ceiling,
      statements: p.statements,
      ...(p.description ? { description: p.description } : {}),
    };
    setRawJson(JSON.stringify(cleanDoc, null, 2));
    setEditorError(null);
    setEditorOpen(true);
  };

  const getCurrentDraftPolicy = ():
    { ok: true; policy: PolicyDocument } | { ok: false; error: string } => {
    if (editorMode === "json") {
      return parsePolicyJson(rawJson);
    }
    return buildPolicyFromForm({
      id: polId,
      name: polName,
      scope: polScope,
      targetId: polTarget,
      enabled: polEnabled,
      priority: polPriority,
      enforcingCeiling: polCeiling,
      description: polDesc,
      statements,
    });
  };

  const switchEditorMode = (nextMode: "builder" | "json") => {
    setEditorError(null);
    if (nextMode === "json" && editorMode === "builder") {
      const built = buildPolicyFromForm({
        id: polId,
        name: polName,
        scope: polScope,
        targetId: polTarget,
        enabled: polEnabled,
        priority: polPriority,
        enforcingCeiling: polCeiling,
        description: polDesc,
        statements,
      });
      if (built.ok) {
        setRawJson(JSON.stringify(built.policy, null, 2));
      } else {
        setRawJson(
          JSON.stringify(
            {
              id: polId.trim() || "new-policy-1",
              name: polName.trim() || "New IAM Policy",
              scope: polScope,
              ...(polScope !== "org_scp"
                ? { target_id: polTarget.trim() || "alice" }
                : {}),
              enabled: polEnabled,
              priority: polPriority,
              enforcing_ceiling: polScope === "org_scp" ? polCeiling : false,
              statements: statements.map((s) => ({
                sid: s.sid.trim() || "stmt-1",
                effect: s.effect,
                actions: splitCsv(s.actionsText),
                resources: splitCsv(s.resourcesText),
                principals: splitCsv(s.principalsText),
                conditions: [],
              })),
            },
            null,
            2,
          ),
        );
      }
      setEditorMode("json");
    } else if (nextMode === "builder" && editorMode === "json") {
      const parsed = parsePolicyJson(rawJson);
      if (!parsed.ok) {
        setEditorError(parsed.error);
        return;
      }
      const p = parsed.policy;
      setPolId(p.id);
      setPolName(p.name);
      setPolScope(p.scope);
      setPolTarget(p.target_id ?? "");
      setPolEnabled(p.enabled);
      setPolPriority(p.priority);
      setPolCeiling(p.enforcing_ceiling);
      setPolDesc(p.description ?? "");
      setStatements(p.statements.map(statementToEditable));
      setEditorMode("builder");
    }
  };

  const savePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    setEditorError(null);
    setFeedback(null);
    const built = getCurrentDraftPolicy();
    if (!built.ok) {
      setEditorError(built.error);
      return;
    }
    const res = await adminCloudRequest("iam/policies", {
      method: "POST",
      body: built.policy,
    });
    if (!res.ok) {
      setEditorError(res.error);
      return;
    }
    setFeedback(
      `Saved IAM policy "${built.policy.id}" (${SCOPE_META[built.policy.scope].label}).`,
    );
    resetEditor();
    setEditorOpen(false);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "iam-policies"] });
  };

  const deletePolicy = async (id: string) => {
    if (!window.confirm(`Delete IAM policy "${id}"?`)) return;
    const res = await adminCloudRequest(`iam/policies/${id}`, {
      method: "DELETE",
    });
    setFeedback(res.ok ? `Deleted IAM policy "${id}".` : res.error);
    void qc.invalidateQueries({ queryKey: ["admin-cloud", "iam-policies"] });
  };

  const runSimulation = async (e: React.FormEvent) => {
    e.preventDefault();
    setSimError(null);
    setSimResult(null);

    const draftPolicies: PolicyDocument[] = [];
    if (simIncludeDraft && editorOpen) {
      const draft = getCurrentDraftPolicy();
      if (!draft.ok) {
        setSimError(`Unsaved draft policy is invalid: ${draft.error}`);
        return;
      }
      draftPolicies.push(draft.policy);
    }

    const action = (simCustomAction.trim() || simAction).trim();
    const principal: Record<string, unknown> = {
      kind: simPrincipalKind,
      id: simPrincipalId.trim(),
      teams: splitCsv(simTeams),
    };
    if (simPrincipalKind === "agent" && simOwnerUser.trim()) {
      principal.owner_user_id = simOwnerUser.trim();
    }
    if (simPrincipalKind === "operator" && simBreakGlass) {
      principal.attributes = { break_glass: "true" };
    }

    const resource: Record<string, unknown> = {
      kind: simResourceKind.trim(),
      id: simResourceId.trim(),
    };
    if (simResourceOwner.trim()) resource.owner = simResourceOwner.trim();
    if (simResourceTeam.trim()) resource.team = simResourceTeam.trim();
    if (simResourceRegion.trim()) resource.region = simResourceRegion.trim();

    setSimBusy(true);
    const res = await adminCloudRequest<unknown>("iam/simulate", {
      method: "POST",
      body: {
        principal,
        action,
        resource,
        context: buildSimulatorContext(simCtx),
        draft_policies: draftPolicies,
      },
    });
    setSimBusy(false);

    if (!res.ok) {
      setSimError(res.error);
      return;
    }
    const parsed = evalResultSchema.safeParse(res.data);
    if (!parsed.success) {
      setSimError("Unexpected simulation response format from controller.");
      return;
    }
    setSimResult(parsed.data);
  };

  const updateStatement = (idx: number, patch: Partial<EditableStatement>) => {
    setStatements((prev) =>
      prev.map((item, i) => (i === idx ? { ...item, ...patch } : item)),
    );
  };

  return (
    <section className="pe-section" aria-label="Cloud Policy Engine">
      <div className="pe-header">
        <div>
          <h3>
            <ShieldCheck />
            IAM / Cedar Cloud Policy Engine
          </h3>
          <span className="cp-meta">
            Deterministic RBAC, ABAC, Org SCP guardrails, AI Agent boundaries,
            and HITL approvals
          </span>
        </div>
        <div className="cp-actions">
          <button
            type="button"
            className="cp-btn-sm"
            onClick={() => void policiesQuery.refetch()}
          >
            <RefreshCw />
            Refresh
          </button>
          {canMutate && (
            <button
              type="button"
              className="primary"
              onClick={() => {
                if (editorOpen && editingId === null) {
                  setEditorOpen(false);
                } else {
                  resetEditor();
                  setEditorOpen(true);
                }
              }}
            >
              <Plus />
              {editorOpen && editingId === null
                ? "Close Editor"
                : "New IAM Policy"}
            </button>
          )}
        </div>
      </div>

      {policiesQuery.data?.unavailable && (
        <div className="cp-banner" role="status">
          <span>{policiesQuery.data.unavailable}</span>
        </div>
      )}
      {feedback && (
        <div className="cp-banner" role="status">
          <span>{feedback}</span>
        </div>
      )}

      {/* Scope Filter Bar */}
      <div
        className="pe-scope-bar"
        role="group"
        aria-label="Filter IAM policies by scope"
      >
        <button
          type="button"
          className="cp-tab"
          aria-selected={scopeFilter === "all"}
          onClick={() => setScopeFilter("all")}
        >
          All ({allPolicies.length})
        </button>
        {POLICY_SCOPES.map((sc) => {
          const count = allPolicies.filter((p) => p.scope === sc).length;
          return (
            <button
              key={sc}
              type="button"
              className="cp-tab"
              aria-selected={scopeFilter === sc}
              onClick={() => setScopeFilter(sc)}
            >
              {SCOPE_META[sc].label} ({count})
            </button>
          );
        })}
      </div>

      {/* Guided Policy Editor */}
      {canMutate && editorOpen && (
        <form className="pe-editor-card" onSubmit={(e) => void savePolicy(e)}>
          <div className="pe-header">
            <h3>
              {editingId
                ? `Edit IAM Policy: ${editingId}`
                : "Create IAM / Cedar Policy"}
            </h3>
            <div className="cp-actions">
              <button
                type="button"
                className="cp-tab"
                aria-selected={editorMode === "builder"}
                onClick={() => switchEditorMode("builder")}
              >
                <Sliders />
                Guided Builder
              </button>
              <button
                type="button"
                className="cp-tab"
                aria-selected={editorMode === "json"}
                onClick={() => switchEditorMode("json")}
              >
                <Code2 />
                Validated JSON
              </button>
            </div>
          </div>

          {editorError && (
            <div className="cp-banner err" role="alert">
              <span>{editorError}</span>
            </div>
          )}

          {editorMode === "json" ? (
            <div className="cp-field">
              <label htmlFor="pe-json-input">
                Canonical Policy Document JSON
              </label>
              <textarea
                id="pe-json-input"
                className="pe-json-area"
                value={rawJson}
                onChange={(e) => setRawJson(e.target.value)}
                spellCheck={false}
              />
            </div>
          ) : (
            <>
              <div className="cp-grid">
                <div className="cp-field">
                  <label htmlFor="pe-id">Policy ID</label>
                  <input
                    id="pe-id"
                    value={polId}
                    readOnly={editingId !== null}
                    placeholder="e.g. org-scp-no-public-ssh"
                    onChange={(e) => setPolId(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="pe-name">Display Name</label>
                  <input
                    id="pe-name"
                    value={polName}
                    placeholder="e.g. Block Public SSH"
                    onChange={(e) => setPolName(e.target.value)}
                    required
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="pe-scope">Scope</label>
                  <select
                    id="pe-scope"
                    value={polScope}
                    onChange={(e) => {
                      const next = e.target.value as PolicyScope;
                      setPolScope(next);
                      if (next === "org_scp") setPolTarget("");
                      else setPolCeiling(false);
                    }}
                  >
                    {POLICY_SCOPES.map((sc) => (
                      <option key={sc} value={sc}>
                        {SCOPE_META[sc].label} ({sc})
                      </option>
                    ))}
                  </select>
                </div>
                <div className="cp-field">
                  <label htmlFor="pe-target">Target ID</label>
                  <input
                    id="pe-target"
                    value={polScope === "org_scp" ? "" : polTarget}
                    disabled={polScope === "org_scp"}
                    placeholder={SCOPE_META[polScope].targetPlaceholder}
                    onChange={(e) => setPolTarget(e.target.value)}
                    required={polScope !== "org_scp"}
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="pe-priority">Priority (-10000..10000)</label>
                  <input
                    id="pe-priority"
                    type="number"
                    min={-10000}
                    max={10000}
                    value={polPriority}
                    onChange={(e) => setPolPriority(Number(e.target.value))}
                  />
                </div>
                <div className="cp-field">
                  <label htmlFor="pe-desc">Description (optional)</label>
                  <input
                    id="pe-desc"
                    value={polDesc}
                    placeholder="Guardrail purpose"
                    onChange={(e) => setPolDesc(e.target.value)}
                  />
                </div>
              </div>

              <div className="cp-actions">
                <label className="cp-check">
                  <input
                    type="checkbox"
                    checked={polEnabled}
                    onChange={(e) => setPolEnabled(e.target.checked)}
                  />
                  Enabled
                </label>
                {polScope === "org_scp" && (
                  <label className="cp-check">
                    <input
                      type="checkbox"
                      checked={polCeiling}
                      onChange={(e) => setPolCeiling(e.target.checked)}
                    />
                    Enforce as Org SCP allowlist ceiling
                  </label>
                )}
              </div>

              <div className="pe-header">
                <strong>Statements ({statements.length})</strong>
                <button
                  type="button"
                  className="cp-btn-sm"
                  onClick={() =>
                    setStatements((prev) => [
                      ...prev,
                      {
                        ...defaultStatement(),
                        sid: `stmt-${prev.length + 1}`,
                      },
                    ])
                  }
                >
                  <Plus />
                  Add Statement
                </button>
              </div>

              {statements.map((st, idx) => (
                <div key={idx} className="pe-stmt-box">
                  <div className="cp-grid">
                    <div className="cp-field">
                      <label>Statement SID</label>
                      <input
                        value={st.sid}
                        placeholder="e.g. allow-compute"
                        onChange={(e) =>
                          updateStatement(idx, { sid: e.target.value })
                        }
                        required
                      />
                    </div>
                    <div className="cp-field">
                      <label>Effect</label>
                      <select
                        value={st.effect}
                        onChange={(e) =>
                          updateStatement(idx, {
                            effect: e.target.value as StatementEffect,
                          })
                        }
                      >
                        <option value="permit">Permit</option>
                        <option value="forbid">Forbid (Always Wins)</option>
                        <option value="require_approval">
                          Require Approval (HITL)
                        </option>
                      </select>
                    </div>
                    <div className="cp-field">
                      <label>Actions (comma-separated)</label>
                      <input
                        value={st.actionsText}
                        placeholder="compute:launch, compute:*"
                        onChange={(e) =>
                          updateStatement(idx, { actionsText: e.target.value })
                        }
                        required
                      />
                    </div>
                    <div className="cp-field">
                      <label>Resources (comma-separated)</label>
                      <input
                        value={st.resourcesText}
                        placeholder="*, cell:dev-*, volume:vol-1"
                        onChange={(e) =>
                          updateStatement(idx, {
                            resourcesText: e.target.value,
                          })
                        }
                        required
                      />
                    </div>
                    <div className="cp-field">
                      <label>Principals (comma-separated)</label>
                      <input
                        value={st.principalsText}
                        placeholder="*, user:alice, agent:*"
                        onChange={(e) =>
                          updateStatement(idx, {
                            principalsText: e.target.value,
                          })
                        }
                      />
                    </div>
                  </div>

                  {/* Conditions */}
                  <div className="cp-stack">
                    <div className="pe-header">
                      <span className="cp-meta">
                        ABAC Conditions ({st.conditions.length})
                      </span>
                      <div className="cp-actions">
                        <button
                          type="button"
                          className="cp-btn-sm"
                          onClick={() =>
                            updateStatement(idx, {
                              conditions: [
                                ...st.conditions,
                                {
                                  op: "string_equals",
                                  key: "isolation",
                                  rawValue: "microvm",
                                },
                              ],
                            })
                          }
                        >
                          <Plus />
                          Add Condition
                        </button>
                        {statements.length > 1 && (
                          <button
                            type="button"
                            className="cp-btn-sm cp-btn-danger"
                            onClick={() =>
                              setStatements((prev) =>
                                prev.filter((_, i) => i !== idx),
                              )
                            }
                          >
                            <Trash2 />
                            Remove Statement
                          </button>
                        )}
                      </div>
                    </div>
                    {st.conditions.map((cond, cIdx) => (
                      <div key={cIdx} className="pe-cond-row">
                        <select
                          aria-label="Condition operator"
                          value={cond.op}
                          onChange={(e) => {
                            const nextConds = st.conditions.map((c, j) =>
                              j === cIdx
                                ? { ...c, op: e.target.value as ConditionOp }
                                : c,
                            );
                            updateStatement(idx, { conditions: nextConds });
                          }}
                        >
                          {CONDITION_OPS.map((op) => (
                            <option key={op} value={op}>
                              {op}
                            </option>
                          ))}
                        </select>
                        <input
                          aria-label="Condition key"
                          value={cond.key}
                          placeholder="key (e.g. vcpu, isolation)"
                          onChange={(e) => {
                            const nextConds = st.conditions.map((c, j) =>
                              j === cIdx ? { ...c, key: e.target.value } : c,
                            );
                            updateStatement(idx, { conditions: nextConds });
                          }}
                        />
                        <input
                          aria-label="Condition value"
                          value={cond.rawValue}
                          placeholder="value (e.g. 8, microvm, true, 10.0.0.0/8)"
                          onChange={(e) => {
                            const nextConds = st.conditions.map((c, j) =>
                              j === cIdx
                                ? { ...c, rawValue: e.target.value }
                                : c,
                            );
                            updateStatement(idx, { conditions: nextConds });
                          }}
                        />
                        <button
                          type="button"
                          className="cp-btn-sm cp-btn-danger"
                          onClick={() =>
                            updateStatement(idx, {
                              conditions: st.conditions.filter(
                                (_, j) => j !== cIdx,
                              ),
                            })
                          }
                        >
                          <Trash2 />
                        </button>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </>
          )}

          <div className="cp-actions">
            <button type="submit" className="primary">
              <ShieldCheck />
              {editingId ? `Update ${editingId}` : "Save Policy"}
            </button>
            <button
              type="button"
              className="cp-btn-sm"
              onClick={() => {
                setSimIncludeDraft(true);
                setFeedback("Draft policy enabled in Policy Simulator below.");
              }}
            >
              <Play />
              Test Draft in Simulator
            </button>
            <button
              type="button"
              className="cp-btn-sm"
              onClick={() => {
                resetEditor();
                setEditorOpen(false);
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {/* Policies Table */}
      <div className="cp-table-wrap">
        <table className="cp-table" aria-label="IAM and Cedar policies">
          <thead>
            <tr>
              <th>Policy</th>
              <th>Scope</th>
              <th>Target</th>
              <th>Status</th>
              <th>Statements</th>
              <th>Priority</th>
              <th>Action</th>
            </tr>
          </thead>
          <tbody>
            {filteredPolicies.length === 0 ? (
              <tr>
                <td colSpan={7} className="cp-meta">
                  No IAM/Cedar policies stored for this filter yet.
                </td>
              </tr>
            ) : (
              filteredPolicies.map((p) => (
                <tr key={p.id}>
                  <td>
                    <strong>{p.name}</strong>{" "}
                    <span className="cp-meta mono">{p.id}</span>
                    {p.description && (
                      <div className="cp-meta">{p.description}</div>
                    )}
                  </td>
                  <td>
                    <span
                      className={`cp-badge ${SCOPE_META[p.scope].badgeClass}`}
                    >
                      {SCOPE_META[p.scope].label}
                    </span>
                    {p.enforcing_ceiling && (
                      <span className="cp-badge warn" style={{ marginLeft: 6 }}>
                        Ceiling
                      </span>
                    )}
                  </td>
                  <td className="mono">{p.target_id ?? "org-wide"}</td>
                  <td>
                    <span className={`cp-badge ${p.enabled ? "ok" : ""}`}>
                      {p.enabled ? "Enabled" : "Disabled"}
                    </span>
                  </td>
                  <td className="mono">{p.statements.length}</td>
                  <td className="mono">{p.priority}</td>
                  <td>
                    {canMutate ? (
                      <div className="cp-actions">
                        <button
                          type="button"
                          className="cp-btn-sm"
                          onClick={() => loadPolicyIntoEditor(p)}
                        >
                          <Pencil />
                          Edit
                        </button>
                        <button
                          type="button"
                          className="cp-btn-sm cp-btn-danger"
                          onClick={() => void deletePolicy(p.id)}
                        >
                          <Trash2 />
                          Delete
                        </button>
                      </div>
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

      {/* Interactive Policy Simulator */}
      <form className="pe-sim-card" onSubmit={(e) => void runSimulation(e)}>
        <div className="pe-header">
          <div>
            <h3>
              <ShieldAlert />
              Interactive Policy Simulator
            </h3>
            <span className="cp-meta">
              Can principal X perform action Y on resource Z? Test persisted
              policies or what-if drafts.
            </span>
          </div>
        </div>

        <div className="cp-grid">
          <div className="cp-field">
            <label htmlFor="sim-pkind">Principal Kind</label>
            <select
              id="sim-pkind"
              value={simPrincipalKind}
              onChange={(e) =>
                setSimPrincipalKind(e.target.value as PrincipalKind)
              }
            >
              {PRINCIPAL_KINDS.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </div>
          <div className="cp-field">
            <label htmlFor="sim-pid">Principal ID</label>
            <input
              id="sim-pid"
              value={simPrincipalId}
              onChange={(e) => setSimPrincipalId(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-teams">Teams (comma-separated)</label>
            <input
              id="sim-teams"
              value={simTeams}
              placeholder="eng, ml"
              onChange={(e) => setSimTeams(e.target.value)}
            />
          </div>
          {simPrincipalKind === "agent" && (
            <div className="cp-field">
              <label htmlFor="sim-owner">Agent Owner User ID</label>
              <input
                id="sim-owner"
                value={simOwnerUser}
                placeholder="alice"
                onChange={(e) => setSimOwnerUser(e.target.value)}
              />
            </div>
          )}
          <div className="cp-field">
            <label htmlFor="sim-action">Action</label>
            <select
              id="sim-action"
              value={simAction}
              onChange={(e) => setSimAction(e.target.value)}
            >
              {KNOWN_ACTIONS.map((a) => (
                <option key={a} value={a}>
                  {a}
                </option>
              ))}
            </select>
          </div>
          <div className="cp-field">
            <label htmlFor="sim-custom-action">Custom Action Override</label>
            <input
              id="sim-custom-action"
              value={simCustomAction}
              placeholder="e.g. billing:export"
              onChange={(e) => setSimCustomAction(e.target.value)}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-rkind">Resource Kind</label>
            <input
              id="sim-rkind"
              value={simResourceKind}
              onChange={(e) => setSimResourceKind(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-rid">Resource ID</label>
            <input
              id="sim-rid"
              value={simResourceId}
              onChange={(e) => setSimResourceId(e.target.value)}
              required
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-rowner">Resource Owner</label>
            <input
              id="sim-rowner"
              value={simResourceOwner}
              onChange={(e) => setSimResourceOwner(e.target.value)}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-rteam">Resource Team</label>
            <input
              id="sim-rteam"
              value={simResourceTeam}
              onChange={(e) => setSimResourceTeam(e.target.value)}
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-rregion">Region</label>
            <input
              id="sim-rregion"
              value={simResourceRegion}
              onChange={(e) => setSimResourceRegion(e.target.value)}
            />
          </div>
        </div>

        {/* ABAC Context Inputs */}
        <div className="cp-grid">
          <div className="cp-field">
            <label htmlFor="sim-vcpu">vCPU</label>
            <input
              id="sim-vcpu"
              type="number"
              value={simCtx.vcpu}
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, vcpu: e.target.value }))
              }
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-mem">Memory (MiB)</label>
            <input
              id="sim-mem"
              type="number"
              value={simCtx.memoryMib}
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, memoryMib: e.target.value }))
              }
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-lease">Lease (seconds)</label>
            <input
              id="sim-lease"
              type="number"
              value={simCtx.leaseSeconds}
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, leaseSeconds: e.target.value }))
              }
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-gpu">GPU Count</label>
            <input
              id="sim-gpu"
              type="number"
              value={simCtx.gpuCount}
              placeholder="optional"
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, gpuCount: e.target.value }))
              }
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-iso">Isolation</label>
            <select
              id="sim-iso"
              value={simCtx.isolation}
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, isolation: e.target.value }))
              }
            >
              <option value="">(unset)</option>
              <option value="microvm">microvm</option>
              <option value="container">container</option>
            </select>
          </div>
          <div className="cp-field">
            <label htmlFor="sim-net">Network</label>
            <select
              id="sim-net"
              value={simCtx.network}
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, network: e.target.value }))
              }
            >
              <option value="">(unset)</option>
              <option value="none">none</option>
              <option value="project">project</option>
              <option value="internet">internet</option>
            </select>
          </div>
          <div className="cp-field">
            <label htmlFor="sim-ip">Source IP</label>
            <input
              id="sim-ip"
              value={simCtx.sourceIp}
              placeholder="e.g. 10.20.1.5"
              onChange={(e) =>
                setSimCtx((c) => ({ ...c, sourceIp: e.target.value }))
              }
            />
          </div>
          <div className="cp-field">
            <label htmlFor="sim-lr">Long Running</label>
            <select
              id="sim-lr"
              value={simCtx.longRunning}
              onChange={(e) =>
                setSimCtx((c) => ({
                  ...c,
                  longRunning: e.target.value as "" | "true" | "false",
                }))
              }
            >
              <option value="">(unset)</option>
              <option value="true">true</option>
              <option value="false">false</option>
            </select>
          </div>
        </div>

        <div className="cp-actions">
          {simPrincipalKind === "operator" && (
            <label className="cp-check">
              <input
                type="checkbox"
                checked={simBreakGlass}
                onChange={(e) => setSimBreakGlass(e.target.checked)}
              />
              Break-glass operator mode
            </label>
          )}
          {editorOpen && (
            <label className="cp-check">
              <input
                type="checkbox"
                checked={simIncludeDraft}
                onChange={(e) => setSimIncludeDraft(e.target.checked)}
              />
              Include unsaved editor draft in simulation (what-if)
            </label>
          )}
          <button
            type="submit"
            className="primary"
            disabled={simBusy || !canMutate}
          >
            <Play />
            {simBusy ? "Simulating..." : "Run Policy Simulation"}
          </button>
        </div>

        {simError && (
          <div className="cp-banner err" role="alert">
            <span>{simError}</span>
          </div>
        )}

        {simResult && (
          <div
            className={`pe-decision ${simResult.decision}`}
            role="region"
            aria-label="Simulation decision"
          >
            <div className="pe-header">
              <span className={`pe-decision-pill ${simResult.decision}`}>
                {simResult.decision === "permit" && <CheckCircle2 />}
                {simResult.decision === "deny" && <XCircle />}
                {simResult.decision === "require_approval" && <AlertTriangle />}
                {simResult.decision === "permit"
                  ? "Permit"
                  : simResult.decision === "require_approval"
                    ? "Require Approval"
                    : "Deny"}
              </span>
              <span className="cp-meta mono">reason: {simResult.reason}</span>
            </div>
            <div>{simResult.trace.explanation}</div>

            {simResult.matched_forbids.length > 0 && (
              <div className="pe-chips">
                <strong className="cp-meta">Denying statements:</strong>
                {simResult.matched_forbids.map((m) => (
                  <span
                    key={`${m.policy_id}:${m.sid}`}
                    className="cp-badge pe-badge-scp mono"
                  >
                    {m.policy_id}:{m.sid}
                  </span>
                ))}
              </div>
            )}
            {simResult.matched_approvals.length > 0 && (
              <div className="pe-chips">
                <strong className="cp-meta">Approval gates:</strong>
                {simResult.matched_approvals.map((m) => (
                  <span
                    key={`${m.policy_id}:${m.sid}`}
                    className="cp-badge pe-badge-boundary mono"
                  >
                    {m.policy_id}:{m.sid}
                  </span>
                ))}
              </div>
            )}
            {simResult.matched_permits.length > 0 && (
              <div className="pe-chips">
                <strong className="cp-meta">Permitting statements:</strong>
                {simResult.matched_permits.map((m) => (
                  <span
                    key={`${m.policy_id}:${m.sid}`}
                    className="cp-badge ok mono"
                  >
                    {m.policy_id}:{m.sid}
                  </span>
                ))}
              </div>
            )}

            <div className="cp-table-wrap">
              <table className="cp-table" aria-label="Evaluation trace">
                <thead>
                  <tr>
                    <th>Policy ID</th>
                    <th>Scope</th>
                    <th>Applicable</th>
                    <th>Status</th>
                    <th>Matched SIDs</th>
                  </tr>
                </thead>
                <tbody>
                  {simResult.trace.evaluated_policies.length === 0 ? (
                    <tr>
                      <td colSpan={5} className="cp-meta">
                        No policies were evaluated.
                      </td>
                    </tr>
                  ) : (
                    simResult.trace.evaluated_policies.map((entry) => (
                      <tr key={entry.policy_id}>
                        <td className="mono">{entry.policy_id}</td>
                        <td>
                          <span
                            className={`cp-badge ${SCOPE_META[entry.scope].badgeClass}`}
                          >
                            {SCOPE_META[entry.scope].label}
                          </span>
                        </td>
                        <td>{entry.applicable ? "Yes" : "No"}</td>
                        <td className="mono">{entry.status}</td>
                        <td className="mono">
                          {entry.matched_sids.length > 0
                            ? entry.matched_sids.join(", ")
                            : "—"}
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </form>
    </section>
  );
}
