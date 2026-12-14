"""Optional supervised run of a separately verified offline planner bundle."""

from stack_binary import stack_binary

import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess as sp
import time


def settings(tmp, env, api):
    return dict(
        env,
        CELLS_API_ADDRESS=api,
        CELLS_RUNNER_DIR=str(tmp / "work-runner"),
        CELLS_RUNNER_PRINCIPAL="work-runner",
        CELLS_PROJECT_DIR=str(Path(os.environ["CELLS_TEST_PLANNER"]).resolve()),
        CELLS_TASK_STATE_DIR=str(tmp / "state-planner"),
        CELLS_TASK_STEP_SECONDS="30",
    )


def provision_plan(root, tmp, env, accounts, provision):
    plan = json.loads(
        sp.check_output(
            [stack_binary(root, "cells-mcp", "cells-mcp"), "task-plan"],
            env=settings(tmp, env, "127.0.0.1:1"),
        )
    )
    if (
        plan["plan_sha256"] != os.environ["CELLS_TEST_PLANNER_SHA256"]
        or plan["steps"] != ["verify-planner.sh"]
        or plan["artifacts"] != ["plan.json"]
        or plan["runner"] != "work-runner"
    ):
        raise ValueError("unexpected planner bundle")
    for name, role in [("agent-planner", "submitter"), ("work-runner", "runner")]:
        provision(name)
        accounts[name] = dict(kind="service", role=role, quota=int(role == "runner"))
    grant = dict(
        owner="member-one",
        agent="agent-planner",
        expires_at=int(time.time()) + 600,
        plan=dict(plan, project="CLI-planner"),
    )
    path = Path(env["CELLS_TASK_GRANTS"])
    path.write_text(json.dumps([*json.loads(path.read_text()), grant]))
    return grant["plan"]


def verify(root, tmp, env, api, open_mcp, sql, stop, plan):
    send, proc = open_mcp(submitter="agent-planner")

    def call(number, name, **args):
        return send("tools/call", dict(name=name, arguments=args), number)["result"][
            "structuredContent"
        ]

    assert call(3, "cell_task_info") == plan
    task = secrets.token_hex(16)
    args = dict(
        task_id=task,
        plan_sha256=plan["plan_sha256"],
        resources={"class": "micro", "image": "ubuntu", "ttl": 300},
    )
    assert call(4, "submit_cell_task", **args)["state"] == "queued"
    proc.stdin.close()
    assert proc.wait(timeout=6) == 0
    executor = sp.Popen(
        [stack_binary(root, "cells-mcp", "cells-mcp"), "task-worker"],
        env=settings(tmp, env, api),
        cwd=tmp,
    )
    try:
        send, proc = open_mcp(submitter="agent-planner")
        for n in range(5, 9):
            result = call(n, "cell_task_status", task_id=task, wait_seconds=15)
            if result["state"] not in ("queued", "running"):
                break
        assert result["state"] == "succeeded" and result["cleanup"] == "verified", (
            result["state"],
            result["cleanup"],
            (result.get("report") or {}).get("failure"),
        )
        report = result["report"]
        assert report["plan_sha256"] == plan["plan_sha256"] and not report["missing"]
        (step,) = report["steps"]
        assert step["script"] == "verify-planner.sh" and step["exit_code"] == 0
        (artifact,) = report["artifacts"]
        assert artifact["name"] == "plan.json"
        data = artifact["text"].encode()
        assert (
            len(data) == artifact["size"]
            and hashlib.sha256(data).hexdigest() == artifact["sha256"]
        )
        value = json.loads(data)
        assert (
            value["status"] == "placeable"
            and value["plan"]["proposed_host"] == "coder-02"
        )
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
        source = Path(os.environ["CELLS_TEST_PLANNER"]) / "source.tar.gz"
        chunks = (source.stat().st_size + 49151) // 49152
        uploads = sql(
            "SELECT count(*), count(*) FILTER (WHERE state='ok' AND octet_length(put_digest)=32)"
            " FROM operations WHERE actor='work-runner' AND verb='put'"
        )
        assert chunks > 1 and uploads == f"{chunks}|{chunks}", uploads
        print(
            "PASS: real offline planner, pinned project digest, disconnected submission, verified plan.json and cleanup on simulated worker."
        )
    finally:
        stop(executor)
        stop(proc)
