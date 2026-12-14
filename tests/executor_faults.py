"""Fault injection against disposable identities, SQL and worker processes only."""

from stack_binary import stack_binary
import contextlib
import threading
import json
import secrets
import select
import shutil
import socket
import subprocess as sp
import time


def relay(listener, api, interrupt=lambda: None, lose=None):
    # Gate one opaque mTLS connection at a time. No certificates, pins or
    # controller responses are changed. Hold the claim until the fault is set.
    client, _ = listener.accept()
    with client:
        interrupt()
        host, port = api.split(":")
        with socket.create_connection((host, int(port)), timeout=5) as server:
            while True:
                readable = select.select([client, server], [], [], 20 if lose is not None else 6)[0]
                assert readable, "fixture connection stalled"
                for stream in readable:
                    data = stream.recv(65536)
                    if not data:
                        return
                    if stream is server and lose is not None and lose.is_set():
                        lose.clear()
                        return  # discard the response on this connection only
                    (server if stream is client else client).sendall(data)


@contextlib.contextmanager
def lost_replies(api, worker, drops=None):
    # The simulated worker arms a drop before returning to the controller.
    # One serial MCP client, one opaque mTLS connection per HTTP request.
    worker.lose = threading.Event()
    worker.drops = drops or [("put", 0), ("put", 49152), ("get", 49152)]
    done = threading.Event()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()

        failures = []

        def forward():
            try:
                while not done.is_set():
                    if select.select([listener], [], [], 0.1)[0]:
                        relay(listener, api, lose=worker.lose)
            except Exception as error:
                failures.append(error)
                listener.close()

        thread = threading.Thread(target=forward, daemon=True)
        thread.start()
        try:
            yield "127.0.0.1:" + str(listener.getsockname()[1])
            assert thread.is_alive() and not worker.drops and not worker.lose.is_set()
        finally:
            done.set()
            thread.join(timeout=21)
            if failures:
                raise failures[0]
            assert not thread.is_alive()


