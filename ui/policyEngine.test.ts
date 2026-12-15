import { describe, expect, it } from "vitest";
import {
  buildPolicyFromForm,
  buildSimulatorContext,
  conditionToEditable,
  editableToCondition,
  evalResultSchema,
  parsePolicyJson,
} from "./policyEngine";

describe("policyEngine helpers and schemas", () => {
  it("builds and validates an Org SCP policy without target_id", () => {
    const res = buildPolicyFromForm({
      id: "org-scp-no-gpu",
      name: "Block GPUs Org-Wide",
      scope: "org_scp",
      targetId: "",
      enabled: true,
      priority: 100,
      enforcingCeiling: false,
      description: "Org guardrail",
      statements: [
        {
          sid: "forbid-gpu",
          effect: "forbid",
          actionsText: "gpu:attach",
          resourcesText: "*",
          principalsText: "*",
          conditions: [],
          description: "",
        },
      ],
    });
    expect(res.ok).toBe(true);
    if (res.ok) {
      expect(res.policy.scope).toBe("org_scp");
      expect(res.policy.target_id).toBeUndefined();
      expect(res.policy.statements[0].effect).toBe("forbid");
    }
  });

  it("rejects non-org_scp policy missing target_id and invalid actions", () => {
    const missingTarget = buildPolicyFromForm({
      id: "user-alice",
      name: "Alice",
      scope: "user",
      targetId: "",
      enabled: true,
      priority: 0,
      enforcingCeiling: false,
      description: "",
      statements: [
        {
          sid: "s1",
          effect: "permit",
          actionsText: "compute:launch",
          resourcesText: "*",
          principalsText: "*",
          conditions: [],
          description: "",
        },
      ],
    });
    expect(missingTarget.ok).toBe(false);

    const badAction = parsePolicyJson(
      JSON.stringify({
        id: "user-alice",
        name: "Alice",
        scope: "user",
        target_id: "alice",
        statements: [
          {
            sid: "s1",
            effect: "permit",
            actions: ["COMPUTE:bad*"],
            resources: ["*"],
          },
        ],
      }),
    );
    expect(badAction.ok).toBe(false);
  });

  it("round-trips structured ABAC conditions accurately", () => {
    const cases = [
      { op: "string_equals" as const, key: "isolation", value: "microvm" },
      {
        op: "string_in" as const,
        key: "region",
        values: ["us-east", "eu-west"],
      },
      { op: "numeric_lte" as const, key: "vcpu", value: 8 },
      { op: "bool_equals" as const, key: "long_running", value: false },
      { op: "ip_in_cidr" as const, key: "source_ip", cidr: "10.0.0.0/8" },
    ];
    for (const c of cases) {
      const editable = conditionToEditable(c);
      const back = editableToCondition(editable);
      expect(back.ok).toBe(true);
      if (back.ok) {
        expect(back.value).toEqual(c);
      }
    }

    expect(
      editableToCondition({ op: "numeric_lte", key: "vcpu", rawValue: "abc" })
        .ok,
    ).toBe(false);
    expect(
      editableToCondition({
        op: "bool_equals",
        key: "rwx_shared",
        rawValue: "yes",
      }).ok,
    ).toBe(false);
  });

  it("builds typed simulator context and parses EvalResult responses", () => {
    const ctx = buildSimulatorContext({
      vcpu: "8",
      memoryMib: "4096",
      diskGib: "",
      leaseSeconds: "3600",
      gpuCount: "2",
      isolation: "microvm",
      network: "project",
      egressDomain: "api.github.com",
      sourceIp: "10.1.2.3",
      longRunning: "false",
      rwxShared: "true",
      publicIngress: "",
    });
    expect(ctx).toEqual({
      vcpu: 8,
      memory_mib: 4096,
      lease_seconds: 3600,
      gpu_count: 2,
      isolation: "microvm",
      network: "project",
      egress_domain: "api.github.com",
      source_ip: "10.1.2.3",
      long_running: false,
      rwx_shared: true,
    });

    const parsed = evalResultSchema.safeParse({
      decision: "deny",
      reason: "explicit_forbid",
      matched_forbids: [
        {
          policy_id: "org-scp-no-gpu",
          sid: "forbid-gpu",
          scope: "org_scp",
          effect: "forbid",
        },
      ],
      matched_approvals: [],
      matched_permits: [],
      trace: {
        evaluated_policies: [
          {
            policy_id: "org-scp-no-gpu",
            policy_name: "Block GPUs",
            scope: "org_scp",
            applicable: true,
            status: "matched_forbid",
            matched_sids: ["forbid-gpu"],
          },
        ],
        explanation:
          "Denied gpu:attach: explicit forbid matched (org-scp-no-gpu:forbid-gpu)",
      },
    });
    expect(parsed.success).toBe(true);
  });
});
