"""Signed member activity for a disposable Ubuntu Firecracker Cell."""

from contextlib import closing
import json
import secrets
import time

from playwright.sync_api import expect, sync_playwright

from compute_fixture import _Client, _assert_cells_match, _cell_core, _mkdir_private
from firecracker.client import exchange
from terminal_worker import TerminalWorker
from workspace_insights import COUNTERS, LEDGER, OTHER, RUNNER


class StatsWorker(TerminalWorker):
    """Boot and measure the VM. Commands and file transfers stay in the fixture."""

    def __init__(self, cleanup, lab):
        super().__init__(None, None, cleanup, lab, firecracker=True)
        self.samples = []

    def handle(self, op, args, cells):
        if op not in ("stats", "tty"):
            return super().handle(op, args, cells)
        self.ops.append(op)
        if op == "tty":
            return None, "terminal disabled"
        if len(args) != 3 or not isinstance(args[1], str):
            return None, "invalid stats target"
        cid = args[1].partition("@")[0]
        record = cells.get(cid)
        if (cid not in self.processes or not record or record["state"] != "running"
                or args != ["stats", f"{cid}@{record['generation']}", "bounded-v1"]
                or record["expires_at"] <= time.time()):
            return None, "invalid stats target"
        sample = exchange(self.host, args)
        if "error" in sample:
            return None, "host stats unavailable"
        self.samples.append(sample)
        return sample, None


