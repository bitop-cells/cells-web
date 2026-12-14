"""Submit and quit. Only then start the separate executor and reconnect."""

from stack_binary import stack_binary

import hashlib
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
    (repo / "prepare.sh").write_text(
        "mkdir once\necho started\nsleep 12\necho 42 > actual.txt\necho finished\n"
    )
    (repo / "test.sh").write_text(
        'test "$(cat actual.txt)" = 42\necho "All checks passed" > ../report.txt\n'
    )
    sp.check_call([*git, "add", "prepare.sh", "test.sh"])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "task"])
    # Another project for the first member has its own credentials and plan.
    offline = ["observe-offline.sh", "verify-offline.sh"]
    for script in offline:
        (repo / script).write_bytes((root / "cells-mcp" / script).read_bytes())
    # The guest process and HTTP client share only container loopback.
    (repo / "service.sh").write_text(r"""exec perl -MIO::Socket::INET -e '
        alarm 50;
        my $s = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>3001,
            Proto=>"tcp", Listen=>1) or die;
        $|=1; print "fixture ready\n";
        my $client = $s->accept() or die;
        local $/="\r\n\r\n";
        die unless <$client> eq "GET / HTTP/1.0\r\n\r\n";
        print $client "HTTP/1.0 200 OK\r\nContent-Length: 15\r\n\r\nfixture service";
        close $client;
        sleep 40;
    '
""")
    (repo / "extended.sh").write_text(
        'echo "Extended lease passed" > ../report.txt\necho done\n'
    )
    sp.check_call([*git, "add", *offline, "service.sh", "extended.sh"])
    sp.check_call([*git, "commit", "--no-gpg-sign", "-qm", "offline checks"])
    for name in [
        "member-one",
        "member-two",
        "agent-one",
        "agent-two",
        "builder-two",
        "agent-three",
        "builder-three",
        "agent-four",
        "builder-four",
        "agent-five",
        "builder-five",
    ]:
        provision(name)
        role = {"member": "member", "agent": "submitter", "builder": "runner"}[
            name.split("-")[0]
        ]
        accounts[name] = dict(
            kind="user" if role == "member" else "service",
            role=role,
            quota=int(role == "runner"),
        )
    conflict = tmp / "plan-conflict"
    assert sp.run(
        [
            sys.executable, "-B", root / "cells-mcp/tools/prepare_project.py",
            "--repo", repo, "--revision", "HEAD", "--runner", "builder-five",
            "--service-port", "3001", "--max-lease-seconds", "7200",
            "--out", conflict, "--step", "extended.sh", "--include", "extended.sh",
            "--artifact", "report.txt",
        ],
        capture_output=True,
    ).returncode != 0 and not conflict.exists()
    grants = []
    for suffix, runner in [
        ("one", "builder"),
        ("two", "builder-two"),
        ("three", "builder-three"),
        ("four", "builder-four"),
        ("five", "builder-five"),
    ]:
        secondary = suffix == "three"
        extended = suffix == "five"
        steps = offline if secondary else ["prepare.sh", "test.sh"]
        if suffix == "four":
            steps = ["service.sh"]
        elif extended:
            steps = ["extended.sh"]
        directory = tmp / ("plan-" + suffix)
        sp.check_output(
            [
                sys.executable,
                "-B",
                root / "cells-mcp/tools/prepare_project.py",
                "--repo",
                repo,
                "--revision",
                "HEAD" if secondary or suffix in ("four", "five") else "HEAD~1",
                "--runner",
                runner,
                *(["--service-port", "3001"] if suffix == "four" else []),
                *(["--max-lease-seconds", "7200"] if extended else []),
                "--out",
                directory,
                *[item for step in steps for item in ("--step", step)],
                "--include",
                steps[0],
                "--artifact",
                "checks.txt" if secondary else "report.txt",
            ]
        )
        plan = json.loads(
            sp.check_output(
                [stack_binary(root, "cells-mcp", "cells-mcp"), "task-plan"],
                env=dict(
                    env, CELLS_PROJECT_DIR=str(directory), CELLS_RUNNER_PRINCIPAL=runner
                ),
            )
        )
        assert (plan.get("max_lease_seconds") == 7200) == extended
        assert ("service_port" in plan) == (suffix == "four")
        manifest = {k: plan[k] for k in ("revision", "sha256", "runner", "steps", "artifacts")}
        if "service_port" in plan:
            manifest["service_port"] = plan["service_port"]
        if "max_lease_seconds" in plan:
            manifest["max_lease_seconds"] = plan["max_lease_seconds"]
        digest = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
        assert plan["plan_sha256"] == digest
        plan["project"] = (
            "extended-lease"
            if extended
            else ("offline-observation" if secondary else "gateway-tests")
        )
        grants.append(
            dict(
                owner="member-one"
                if suffix in ("three", "four", "five")
                else "member-" + suffix,
                agent="agent-" + suffix,
                expires_at=int(time.time()) + (14400 if extended else 600),
                plan=plan,
            )
        )
    path = tmp / "grants.json"
    path.write_text(json.dumps(grants))
    env["CELLS_TASK_GRANTS"] = str(path)
    return grants[0]["plan"]


