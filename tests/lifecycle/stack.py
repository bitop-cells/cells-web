"""A runner lends a signed-in member one action on a real, isolated VM."""

from contextlib import closing
import json
import secrets
import threading
import time

from playwright.sync_api import expect, sync_playwright

from compute_fixture import EXPECTED_TOOLS, _Client, _hybrid, _mkdir_private, _wait_for_status
from firecracker.client import exchange, machine

APPROVE = "/v1/compute/lifecycle"
WORKSPACE = "/v1/workspace/lifecycle"
RUNNER = "compute-one"
OWNER = "member-one"


def token():
    return secrets.token_hex(16)


class LifecycleWorker:
    """Route unchanged commands to the actual supervisor in a diskless ARM VM.

    Never synthesize lifecycle receipts, stop a VM before delete, or turn a
    missing reply into success. The stack's list cache mirrors actual receipts.
    """

    def __init__(self, cleanup, lab):
        self.host = cleanup.enter_context(machine(lab, lifecycle=True))
        self.record = None
        self.actions = []
        self.pause = False
        self.arrived = threading.Event()
        self.release = threading.Event()

    def handle(self, op, args, cells):
        assert op in {"run", "status", "exec", "stop", "start", "delete"}, op
        if op in {"stop", "start", "delete"}:
            assert len(args) == 6 and args[2] == "member-v1"
            assert args[3] == self.record["name"] and int(args[4]) == self.record["expires_at"]
            assert time.time() < int(args[5]) <= min(int(args[4]), time.time() + 120)
            self.actions.append((op, args[1]))
        if op == "status" and args[-1] == "member-v1" and self.pause:
            self.pause = False
            self.arrived.set()
            assert self.release.wait(5), "test preflight stalled"
        reply = exchange(self.host, args, timeout=35)
        if "error" in reply:
            return None, "supervisor refused request"
        cid = reply["id"]
        if op in {"run", "stop", "start"}:
            assert reply["image"] == "ubuntu:24.04" and reply["network"] == "none"
            cells[cid] = self.record = reply
        if op == "delete":
            assert reply == dict(id=cid, state="deleted", disk_removed=True, unit_removed=True)
            del cells[cid]
            self.record = None
        return reply, None


REQUEST = """async ({data, count=1, defer=false}) => {
  const me = await (await fetch('/api/session')).json();
  async function one() {
    const headers = {'X-Cells-View':'lifecycle', 'X-Cells-CSRF':me.csrf};
    const opts = {headers,cache:'no-store'};
    if (data) {
      opts.method = 'POST';
      headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(data);
    }
    const r=await fetch('/api/workspace',opts);
    if (r.headers.get('cache-control')!=='no-store' ||
        !r.headers.get('vary')?.toLowerCase().includes('x-cells-view')) throw Error('cache policy');
    return [r.status, r.ok ? await r.json() : await r.text()];
  }
  const p = Promise.all(Array.from({length:count},one));
  if (defer) {window.pending=p;return;}
  return p;
}"""


def call(page, data=None, code=200):
    ((actual, body),) = page.evaluate(REQUEST, {"data": data})
    assert actual == code, ((data or {}).get("action", "offers"), code, actual)
    if code != 200:
        assert body == ""
        return
    assert abs(body["observed_at"] - time.time()) < 6
    assert set(body) == ({"observed_at", "offer", "result"} if data else {"observed_at", "offers"})
    for item in [body["offer"]] if data else body["offers"]:
        assert set(item) == {"agent", "approval_id", "cell_id", "generation", "action", "expires_at"}
    return body["result"] if data else body["offers"]