def verify_faults(tmp, root, env, api, open_mcp, sql, stop):
    binary = stack_binary(root, "cells-mcp", "cells-mcp")
    source = tmp / "plan-one"
    wrong = tmp / "mismatched-plan"
    shutil.copytree(source, wrong)
    path = wrong / "project.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), revision="f" * 40)))
    for fault in ("startup", "denied", "storage", "claim"):
        journal = tmp / ("state-" + fault)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(8)
            conf = dict(
                env,
                CELLS_API_ADDRESS="127.0.0.1:" + str(listener.getsockname()[1]),
                CELLS_RUNNER_DIR=str(tmp / "builder"),
                CELLS_RUNNER_PRINCIPAL="builder",
                CELLS_PROJECT_DIR=str(wrong if fault == "denied" else source),
                CELLS_TASK_STATE_DIR=str(journal),
            )
            worker = sp.Popen([binary, "task-worker"], env=conf, cwd=tmp, stderr=sp.PIPE)
            try:
                if fault == "startup":
                    relay(listener, api, worker.terminate)
                    assert worker.wait(timeout=5) == 0
                    assert not select.select([listener], [], [], 0)[0]
                    continue
                relay(listener, api)  # /me
                relay(listener, api)  # denied or empty queue
                if fault == "storage":
                    journal.chmod(0o755)  # lose required privacy between polls
                if fault == "claim":
                    send, proc = open_mcp(submitter="agent-one")
                    info = send("tools/call", {"name": "cell_task_info", "arguments": {}}, 3)
                    task = secrets.token_hex(16)
                    args = dict(
                        task_id=task,
                        resources={"image": "ubuntu", "ttl": 300, "class": "micro"},
                        plan_sha256=info["result"]["structuredContent"]["plan_sha256"],
                    )
                    reply = send("tools/call", {"name": "submit_cell_task", "arguments": args}, 4)
                    assert reply["result"]["structuredContent"]["state"] == "queued"
                    proc.stdin.close()
                    assert proc.wait(timeout=5) == 0
                    # Force O_EXCL collision after startup recovery, before claim receipt.
                    marker = journal / ".task-worker.json"
                    relay(listener, api, lambda: marker.write_bytes(b"preserve"))
                    assert sql(f"SELECT state FROM tasks WHERE task_id='{task}'") == "running"
                    assert marker.read_bytes() == b"preserve"
                    assert not (journal / ("task-" + task)).exists()
                assert not select.select([listener], [], [], 3)[0], "unexpected subsequent claim"
                assert worker.poll() is None
                if fault == "storage":
                    journal.chmod(0o700)
                assert sp.run([binary, "task-ready"], env=conf, cwd=tmp,
                              stderr=sp.DEVNULL, timeout=4).returncode != 0
            finally:
                stop(worker)
            assert worker.returncode == 0
            errors = worker.stderr.read()
            if fault == "denied":
                assert b"Task grant denied or expired" in errors
            if fault == "claim":
                assert b"No launch attempted" in errors
            if fault == "storage":
                assert b"Claims paused" in errors
    assert sql("SELECT count(*) FROM tasks WHERE runner='builder' AND run_key IS NOT NULL") == "1"
    # The second runner is independent of the deliberately stranded claim.
    send, proc = open_mcp(submitter="agent-two")
    info = send("tools/call", {"name": "cell_task_info", "arguments": {}}, 3)
    task = secrets.token_hex(16)
    args = dict(
        task_id=task,
        resources={"image": "ubuntu", "ttl": 300, "class": "micro"},
        plan_sha256=info["result"]["structuredContent"]["plan_sha256"],
    )
    reply = send("tools/call", {"name": "submit_cell_task", "arguments": args}, 4)
    assert reply["result"]["structuredContent"]["state"] == "queued"
    conf = dict(
        env, CELLS_API_ADDRESS=api,
        CELLS_RUNNER_DIR=str(tmp / "builder-two"),
        CELLS_RUNNER_PRINCIPAL="builder-two",
        CELLS_PROJECT_DIR=str(tmp / "plan-two"),
        CELLS_TASK_STEP_SECONDS="11",
        CELLS_TASK_STATE_DIR=str(tmp / "state-timeout"),
    )
    worker = sp.Popen([binary, "task-worker"], env=conf, cwd=tmp)
    try:
        for n in range(5, 45):
            assert worker.poll() is None
            time.sleep(1)
            reply = send("tools/call", {"name": "cell_task_status", "arguments": {"task_id": task}}, n)
            result = reply["result"]["structuredContent"]
            if result["state"] not in ("queued", "running"):
                break
        assert result["state"] == "unconfirmed" and result["cleanup"] == "verified", result
        report = result["report"]
        assert report["failure"].startswith("Step deadline reached") and not report["artifacts"]
        step, = report["steps"]
        assert step["exit_code"] is None and step["log"].strip() == "started"
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
    finally:
        stop(worker)
        proc.stdin.close()
        proc.wait(timeout=5)
    print("PASS: 12-second script completed once, separate 11-second limit kept the tail and verified cleanup.")
    print("PASS: TERM during identity, denied grant, storage pause and post-claim park with no launch.")

    # Start a fresh task. Stop the running script, never launch the second
    # script and require real controller operation receipts for cleanup.
    send, proc = open_mcp(submitter="agent-two")
    task = secrets.token_hex(16)
    cancel = dict(task_id=task, allow_running=True)
    args["task_id"] = task
    reply = send("tools/call", {"name": "submit_cell_task", "arguments": args}, 3)
    assert reply["result"]["structuredContent"]["state"] == "queued"
    worker = sp.Popen([binary, "task-worker"], env=conf, cwd=tmp)
    try:
        for n in range(4, 45):
            time.sleep(0.25)
            assert worker.poll() is None
            reply = send("tools/call", {"name": "cell_task_status", "arguments": {"task_id": task}}, n)
            if reply["result"]["structuredContent"].get("live_log", "").strip() == "started":
                break
        else:
            raise AssertionError("no cancellable script")
        legacy = send("tools/call", {"name": "cancel_cell_task", "arguments": {"task_id": task}}, 45)
        assert "error" in legacy or legacy["result"].get("isError")
        for n in [46, 47]:
            ack = send("tools/call", {"name": "cancel_cell_task", "arguments": cancel}, n)["result"]["structuredContent"]
            assert "live_log" not in ack and ack["report"] is None
            assert ack["cancel_requested"] and ack["state"] in ("running", "cancelled")
        final = send("tools/call", {"name": "cell_task_status",
            "arguments": {"task_id": task, "wait_seconds": 15}}, 48)["result"]["structuredContent"]
        assert final["state"] == "cancelled" and final["cleanup"] == "verified", final
        assert "live_log" not in final and final["report"]["cancelled"]
        assert [s["script"] for s in final["report"]["steps"]] == ["prepare.sh"]
        assert not final["report"]["artifacts"]
        assert sum(bool(e.get("cancel_request")) for e in final["events"]) == 1
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
    finally:
        stop(worker)
        proc.stdin.close()
        proc.wait(timeout=5)
    print("PASS: explicit running stop, one request event, no later script, verified deletion.")