def verify_tasks(tmp, root, env, plan, api, open_mcp, sql, cleanup, stop, simulation):
    number = 2

    def call(name, args=None, error=False):
        nonlocal number
        number += 1
        r = send("tools/call", {"name": name, "arguments": args or {}}, number)
        if error:
            assert "error" in r or r["result"].get("isError"), r
            if isinstance(error, str):
                assert error in json.dumps(r), r
            return
        assert "structuredContent" in r.get("result", {}), r
        return r["result"]["structuredContent"]

    hidden = "Task unavailable for this account."
    wrong_digest = "Project digest or runner resources rejected"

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
    call("cell_task_status", {"task_id": task}, error=hidden)
    call("cancel_cell_task", {"task_id": task, "allow_running": True}, error=hidden)
    call("cancel_cell_task", {"task_id": task}, error=hidden)
    close()
    # Prove a second approved project can share a human owner without
    # giving either submitter read, launch or stop access to its sibling.
    from executor_faults import lost_replies

    send, proc = open_mcp(submitter="agent-three")
    other_plan = call("cell_task_info")
    assert other_plan["runner"] == "builder-three"
    assert other_plan["revision"] != plan["revision"]
    assert call("list_cell_tasks") == {"tasks": []}
    call("cell_task_status", {"task_id": task}, error=hidden)
    call("cancel_cell_task", {"task_id": task, "allow_running": True}, error=hidden)
    other = secrets.token_hex(16)
    call("submit_cell_task", dict(args, task_id=other), error=wrong_digest)
    second = dict(args, task_id=other, plan_sha256=other_plan["plan_sha256"])
    assert call("submit_cell_task", second)["state"] == "queued"
    close()
    send, proc = open_mcp(submitter="agent-one")
    call("submit_cell_task", dict(second, task_id=secrets.token_hex(16)), error=wrong_digest)
    call("cell_task_status", {"task_id": other}, error=hidden)
    call("cancel_cell_task", {"task_id": other, "allow_running": True}, error=hidden)
    assert call("list_cell_tasks", {"before": other}) == {"tasks": []}
    assert len(call("list_cell_tasks")["tasks"]) == 2
    close()
    binary = stack_binary(root, "cells-mcp", "cells-mcp")
    journal = tmp / "executor"
    worker_env = dict(
        env,
        CELLS_API_ADDRESS=api,
        CELLS_RUNNER_DIR=str(tmp / "builder"),
        CELLS_RUNNER_PRINCIPAL="builder",
        CELLS_PROJECT_DIR=str(tmp / "plan-one"),
        CELLS_TASK_STATE_DIR=str(journal),
        CELLS_TASK_STEP_SECONDS="13",
    )

    def ready():
        return sp.run(
            [binary, "task-ready"], env=worker_env, cwd=tmp,
            stderr=sp.DEVNULL, timeout=4
        ).returncode == 0

    def launch():
        worker = sp.Popen([binary, "task-worker"], env=worker_env, cwd=tmp)
        cleanup.callback(stop, worker)
        return worker

    assert not ready()
    worker = launch()
    deadline = time.monotonic() + 35
    pending = journal / ".task-worker.json"
    while time.monotonic() < deadline:
        assert worker.poll() is None, "task executor exited"
        if pending.exists() and ready():
            break
        time.sleep(0.05)
    else:
        raise AssertionError("worker never claimed the task")
    worker.terminate()
    send, proc = open_mcp(submitter="agent-one")
    call("cell_task_status", dict(task_id=task, wait_seconds=16), error=True)
    call("cancel_cell_task", dict(task_id=task, wait_seconds=1), error=True)
    observed = call("cell_task_status", dict(task_id=task, wait_seconds=7, metadata_only=True))
    assert observed["state"] == "running" and observed["step"] in (None, "prepare.sh")
    assert observed["report"] is None and observed["report_omitted"] is False
    assert "live_log" not in observed
    live = call("cell_task_status", {"task_id": task})
    assert live["state"] == "running" and live["step"] == "prepare.sh", live["state"]
    assert live["live_log"].strip() == "started"
    assert "service" not in live and "service" not in observed
    assert all("live_log" not in item for item in call("list_cell_tasks")["tasks"])
    assert all("live_log" not in event for event in live["events"])
    close()
    send, proc = open_mcp(submitter="agent-two")
    call("cell_task_status", {"task_id": task}, error=hidden)
    call("cancel_cell_task", {"task_id": task, "allow_running": True}, error=hidden)
    close()
    assert worker.wait(timeout=35) == 0, "SIGTERM interrupted a running task"
    assert not pending.exists() and not ready()
    assert (journal / ("task-" + task) / "cleanup.json").exists()
    assert sorted(p.name for p in (tmp / "plan-one").iterdir()) == [
        "project.json", "source.tar.gz"
    ]
    restarted = launch()
    deadline = time.monotonic() + 15
    while not ready():
        assert restarted.poll() is None and time.monotonic() < deadline
        time.sleep(0.1)
    stop(restarted)
    assert restarted.returncode == 0 and not ready()
    print("PASS: supervised executor drained its claim, preserved cleanup and restarted without replay.")
    send, proc = open_mcp(submitter="agent-one")
    meta = call("cell_task_status", dict(task_id=task, wait_seconds=15, metadata_only=True))
    assert meta["state"] == "succeeded" and meta["cleanup"] == "verified"
    assert meta["report"] is None and meta["report_omitted"] is True
    assert "All checks passed" not in json.dumps(meta)
    detail = call("cell_task_status", {"task_id": task})
    assert "live_log" not in detail
    assert sql("SELECT count(*) FROM tasks WHERE live_log IS NOT NULL") == "0"
    print("PASS: scoped live script output, no list, history or metadata leak, cleared on finish.")
    assert "report_omitted" not in detail
    print("PASS: bounded MCP status wait, metadata-only report omission and reconnect.")
    assert detail["state"] == "succeeded" and detail["cleanup"] == "verified", detail
    assert detail["report"]["artifacts"][0]["text"] == "All checks passed\n"
    assert detail["report"]["steps"][0]["log"].strip().endswith("finished")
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
    # The first worker has already polled again on restart.
    assert sql(f"SELECT state FROM tasks WHERE task_id='{other}'") == "queued"
    with lost_replies(api, simulation, [("put", 0), ("get", 0)]) as address:
        config = dict(
            worker_env, CELLS_API_ADDRESS=address,
            CELLS_RUNNER_DIR=str(tmp / "builder-three"),
            CELLS_RUNNER_PRINCIPAL="builder-three",
            CELLS_PROJECT_DIR=str(tmp / "plan-three"),
            CELLS_TASK_STATE_DIR=str(tmp / "journal-three"),
            CELLS_TASK_STEP_SECONDS="30",
        )
        executor = sp.Popen([binary, "task-worker"], env=config, cwd=tmp)
        cleanup.callback(stop, executor)
        send, proc = open_mcp(submitter="agent-three")
        try:
            for _ in range(4):
                outcome = call("cell_task_status", dict(task_id=other, wait_seconds=15))
                if outcome["state"] not in ("queued", "running"):
                    break
            assert outcome["state"] == "succeeded" and outcome["cleanup"] == "verified"
            report = outcome["report"]
            assert report["plan_sha256"] == other_plan["plan_sha256"]
            assert [s["exit_code"] for s in report["steps"]] == [0, 0]
            assert report["steps"][0]["log"].splitlines() == ["Observation started", "Observation complete"]
            assert report["artifacts"][0]["text"] == "SHA-256 and gzip round-trip passed.\n"
            assert [t["task_id"] for t in call("list_cell_tasks")["tasks"]] == [other]
        finally:
            close()
            stop(executor)
        assert executor.returncode == 0
    assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
    assert sql("SELECT count(*) FROM operations WHERE actor='builder-three' AND verb='put'") == "1"
    assert sql("SELECT count(*) FROM operations WHERE actor='builder-three' AND verb='get'") == "2"
    intent = json.loads((tmp / "journal-three" / ("task-" + other) / "intent.json").read_text())
    put, = intent["upload"]
    get = intent["downloads"][0][0]
    retry = hashlib.sha256(f"cells/get-retry/v1/{get}".encode()).hexdigest()[:32]
    assert sql(f"SELECT count(*) FROM operations WHERE actor='builder-three' AND verb='put' AND state='ok' AND octet_length(put_digest)=32 AND request_id='{put}'") == "1"
    assert sql(f"SELECT count(*) FROM operations WHERE actor='builder-three' AND verb='get' AND state='ok' AND request_id IN ('{get}','{retry}')") == "2"
    send, proc = open_mcp(submitter="agent-one")
    call("cell_task_status", {"task_id": other}, error=hidden)
    close()
    print("PASS: separate plans for one member, cross-project denial and supervised transfer recovery.")
    # The other project is running for the same member. Only its own
    # submitter can observe output and request a stop.
    interrupted = secrets.token_hex(16)
    send, proc = open_mcp(submitter="agent-three")
    assert call("submit_cell_task", dict(second, task_id=interrupted))["state"] == "queued"
    executor = sp.Popen([binary, "task-worker"], env=dict(config, CELLS_API_ADDRESS=api), cwd=tmp)
    cleanup.callback(stop, executor)
    try:
        until = time.monotonic() + 12
        while time.monotonic() < until:
            observed = call("cell_task_status", {"task_id": interrupted})
            if (observed.get("live_log") or "").strip() == "Observation started":
                break
            assert executor.poll() is None
            time.sleep(0.25)
        else:
            raise AssertionError("missing observation output")
        close()
        send, proc = open_mcp(submitter="agent-one")
        cancel = dict(task_id=interrupted, allow_running=True)
        call("cell_task_status", {"task_id": interrupted}, error=hidden)
        call("cancel_cell_task", cancel, error=hidden)
        close()
        send, proc = open_mcp(submitter="agent-three")
        assert call("cancel_cell_task", cancel)["cancel_requested"]
        final = call("cell_task_status", dict(task_id=interrupted, wait_seconds=15))
        assert final["state"] == "cancelled" and final["cleanup"] == "verified"
        assert final["report"]["cancelled"] and not final["report"]["artifacts"]
        assert [s["script"] for s in final["report"]["steps"]] == ["observe-offline.sh"]
        assert not any(e["step"] == "verify-offline.sh" for e in final["events"])
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
    finally:
        close()
        stop(executor)
    print("PASS: same-owner sibling denied active output and stop, original agent stopped before verification.")
    return task, other