def verify_guest(tmp, portal, open_mcp, sql, worker, replace_link):
    origin, pin, enter = portal
    key, secret = secrets.token_hex(16), secrets.token_hex(16)
    private = (key, secret, "private-command", "private.txt", "task_owner", "request_id")

    def redacted(text, *extra):
        assert all(s not in text for s in (*private, *extra)), "private activity data exposed"

    def denied(page, runner):
        expect(page.locator(".owner-node")).to_contain_text(runner)
        expect(page.locator(".cell-node")).to_have_count(0)
        before = worker.ops.count("stats")
        status, body = page.evaluate("""async id => {
            const signal = AbortSignal.timeout(6000);
            const {csrf} = await (await fetch('/api/session', {signal})).json();
            const r = await fetch('/api/workspace', {signal, redirect:'error', headers:{
                'X-Cells-CSRF':csrf, 'X-Cells-View':'insights', 'X-Cells-Cell':id}});
            return [r.status, await r.text()];
        }""", cid)
        assert status == 404 and worker.ops.count("stats") == before
        redacted(body, cid, name, RUNNER, "member-one")
        redacted(page.content(), cid, name)

    def activity(state, generation, labels):
        ledger, ops = sql(LEDGER), len(worker.ops)
        node = owner.locator(".cell-node").filter(has_text=name)
        panel = owner.get_by_role("region", name="Cell activity")
        close = owner.get_by_role("button", name="Close Cell details")
        refresh = owner.get_by_role("button", name="Refresh workspace")
        # Inventory and stats share an idle worker slot. Reopen on a fresh
        # observation, allowing the two-second stats throttle to elapse.
        for _ in range(6):
            with owner.expect_response(origin + "/api/workspace"):
                refresh.click()
            expect(refresh).to_be_enabled()
            if not node.get_by_text(state.title(), exact=True).is_visible():
                owner.wait_for_timeout(500)
                continue
            before = len(worker.samples)
            with owner.expect_response(lambda r: r.url == origin + "/api/workspace"
                                       and r.request.headers.get("x-cells-view") == "insights") as read:
                node.click()
            response = read.value
            assert response.status == 200 and response.request.method == "GET"
            assert response.request.headers["x-cells-cell"] == cid
            body = response.text()
            redacted(body, "member-one", "fleet-one", response.request.headers["x-cells-csrf"])
            data = json.loads(body)
            assert (data["agent"], data["cell_id"], data["name"]) == (RUNNER, cid, name)
            metrics = data["metrics"]
            if state == "stopped" or metrics is not None:
                break
            close.click()
            owner.wait_for_timeout(2100)
        else:
            raise AssertionError(("no current activity", state, generation))

        expect(panel.get_by_role("heading", name="Operation log")).to_be_visible()
        events = data["events"]
        assert all(set(e) == {"at", "verb", "state"} and e["state"] == "ok" for e in events)
        # Match newest first, allowing additional Ubuntu quiesce commands.
        expect(panel.locator("li strong:visible")).to_contain_text(labels)
        expect(panel.locator("li span:visible")).to_have_text(["Confirmed"] * len(events))
        if state == "stopped":
            assert metrics is None and "stats" not in worker.ops[ops:]
            expect(panel.get_by_text("Cell stopped. No live measurements.")).to_be_visible()
            expect(panel.locator(".resource-grid")).to_have_count(0)
        else:
            assert len(worker.samples) > before
            raw = worker.samples[-1]
            assert (raw["id"], raw["name"], raw["state"]) == (cid, name, state)
            assert raw["generation"] == metrics["generation"] == generation
            assert raw["expires_at"] == metrics["expires_at"] == launched["expires_at"]
            assert all(type(raw[k]) is int and raw[k] > 0 and raw[k] == metrics[k] for k in COUNTERS)
            values = owner.evaluate("""([cpu, bytes, tasks]) => {
                const fmt = n => n < .01 ? '<0.01' : n.toLocaleString(undefined, {maximumFractionDigits:2});
                return [fmt(cpu / 1e9) + ' s', fmt(bytes / 1048576) + ' MiB', tasks.toLocaleString()];
            }""", [raw[k] for k in COUNTERS])
            grid = panel.locator(".resource-grid")
            expect(grid).to_be_visible()
            expect(grid.locator("span")).to_have_text(["CPU time", "Memory", "Tasks"])
            expect(grid.locator("strong:visible")).to_have_text(values)
            expect(panel).to_contain_text(f"Generation {generation}")
        redacted(owner.content())
        close.click()
        assert sql(LEDGER) == ledger and set(worker.ops[ops:]) <= {"stats", "status"}
        return metrics

    directory = _mkdir_private(tmp / "compute-one-guest-insights")
    with (
        closing(_Client(*open_mcp(compute=directory, principal=RUNNER))) as client,
        sync_playwright() as pw,
        pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin]) as browser,
    ):
        spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
        client.wait_for_fit(spec, time.monotonic() + 30)
        launched = client.call("create_cell", request_id=key, network="isolated", **spec)
        cid = launched["id"]
        try:
            _cell_core(launched)
            assert (launched["state"], launched["generation"]) == ("running", 1)
            assert launched["max_run_seconds"] == spec["ttl"]
            name = worker.guests[cid]["record"]["name"]
            target = dict(cell_id=cid, generation=1)
            assert client.run(cid, 1, "private-command", "echo " + secret) == secret
            client.call("upload_file", **target, command_id="upload", name="private.txt", data=secret)
            assert client.call("download_file", **target, name="private.txt")["untrusted_text"] == secret
            history = ["Download", "Upload", "Command", "Launch"]

            other = enter(browser, "two", ["cells-users", "cells-operators"])
            denied(other, OTHER)
            owner = enter(browser, "one", ["cells-users"])
            first = activity("running", 1, history)
            replace_link()
            fresh = activity("running", 1, history)
            assert fresh["cpu_usage_ns"] >= first["cpu_usage_ns"]
            stopped = client.call("stop_cell", **target)
            _assert_cells_match(stopped, launched, state="stopped")
            assert not worker.processes
            activity("stopped", 1, ["Stop", *history])
            restarted = client.call("start_cell", **target)
            _assert_cells_match(restarted, launched, generation=2)
            other.reload()
            denied(other, OTHER)
            activity("running", 2, ["Start", "Stop", *history])
        finally:
            generation = worker.guests[cid]["record"]["generation"]
            receipt = client.call("delete_cell", cell_id=cid, generation=generation)
        assert receipt == dict(cell_id=cid, disk_removed=True, unit_removed=True)
        owner.reload()
        denied(owner, RUNNER)
    final = json.loads(sql(LEDGER))
    assert final["assignments"] == final["active"] == 0 and not worker.guests and not worker.processes
    print("PASS: Firecracker counters and private activity through signed sessions, link replacement, "
          "stop, generation 2 and deletion.")
