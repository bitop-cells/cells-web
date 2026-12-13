"""Submit and quit. Only then start the separate executor and reconnect."""

import json
import secrets
import subprocess as sp
import sys
import time


def prepare(tmp, root, env, accounts, provision):
    repo = tmp / "task-source"
    repo.mkdir()
    git = [
        "git",
        "-C",
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    sp.check_call([*git, "init", "-q"])
    (repo / "prepare.sh").write_text("echo 42 > actual.txt\n")
    (repo / "test.sh").write_text(
        'test "$(cat actual.txt)" = 42\necho "All checks passed" > ../report.txt\n'
    )
    sp.check_call([*git, "add", "prepare.sh", "test.sh"])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "task"])
    for name in ["member-one", "member-two", "agent-one", "agent-two", "builder-two"]:
        provision(name)
        role = {"member": "member", "agent": "submitter", "builder": "runner"}[
            name.split("-")[0]
        ]
        accounts[name] = dict(
            kind="user" if role == "member" else "service",
            role=role,
            quota=int(role == "runner"),
        )
    grants = []
    for suffix, runner in [("one", "builder"), ("two", "builder-two")]:
        directory = tmp / ("plan-" + suffix)
        sp.check_output(
            [
                sys.executable,
                "-B",
                root / "cells-mcp/tools/prepare_project.py",
                "--repo",
                repo,
                "--revision",
                "HEAD",
                "--runner",
                runner,
                "--out",
                directory,
                "--step",
                "prepare.sh",
                "--step",
                "test.sh",
                "--include",
                "prepare.sh",
                "--artifact",
                "report.txt",
            ]
        )
        plan = json.loads(
            sp.check_output(
                [root / "cells-mcp/target/debug/cells-mcp", "task-plan"],
                env=dict(
                    env, CELLS_PROJECT_DIR=str(directory), CELLS_RUNNER_PRINCIPAL=runner
                ),
            )
        )
        plan["project"] = "gateway-tests"
        grants.append(
            dict(
                owner="member-" + suffix,
                agent="agent-" + suffix,
                expires_at=int(time.time()) + 600,
                plan=plan,
            )
        )
    path = tmp / "grants.json"
    path.write_text(json.dumps(grants))
    env["CELLS_TASK_GRANTS"] = str(path)
    return grants[0]["plan"]


def verify_tasks(tmp, root, env, plan, api, open_mcp, sql, cleanup, stop):
    number = 2

    def call(name, args=None, error=False):
        nonlocal number
        number += 1
        r = send("tools/call", {"name": name, "arguments": args or {}}, number)
        if error:
            assert "error" in r or r["result"].get("isError"), r
            return
        assert "structuredContent" in r.get("result", {}), r
        return r["result"]["structuredContent"]

    def close():
        proc.stdin.close()
        assert proc.wait(timeout=6) == 0

    send, proc = open_mcp(submitter="agent-one")
    assert {t["name"] for t in send("tools/list", {}, 2)["result"]["tools"]} == {
        "cell_task_info",
        "submit_cell_task",
        "cell_task_status",
        "list_cell_tasks",
        "cancel_cell_task",
    }
    assert call("cell_task_info") == plan
    task = secrets.token_hex(16)
    args = dict(
        task_id=task,
        plan_sha256=plan["plan_sha256"],
        resources={"class": "micro", "image": "ubuntu", "ttl": 300},
    )
    call("submit_cell_task", dict(args, owner="member-two"), error=True)
    call("submit_cell_task", dict(args, plan_sha256="0" * 64), error=True)
    for _ in range(2):
        assert call("submit_cell_task", args)["state"] == "queued"
    cancelled = secrets.token_hex(16)
    assert call("submit_cell_task", dict(args, task_id=cancelled))["state"] == "queued"
    assert call("cancel_cell_task", {"task_id": cancelled})["state"] == "cancelled"
    close()
    send, proc = open_mcp(submitter="agent-two")
    assert call("list_cell_tasks") == {"tasks": []}
    call("cell_task_status", {"task_id": task}, error=True)
    call("cancel_cell_task", {"task_id": task}, error=True)
    close()
    worker = sp.Popen(
        [root / "cells-mcp/target/debug/cells-mcp", "task-worker"],
        cwd=tmp,
        env=dict(
            env,
            CELLS_API_ADDRESS=api,
            CELLS_RUNNER_DIR=str(tmp / "builder"),
            CELLS_RUNNER_PRINCIPAL="builder",
            CELLS_PROJECT_DIR=str(tmp / "plan-one"),
        ),
    )
    cleanup.callback(stop, worker)
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        assert worker.poll() is None, "task executor exited"
        state = sql(f"select state from tasks where task_id='{task}'")
        if state not in ("queued", "running"):
            break
        time.sleep(0.2)
    assert state == "succeeded", state
    stop(worker)
    send, proc = open_mcp(submitter="agent-one")
    detail = call("cell_task_status", {"task_id": task})
    assert detail["state"] == "succeeded" and detail["cleanup"] == "verified", detail
    assert detail["report"]["artifacts"][0]["text"] == "All checks passed\n"
    assert detail["report_expired"] is False
    assert [e["state"] for e in detail["events"]][0] == "queued"
    assert detail["events"][-1]["cleanup"] == "verified"
    assert call("submit_cell_task", args) == detail
    assert len(call("list_cell_tasks")["tasks"]) == 2
    assert call("list_cell_tasks", {"before": cancelled})["tasks"][0]["task_id"] == task
    call("list_cell_tasks", {"before": "../other"}, error=True)
    assert sql("SELECT count(*) FROM tasks WHERE run_key IS NOT NULL") == "1"
    assert (
        sql("SELECT count(*) FROM task_events WHERE actor='builder' AND step='test.sh'")
        == "2"
    )
    assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
    close()
    print(
        "PASS: submitter disconnected before executor launch, queued cancel, owner isolation, audit, replay, report and cleanup."
    )
    return task