def verify_service(tmp, root, env, api, open_mcp, sql, stop, other, simulation, inventory, check_console):
    """Real HTTP inside an isolated container, with a simulated worker and no TAP."""
    send, proc = open_mcp(submitter="agent-four")
    number = 2

    def call(name, args, refused=False):
        nonlocal number
        for attempt in range(4):
            number += 1
            r = send("tools/call", {"name": name, "arguments": args}, number)
            if refused:
                assert "error" in r or r["result"].get("isError"), r
                return
            result = r["result"]
            if not result.get("isError"):
                return result["structuredContent"]
            # Only this explicit pre-dispatch refusal leaves the GET unused.
            busy = "Worker busy before dispatch. The request was unused. Try again after a short delay."
            assert name == "fetch_task_service" and result["content"] == [
                {"type": "text", "text": busy}
            ] and attempt < 3
            time.sleep(0.35)

    def check_inventory(query, access=None):
        snapshot = inventory()
        assert set(snapshot) == {"observed_at", "services"}
        assert abs(time.time() - snapshot["observed_at"]) < 10
        detail = call("cell_task_status", query)
        metadata = call("cell_task_status", dict(query, metadata_only=True))
        assert "live_log" not in metadata and metadata["report"] is None
        listed = call("list_cell_tasks", {})["tasks"]
        assert any(t["task_id"] == query["task_id"] for t in listed)
        assert all("service" not in t for t in listed)
        if access is None:
            assert snapshot["services"] == []
            assert "service" not in detail and "service" not in metadata
            return
        cid, expiry = sql(
            "SELECT cell_id, floor(extract(epoch FROM started_at))::bigint + 300 "
            "FROM operations WHERE verb='run' AND actor='builder-four' ORDER BY seq DESC LIMIT 1"
        ).split("|")
        hint = dict(port=3001, access=access, expires_at=int(expiry))
        assert snapshot["services"] == [dict(hint, cell_id=cid, host="worker")]
        assert detail["service"] == metadata["service"] == hint
        return cid

    worker = None
    simulation.expect_service = True
    try:
        tools = send("tools/list", {}, 2)["result"]["tools"]
        assert "fetch_task_service" in [t["name"] for t in tools]
        plan = call("cell_task_info", {})
        assert plan["service_port"] == 3001
        task = secrets.token_hex(16)
        query = {"task_id": task}
        fetch = "fetch_task_service"
        call(fetch, {"task_id": other}, True)
        call("cell_task_status", {"task_id": other}, True)
        queued = call(
            "submit_cell_task",
            dict(
                query,
                plan_sha256=plan["plan_sha256"],
                resources={"class": "micro", "image": "ubuntu", "ttl": 300},
            ),
        )
        call(fetch, query, True)
        assert "service" not in queued
        check_inventory(query)
        config = dict(
            env,
            CELLS_API_ADDRESS=api,
            CELLS_RUNNER_DIR=str(tmp / "builder-four"),
            CELLS_RUNNER_PRINCIPAL="builder-four",
            CELLS_PROJECT_DIR=str(tmp / "plan-four"),
            CELLS_TASK_STATE_DIR=str(tmp / "journal-four"),
            CELLS_TASK_STEP_SECONDS="60",
        )
        worker = sp.Popen(
            [stack_binary(root, "cells-mcp", "cells-mcp"), "task-worker"],
            env=config,
            cwd=tmp,
        )

        def ready(query):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if "fixture ready" in (
                    call("cell_task_status", query).get("live_log") or ""
                ):
                    return
                assert worker.poll() is None
                time.sleep(0.35)
            raise AssertionError("no service window")

        def cancel(query):
            result = call("cancel_cell_task", dict(query, allow_running=True))
            assert result["cancel_requested"] and "service" not in result
            check_inventory(query)
            call(fetch, query, True)
            state = call("cell_task_status", dict(query, wait_seconds=15))
            assert "service" not in state
            assert state["state"] == "cancelled" and state["cleanup"] == "verified", (
                state
            )
            call(fetch, query, True)

        ready(query)
        check_inventory(query, "unused")
        assert simulation.fetches == 0
        # Only the task ID is caller-supplied, even for the approved port.
        for override in (
            {"port": 8080}, {"port": 8081}, {"port": 3001},
            {"path": "/other"}, {"method": "POST"}, {"host": "other"},
        ):
            call(fetch, {**query, **override}, True)
        check_inventory(query, "unused")
        assert simulation.fetches == 0
        response = call(fetch, query)
        assert response == dict(
            query,
            plan_sha256=plan["plan_sha256"],
            port=3001,
            untrusted_text="fixture service",
        )
        cid = check_inventory(query, "consumed")
        call(fetch, query, True)
        check_console(task, cid, revoked=False)
        cancel(query)
        check_console(task, cid, revoked=True)

        # This task still has an unused request at the point of revocation.
        second = dict(task_id=secrets.token_hex(16))
        call(
            "submit_cell_task",
            dict(
                second,
                plan_sha256=plan["plan_sha256"],
                resources={"class": "micro", "image": "ubuntu", "ttl": 300},
            ),
        )
        ready(second)
        check_inventory(second, "unused")
        cancel(second)
        check_inventory(second)
        assert simulation.fetches == 1
        assert (
            sql("SELECT actor,state FROM operations WHERE verb='task-service'")
            == "agent-four|ok"
        )
        assert (
            sql("SELECT state FROM activity WHERE verb='task-service' ORDER BY cursor")
            == "dispatched\nok"
        )
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
        worker.terminate()
        assert worker.wait(timeout=6) == 0
        print("PASS: scoped task status discovers the same service window and withdraws it on cancel.")
        print("PASS: paired Chromium Services shows port 3001 consumed then revoked, with one recorded Agent GET and no body, owner or task ID.")
        print("PASS: manager inventory tracks unused, consumed and revoked access without a guest probe.")
        print(
            "PASS: private task, one audited container HTTP GET / on port 3001, denied overrides, sibling, replay and unused access after cancellation, both deletions verified."
        )
    finally:
        if worker:
            stop(worker)
        proc.stdin.close()
        assert proc.wait(timeout=6) == 0
        simulation.expect_service = False


