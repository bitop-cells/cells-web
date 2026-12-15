"""Exercise signed runner policy against an isolated ARM64 guest."""

from contextlib import closing
import secrets
import time

from playwright.sync_api import sync_playwright

from compute_fixture import (
    EXPECTED_TOOLS, _Client, _assert_cells_match, _hybrid, _mkdir_private, _wait_for_status,
)
from firecracker.client import exchange, machine
from policy.stack import RUNNER, change, request, target


class PolicyWorker:
    """Forward ordinary commands unchanged and mirror confirmed transitions for list."""

    def __init__(self, cleanup, lab):
        self.host = cleanup.enter_context(machine(lab, lifecycle=True))
        self.record = None
        self.launches = 0

    def handle(self, op, args, cells):
        assert op in {"run", "status", "exec", "stop", "start", "delete"}, op
        assert args[0] == op and "member-v1" not in args
        if op == "run":
            self.launches += 1
        reply = exchange(self.host, args, timeout=35)
        if "error" in reply:
            return None, "supervisor refused request"
        if op in {"run", "stop", "start"}:
            assert reply["image"] == "ubuntu:24.04" and reply["network"] == "none"
            cells[reply["id"]] = self.record = reply
        elif op == "delete":
            assert reply["id"] == self.record["id"] and reply["state"] == "deleted"
            assert reply["disk_removed"] is True and reply["unit_removed"] is True
            del cells[reply["id"]]
            self.record = None
        return reply, None


def verify_guest(tmp, portal, open_mcp, sql, worker, api, curl, restart):
    _, pin, enter, _ = portal
    spec = {"class": "nano", "image": "ubuntu", "ttl": 300, "arch": "arm64", "network": "isolated"}

    def wait_for_worker():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            code, hosts = _hybrid(curl, tmp, api, "fleet-one", "GET", "/v1/hosts")
            assert code == 200 and len(hosts) == 1
            if hosts[0].get("accepting") is True:
                return
            time.sleep(0.2)
        raise AssertionError("ARM64 worker did not register")

    with (
        sync_playwright() as pw,
        pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin]) as browser,
        closing(browser.new_context()) as context,
        closing(_Client(*open_mcp(compute=_mkdir_private(tmp / "policy-guest"), principal=RUNNER))) as runner,
    ):
        admin = enter(context, "one", ["cells-users", "cells-admins"])
        tools = runner.tools()
        assert len(tools) == 24 and {t["name"] for t in tools} == EXPECTED_TOOLS
        initial = request(admin)
        before = target(initial)
        assert (before["quota"], before["paused"], before["used"], before["revision"]) == (2, False, 0, 5)
        assert len(initial["history"]) == 5

        wait_for_worker()
        launched = runner.call("create_cell", request_id=secrets.token_hex(16), **spec)
        assert worker.launches == 1
        cid = launched["id"]

        def check_cell(result, state, generation):
            for row in (result, worker.record):
                _assert_cells_match(row, launched, state=state, generation=generation)

        def denied_launch():
            runner.call("create_cell", deny=True, request_id=secrets.token_hex(16), **spec)
            assert worker.launches == 1

        check_cell(launched, "running", 1)
        marker = secrets.token_hex(16)
        assert runner.run(cid, 1, "write-marker", f"printf '{marker}' > /work/marker") == ""
        review = request(admin)
        assert target(review) == dict(before, used=1)
        paused = request(admin, body=change(review, 1, True))
        assert target(paused) == dict(before, used=1, quota=1, paused=True, revision=6)
        assert paused["history"][1:] == initial["history"]

        restart(lambda roster: None)
        wait_for_worker()
        check_cell(_wait_for_status(runner, cid), "running", 1)
        current = request(admin)
        assert target(current) == target(paused) and current["history"] == paused["history"]
        denied_launch()
        assert runner.run(cid, 1, "read-paused", "cat /work/marker") == marker
        check_cell(runner.call("stop_cell", cell_id=cid, generation=1), "stopped", 1)
        assert target(request(admin)) == target(paused)
        assert sql("SELECT count(*) FROM assignments") == "1"
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "1"
        check_cell(runner.call("start_cell", cell_id=cid, generation=1), "running", 2)
        assert runner.run(cid, 2, "read-restarted", "cat /work/marker") == marker
        print("PASS signed pause survives restart, ARM64 guest retains disk and lease across ordinary stop/start")

        check_cell(runner.call("stop_cell", cell_id=cid, generation=2), "stopped", 2)
        assert runner.call("delete_cell", cell_id=cid, generation=2) == {
            "cell_id": cid, "disk_removed": True, "unit_removed": True,
        }
        assert worker.record is None and exchange(worker.host, ["list"], timeout=35) == []
        assert sql("SELECT count(*) FROM assignments") == "0"
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
        denied_launch()  # Quota is free, so the pause alone must prevent dispatch.
        review = request(admin)
        assert target(review) == dict(target(paused), used=0)
        assert review["history"] == paused["history"]
        event = review["history"][0]
        assert (event["runner"], event["by"], event["used"]) == (RUNNER, "fleet-one", 1)
        restored = request(admin, body=change(review, event["previous_quota"], event["previous_paused"]))
        assert target(restored) == dict(before, revision=7)
        assert restored["history"][1:] == paused["history"]
        assert sql("SELECT count(*) FROM runner_policy_events") == "7"
        print("PASS verified ARM64 deletion, quota release, paused admission with free capacity and reviewed restore")