def verify_lifecycle(tmp, portal, open_mcp, sql, worker, api, curl, restart, replace_link):
    origin, pin, enter, _ = portal
    started = time.monotonic()

    def client(who, path):
        return closing(_Client(*open_mcp(compute=_mkdir_private(tmp / ("lifecycle-" + path)), principal=who)))

    with (
        client(RUNNER, "runner") as runner,
        client("compute-two", "other") as other,
        client(RUNNER, "fresh") as fresh,
        sync_playwright() as pw,
        pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin]) as browser,
    ):
        assert {t["name"] for t in runner.tools()} == set(EXPECTED_TOOLS) | {
            "approve_cell_action", "revoke_cell_action",
        }
        spec = {"class": "nano", "image": "ubuntu", "ttl": 300}
        # preview_cell deliberately selects AMD64. Check registration without
        # changing the production default, then request ARM64 explicitly.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            code, hosts = _hybrid(curl, tmp, api, "fleet-one", "GET", "/v1/hosts")
            assert code == 200 and len(hosts) == 1
            if hosts[0].get("accepting") is True:
                break
            time.sleep(0.2)
        else:
            raise AssertionError("ARM64 worker did not register")
        launched = runner.call("create_cell", request_id=token(), arch="arm64", network="isolated", **spec)
        cid, lease = launched["id"], launched["expires_at"]
        name = worker.record["name"]
        assert worker.record["generation"] == 1 and worker.record["state"] == "running"
        assert runner.run(cid, 1, "write-marker", "printf 'retained' > /work/marker") == ""
        print("PASS actual unnetworked Ubuntu ARM64 launch and scratch write via MCP")

        def approve(action, generation=1, seconds=90):
            key = token()
            args = dict(cell_id=cid, generation=generation, action=action)
            reply = runner.call("approve_cell_action", **args, request_id=key, ttl_seconds=seconds)
            expires = reply["expires_at"]
            assert time.time() < expires <= min(lease, time.time() + seconds + 1)
            assert reply == dict(**args, request_id=key, approval_id=key, expires_at=expires)
            return dict(**args, op="confirm", approval_id=key)

        def revoke(command):
            approval = command["approval_id"]
            key = token()
            reply = fresh.call("revoke_cell_action", request_id=key, approval_id=approval)
            assert reply == dict(request_id=key, approval_id=approval, revoked=True)

        def active(generation, state):
            assert sql(f"SELECT count(*) FROM assignments WHERE id='{cid}'") == "1"
            assert sql(f"SELECT count(*) FROM ownership WHERE cell_id='{cid}' AND released_at IS NULL") == "1"
            assert worker.record["generation"] == generation and worker.record["state"] == state
            assert worker.record["expires_at"] == lease
            current = runner.call("sandbox_status", cell_id=cid)
            assert current["generation"] == generation and current["state"] == state
            assert current["expires_at"] == lease

        def confirmed(verb, n):
            for actor, operation in ((RUNNER, verb), (OWNER, "member-" + verb)):
                assert sql(f"SELECT count(*) FROM operations WHERE actor='{actor}' AND verb='{operation}' "
                           f"AND cell_id='{cid}' AND state='ok'") == str(n)

        def withhold_preflight(page, command, during, expected):
            worker.arrived.clear()
            worker.release.clear()
            worker.pause = True
            page.evaluate(REQUEST, {"data": command, "defer": True})
            try:
                assert worker.arrived.wait(3), "no guarded status before dispatch"
                during()
            finally:
                worker.release.set()
            assert page.evaluate("window.pending") == [[expected, ""]]
            assert not worker.actions and not call(owner)

        def review(command, *, lose=False):
            """Click through the signed-in UI, optionally dropping a real success."""
            action = command["action"]
            label = "deletion" if action == "delete" else action
            state = "Running" if action == "stop" else "Stopped"
            refresh = owner.get_by_role("button", name="Refresh workspace")
            node = owner.locator(".cell-node").filter(has_text=name)
            for _ in range(8):
                with owner.expect_response(origin + "/api/workspace"):
                    refresh.click()
                expect(refresh).to_be_enabled()
                if node.get_by_text(state, exact=True).is_visible():
                    break
                owner.wait_for_timeout(450)
            else:
                raise AssertionError("no current power observation in My work")
            before = worker.actions.copy()
            node.click()
            panel = owner.get_by_role("region", name="Cell actions")
            begin = panel.get_by_role("button", name="Review " + label)
            begin.click()
            panel.get_by_role("button", name="Cancel").click()
            begin.click()
            confirm = panel.get_by_role("button", name="Confirm " + label)
            if action == "delete":
                expect(confirm).to_be_disabled()
                box = panel.get_by_role("textbox")
                box.fill(name + "-wrong")
                expect(confirm).to_be_disabled()
                box.fill(name)
            expect(confirm).to_be_enabled()
            assert worker.actions == before
            assert command["approval_id"] not in owner.content()
            is_action = lambda request: (
                request.url == origin + "/api/workspace" and request.method == "POST"
                and request.headers.get("x-cells-view") == "lifecycle"
            )
            if lose:
                # Use Chromium's normal pinned TLS connection. Drop only the
                # first completed acknowledgement before React sees it.
                owner.evaluate("""() => {
                    const original = window.fetch;
                    window.fetch = async (url, opts) => {
                        const r = await original(url, opts);
                        if (url === '/api/workspace' && opts.method === 'POST') {
                            window.fetch = original;
                            window.withheld = (await r.json()).result.state;
                            throw new TypeError('lost test response');
                        }
                        return r;
                    };
                }""")
                with owner.expect_response(lambda r: is_action(r.request)) as actual:
                    confirm.click()
                expect(panel.get_by_role("alert")).to_contain_text("may have taken effect")
                assert actual.value.status == 200 and actual.value.request.post_data_json == command
                assert owner.evaluate("window.withheld") == "stopped"
                panel.get_by_role("button", name="Refresh inventory").click()
            else:
                with owner.expect_response(lambda r: is_action(r.request), timeout=21000) as post:
                    confirm.click()
                result = post.value
                assert result.request.post_data_json == command and result.status == 200
                assert set(result.json()) == {"observed_at", "offer", "result"}
                if action == "delete":
                    expect(owner.locator(".lifecycle-notice")).to_contain_text(name + " was deleted")
                    expect(node).to_have_count(0)
                else:
                    expect(panel.get_by_role("status")).to_contain_text("Cell running · Generation 2")
            if action != "delete":
                owner.get_by_role("button", name="Close Cell details").click()
            assert worker.actions == [*before, (action, cid + "@" + str(command["generation"]))]
            call(owner, command, 409)

        owner = enter(browser, "one", ["cells-users"])
        stranger = enter(browser, "two", ["cells-users", "cells-operators"])
        assert call(owner) == call(stranger) == []
        target = dict(cell_id=cid, generation=1, action="stop", ttl_seconds=90)
        for who in (OWNER, "fleet-one", RUNNER, "builder"):
            assert _hybrid(curl, tmp, api, who, "POST", WORKSPACE, {"op": "offers"}, idempotency=False)[0] == 403
        for who in (OWNER, "fleet-one", "compute-two", "builder"):
            assert _hybrid(curl, tmp, api, who, "POST", APPROVE, target)[0] in (403, 409)
        for bad in (dict(target, owner="member-two"), dict(target, action="restart"), dict(target, ttl_seconds=121)):
            assert _hybrid(curl, tmp, api, RUNNER, "POST", APPROVE, bad)[0] == 400
        other.call("approve_cell_action", request_id=token(), **target, deny=True)
        runner.call("approve_cell_action", request_id=token(), **dict(target, action="delete"), deny=True)
        assert _hybrid(curl, tmp, api, RUNNER, "POST", APPROVE, dict(target, action="delete"))[0] == 409
        limited = approve("stop")
        other.call("revoke_cell_action", request_id=token(), approval_id=limited["approval_id"], deny=True)
        assert _hybrid(curl, tmp, api, RUNNER, "POST", APPROVE, target, limited["approval_id"])[0] == 409
        assert len(call(owner)) == 1 and call(stranger) == []
        call(stranger, limited, 409)
        for bad in (dict(limited, action="delete"), dict(limited, generation=2), dict(limited, cell_id="c-" + token())):
            call(owner, bad, 409)
        call(owner, dict(limited, host="worker"), 400)
        assert call(owner)[0]["approval_id"] == limited["approval_id"]
        revoke(limited)
        call(owner, limited, 409)
        assert not worker.actions
        print("PASS signed OIDC role, cross-owner, exact target, private proof, stopped-only delete and cancellation")

        # No private mutation may reach the worker if the grant is revoked
        # or this particular browser signs out while status is in flight.
        pending = approve("stop")
        withhold_preflight(owner, pending, lambda: revoke(pending), 409)
        leaving = enter(browser, "one", ["cells-users"])

        def logout(page):
            assert page.evaluate("""async () => {
              const me=await (await fetch('/api/session')).json();
              return (await fetch('/auth/logout',{method:'POST',headers:{'X-Cells-CSRF':me.csrf}})).status;
            }""") == 204

        withhold_preflight(leaving, approve("stop"), lambda: logout(leaving), 401)
        leaving.close()
        assert not worker.actions
        print("PASS revocation and per-login sign-out during real preflight prevent worker mutation")

        expiring = approve("stop", seconds=15)
        # Sign-out affects pending confirmations from that specific login,
        # not an outstanding offer to the same member on a second login.
        extra = enter(browser, "one", ["cells-users"])
        assert call(extra) == call(owner)
        logout(extra)
        extra.close()
        active_offer, = call(owner)
        assert active_offer["approval_id"] == expiring["approval_id"]
        expires = active_offer["expires_at"]
        time.sleep(max(0, expires - time.time()) + 0.15)
        call(owner, expiring, 409)
        assert not call(owner)
        previous = approve("stop")
        replace_link()
        _wait_for_status(runner, cid)
        call(owner, previous, 409)
        assert not call(owner)
        previous = approve("stop")
        restart(lambda roster: None)
        _wait_for_status(runner, cid)
        call(owner, previous, 409)
        assert not call(owner) and not worker.actions
        active(1, "running")
        print("PASS expiry, worker replacement and controller restart retire approvals without a write")

        stop = approve("stop")
        pair = owner.evaluate(REQUEST, {"data": stop, "count": 2})
        assert sorted(code for code, _ in pair) == [200, 409], [code for code, _ in pair]
        assert next(body for code, body in pair if code == 200)["result"] == {"state": "stopped", "generation": 1}
        call(owner, stop, 409)
        assert worker.actions == [("stop", cid + "@1")]
        confirmed("stop", 1)
        active(1, "stopped")
        print("PASS two concurrent confirmations perform exactly one guarded stop and keep ownership")
        start = approve("start")
        review(start)
        active(2, "running")
        confirmed("start", 1)
        assert runner.run(cid, 2, "read-marker", "cat /work/marker") == "retained"
        call(owner, start, 409)
        call(owner, stop, 409)
        review(approve("stop", 2), lose=True)
        confirmed("stop", 2)
        active(2, "stopped")
        delete = approve("delete", 2)
        review(delete)
        call(owner, delete, 409)
        confirmed("delete", 1)
        assert not call(owner) and not worker.record
        assert sql(f"SELECT count(*) FROM assignments WHERE id='{cid}'") == "0"
        assert sql(f"SELECT count(*) FROM ownership WHERE cell_id='{cid}' AND released_at IS NULL") == "0"
        assert exchange(worker.host, ["list"]) == []
        assert worker.actions == [("stop", cid + "@1"), ("start", cid + "@1"),
                                  ("stop", cid + "@2"), ("delete", cid + "@2")]
        assert "marker" not in sql("SELECT row_to_json(o)::text FROM operations o")
        assert all(b"/work/marker" not in f.read_bytes() for f in tmp.glob("lifecycle-*/*.json"))
        print("PASS signed UI review, typed deletion and no replay after lost stop response")
        print(f"PASS generation 2, unchanged lease, disk contents, dual receipts, teardown ({time.monotonic()-started:.1f}s)")