def verify_extended_lease(tmp, root, env, api, open_mcp, sql, stop, other, simulation):
    """Supervised 7200-second offline plan with network=none and short script."""
    binary = stack_binary(root, "cells-mcp", "cells-mcp")
    send, proc = open_mcp(submitter="agent-five")
    number = 2

    def call(name, args=None, refused=False):
        nonlocal number
        number += 1
        r = send("tools/call", {"name": name, "arguments": args or {}}, number)
        if refused:
            assert "error" in r or r["result"].get("isError"), r
            if isinstance(refused, str):
                assert refused in json.dumps(r), r
            return
        assert "structuredContent" in r.get("result", {}), r
        return r["result"]["structuredContent"]

    worker = None
    assert not simulation.expect_service
    simulation.expected_ttl = 7200
    launches_before = len(simulation.launches)
    try:
        tools = {t["name"]: t for t in send("tools/list", {}, 2)["result"]["tools"]}
        assert set(tools) == {
            "cell_task_info", "submit_cell_task", "cell_task_status",
            "list_cell_tasks", "cancel_cell_task",
        }
        ttl_schema = tools["submit_cell_task"]["inputSchema"]["properties"]["resources"]["properties"]["ttl"]
        assert ttl_schema["maximum"] == 7200
        plan = call("cell_task_info")
        assert plan["runner"] == "builder-five" and plan["project"] == "extended-lease"
        assert plan["max_lease_seconds"] == 7200 and "service_port" not in plan
        assert plan["steps"] == ["extended.sh"] and plan["artifacts"] == ["report.txt"]
        assert call("list_cell_tasks") == {"tasks": []}
        call("cell_task_status", {"task_id": other}, "Task unavailable for this account.")
        too_long = secrets.token_hex(16)
        call(
            "submit_cell_task",
            dict(
                task_id=too_long,
                plan_sha256=plan["plan_sha256"],
                resources={"class": "micro", "image": "ubuntu", "ttl": 7201},
            ),
            True,
        )
        assert sql(f"SELECT count(*) FROM tasks WHERE task_id='{too_long}'") == "0"
        task = secrets.token_hex(16)
        args = dict(
            task_id=task,
            plan_sha256=plan["plan_sha256"],
            resources={"class": "micro", "image": "ubuntu", "ttl": 7200},
        )
        for _ in range(2):
            queued = call("submit_cell_task", args)
            assert queued["state"] == "queued" and "service" not in queued
        journal = tmp / "journal-five"
        config = dict(
            env,
            CELLS_API_ADDRESS=api,
            CELLS_RUNNER_DIR=str(tmp / "builder-five"),
            CELLS_RUNNER_PRINCIPAL="builder-five",
            CELLS_PROJECT_DIR=str(tmp / "plan-five"),
            CELLS_TASK_STATE_DIR=str(journal),
            CELLS_TASK_STEP_SECONDS="7200",
        )
        worker = sp.Popen([binary, "task-worker"], env=config, cwd=tmp)
        for _ in range(4):
            outcome = call("cell_task_status", dict(task_id=task, wait_seconds=15))
            if outcome["state"] not in ("queued", "running"):
                break
            assert worker.poll() is None, "extended task worker exited"
        assert outcome["state"] == "succeeded" and outcome["cleanup"] == "verified", outcome
        assert "service" not in outcome and "live_log" not in outcome
        report = outcome["report"]
        assert report["plan_sha256"] == plan["plan_sha256"] and report["failure"] is None and not report["missing"], report
        assert [s["exit_code"] for s in report["steps"]] == [0]
        assert report["steps"][0]["script"] == "extended.sh" and report["steps"][0]["log"].strip() == "done"
        assert report["artifacts"][0]["text"] == "Extended lease passed\n"
        assert outcome["events"][0]["state"] == "queued" and outcome["events"][-1]["cleanup"] == "verified"
        assert call("submit_cell_task", args) == outcome
        assert [t["task_id"] for t in call("list_cell_tasks")["tasks"]] == [task]
        worker.terminate()
        assert worker.wait(timeout=10) == 0
        worker = None
        assert not (journal / ".task-worker.json").exists()
        assert (journal / ("task-" + task) / "cleanup.json").exists()
        intent = json.loads((journal / ("task-" + task) / "intent.json").read_text())
        assert intent["step_seconds"] == 7200 and intent["resources"]["ttl"] == 7200
        assert intent["project"]["max_lease_seconds"] == 7200 and "service_port" not in intent["project"]
        # Restarting the worker after completion must not duplicate the launch.
        worker = sp.Popen([binary, "task-worker"], env=config, cwd=tmp)
        deadline = time.monotonic() + 15
        while sp.run([binary, "task-ready"], env=config, cwd=tmp, stderr=sp.DEVNULL, timeout=4).returncode != 0:
            assert worker.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        worker.terminate()
        assert worker.wait(timeout=10) == 0
        worker = None
        launched = simulation.launches[launches_before:]
        assert len(launched) == 1, launched
        assert launched[0]["--ttl"] == "7200" and launched[0]["--network"] == "none"
        assert sql(f"SELECT (resources->>'ttl')::int, cooperative FROM tasks WHERE task_id='{task}'") == "7200|t"
        assert sql("SELECT count(*) FROM tasks WHERE runner='builder-five'") == "1"
        assert sql("SELECT count(*) FROM operations WHERE actor='builder-five' AND verb='run' AND state='ok'") == "1"
        assert sql("SELECT count(*) FROM operations WHERE actor='builder-five' AND verb='delete' AND state='ok'") == "1"
        assert sql("SELECT count(*) FROM assignments") == "0"
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
        print("PASS: extended-lease offline plan, 7201 refusal, supervised 7200 network-none launch, verified cleanup and no duplicate.")
    finally:
        if worker:
            stop(worker)
        proc.stdin.close()
        assert proc.wait(timeout=6) == 0
        simulation.expected_ttl = 300
