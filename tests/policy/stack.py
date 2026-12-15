"""One isolated portal, two manager credentials and real PostgreSQL admission."""

import base64
from contextlib import ExitStack, closing
import hmac
import json
import secrets
import time

from playwright.sync_api import expect, sync_playwright

from compute_fixture import (
    _Client, _hybrid, _mkdir_private, _wait_for_status, NET_RUNNER, PROJECT_RUNNER,
)

RUNNER = "compute-one"
PATH = "/api/admin/runner-policy"
PRIVATE = "/v1/admin/runner-policy"
SPEC = {"class": "micro", "image": "ubuntu", "ttl": 300}
FETCH = """async ([url, body, csrf]) => {
  const headers = {'X-Group':'cells-admins'};
  if (csrf === true) headers['X-Cells-CSRF'] = (await (await fetch('/api/session')).json()).csrf;
  else if (csrf) headers['X-Cells-CSRF'] = csrf;
  const options = {headers,redirect:'error',cache:'no-store'};
  if (body !== null) {
    options.method='POST';
    headers['Content-Type']='application/json';
    options.body=typeof body==='string'?body:JSON.stringify(body);
  }
  const r=await fetch(url,options);
  return [r.status, r.headers.get('cache-control'), await r.text()];
}"""


def request(page, status=200, *, body=None, csrf=True, path=PATH):
    code, cache, raw = page.evaluate(FETCH, [path, body, csrf])
    assert (code, cache) == (status, "no-store"), (path, code, status)
    if status != 200:
        assert raw == ""
        return
    data = json.loads(raw)
    if path == PATH:
        assert set(data) == {"observed_at", "runners", "history"}
        assert not any(s in raw for s in ("request_id", "login", "claim", "proof", "task_owner"))
        assert data["runners"] == sorted(data["runners"], key=lambda r: r["name"])
        for r in data["runners"]:
            assert set(r) == {"name", "owner", "network", "maximum", "quota",
                              "paused", "used", "revision"}
        revisions = [e["revision"] for e in data["history"]]
        assert len(revisions) <= 20 and sorted(set(revisions), reverse=True) == revisions
        for e in data["history"]:
            assert set(e) == {"runner", "revision", "at", "by", "previous_quota",
                              "quota", "previous_paused", "paused", "used", "maximum"}
    return data


def target(snapshot):
    rows = {r["name"]: r for r in snapshot["runners"]}
    assert len(rows) == 5 and "compute-task" not in rows
    assert rows[NET_RUNNER]["network"] == "internet"
    assert rows[PROJECT_RUNNER]["network"] == "project"
    assert rows["compute-two"]["owner"] == "member-two"
    assert rows[RUNNER]["owner"] == "member-one"
    return rows[RUNNER]


def change(snapshot, quota, paused=False):
    return {"runner": target(snapshot), "observed_at": snapshot["observed_at"],
            "quota": quota, "paused": paused}


def signed_inspection(tmp, principal):
    """Use the fixture's ephemeral key to test the independent allowlist."""
    now = int(time.time())
    claim = dict(principal=principal, login=secrets.token_hex(32),
                 request_id=secrets.token_hex(16), issued_at=now, ends_at=now + 5,
                 command={"op": "inspect"})
    payload = b"bitop-cells/member-policy/v1\0" + json.dumps(claim, separators=(",", ":")).encode()
    tag = hmac.digest((tmp / "policy-portal.key").read_bytes(), payload, "sha256")
    return dict(claim=claim, tag=base64.b64encode(tag).decode())


def verify_policy(tmp, portal, open_mcp, sql, worker, api, curl, restart):
    origin, pin, enter, _ = portal

    def cap(expected):
        code, data = _hybrid(curl, tmp, api, RUNNER, "GET", "/v1/me")
        assert code == 200 and data["max_cells"] == expected

    def audit(n):
        assert sql("SELECT count(*) FROM runner_policy_events") == str(n)
        assert sql("SELECT count(*) FROM activity WHERE actor IN ('fleet-one','fleet-two')") == "0"

    def inventory(page, quota, used):
        data = request(page, path="/api/workspace")
        assert len(data["agents"]) == 1
        row = data["agents"][0]
        assert (row["name"], row["quota"], row["used"]) == (RUNNER, quota, used)
        assert "history" not in row and "paused" not in row

    with ExitStack() as stack:
        pw = stack.enter_context(sync_playwright())
        browser = stack.enter_context(pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin]))

        def login(who, *groups):
            context = stack.enter_context(closing(browser.new_context()))
            return enter(context, who, ["cells-users", *groups])

        member = login("one")
        operator = login("two", "cells-operators")
        admin = login("one", "cells-admins")
        second = login("one", "cells-admins")
        for page in (member, operator):
            request(page, 403)
            request(page, 403, body={})
        request(admin, 403, csrf=False)
        request(admin, 403, csrf="expired")
        request(admin, 403, path=PATH + "?owner=member-two")
        for principal in ("member-one", "compute-one", "compute-task", "fleet-two", "fleet-one"):
            code, _ = _hybrid(curl, tmp, api, principal, "POST", PRIVATE, {}, idempotency=False)
            assert code == 403, (principal, code)
        for principal, expected in (("fleet-one", 200), ("fleet-two", 403)):
            code, _ = _hybrid(curl, tmp, api, principal, "POST", PRIVATE,
                              signed_inspection(tmp, principal), idempotency=False)
            assert code == expected, (principal, code)
        code, _ = _hybrid(curl, tmp, api, "fleet-one", "POST", PRIVATE,
                          signed_inspection(tmp, "fleet-two"), idempotency=False)
        assert code == 403
        audit(0)
        start = request(admin)
        assert target(start) == dict(name=RUNNER, owner="member-one", network="none",
                                     maximum=2, quota=2, paused=False, used=0, revision=0)
        assert start["history"] == []
        lower = change(start, 1)
        request(second, 409, body=lower)  # Same administrator, no review on this login.
        request(admin, 400, body=dict(lower, quota=3))
        request(admin, 400, body=dict(lower, quota=0))
        request(admin, 400, body=dict(lower, owner="member-two"))
        request(admin, 400, body=json.dumps(lower)[:-1] + ',"quota":1}')
        request(admin, 409, body=dict(lower, runner=dict(lower["runner"], used=1)))
        audit(0)
        print("PASS signed admin only, private manager credential alone refused, review bound to login")

        first = request(admin)
        competing = request(second)
        result = request(admin, body=change(first, 1))
        assert target(result)["quota"] == 1
        assert result["history"][0]["by"] == "fleet-one"
        request(second, 409, body=change(competing, 2, True))
        request(admin, 409, body=change(first, 1))
        audit(1)
        cap(1)
        inventory(member, 1, 0)

        runner = stack.enter_context(closing(_Client(*open_mcp(
            compute=_mkdir_private(tmp / "policy-compute"), principal=RUNNER))))
        before_launch = request(admin)
        launched = runner.call("create_cell", request_id=secrets.token_hex(16), ttl=300)
        cell = launched["id"]
        assert set(worker.guests) == {cell}
        request(admin, 409, body=change(before_launch, 2))
        audit(1)
        assert runner.call("preview_cell", **SPEC) == {"decision": "blocked", "reasons": ["quota_exceeded"]}
        runner.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300)
        assert len(worker.launches) == 1
        inventory(member, 1, 1)
        print("PASS fresh revision and reservation check, effective identity, inventory, preview and final admission")

        paused = request(admin, body=change(request(admin), 2, True))
        assert target(paused)["paused"]
        audit(2)
        cap(2)
        restart(lambda roster: None)
        _wait_for_status(runner, cell)
        restored = request(second)
        assert target(restored) == target(paused) and restored["history"] == paused["history"]
        assert runner.call("preview_cell", **SPEC) == {"decision": "blocked", "reasons": ["runner_policy"]}
        runner.call("create_cell", deny=True, request_id=secrets.token_hex(16), ttl=300)
        assert len(worker.launches) == 1
        assert runner.call("sandbox_status", cell_id=cell)["state"] == "running"
        inventory(member, 2, 1)
        assert runner.call("delete_cell", cell_id=cell, generation=1) == {
            "cell_id": cell, "disk_removed": True, "unit_removed": True,
        }
        assert not worker.guests
        audit(2)
        inventory(member, 2, 0)
        resume = request(admin, body=change(request(admin), 2))
        assert not target(resume)["paused"]
        audit(3)
        assert runner.call("preview_cell", **SPEC)["decision"] == "fits"
        assert sql("SELECT count(*) FROM ownership WHERE released_at IS NULL") == "0"
        print("PASS pause survives restart, existing guest remains accessible, verified cleanup and reviewed rollback")

        verify_controls(origin, login("one", "cells-admins"), member, operator, second, audit)
        cap(2)
        inventory(member, 2, 0)
        assert sql("SELECT count(*) FROM assignments") == "0"
        assert len(worker.launches) == 1 and not worker.guests


def verify_controls(origin, admin, member, operator, second, audit):
    """Only the final acknowledgement is hidden from the signed-in browser."""
    requests = []
    for page in (member, operator, admin):
        page.on("request", lambda r: requests.append(r) if r.url == origin + PATH else None)
        page.goto(origin + "/admin")
        if page is member:
            expect(page).to_have_url(origin + "/work")
        else:
            expect(page.get_by_role("heading", name="Fleet overview")).to_be_visible()
        if page is not admin:
            expect(page.locator(".runnerPolicy")).to_have_count(0)
    panel = admin.locator(".runnerPolicy")
    button = lambda title: panel.get_by_role("button", name=title, exact=True)
    expect(button("Runner policy")).to_be_visible()
    assert not requests
    button("Runner policy").click()
    expect(panel).to_have_attribute("data-state", "ready")
    panel.locator('select[name="runner"]').select_option(RUNNER)
    field = panel.get_by_role("spinbutton", name="Quota")
    expect(field).to_have_value("2")
    field.fill("1")
    button("Review change").click()
    expect(panel.locator(".policyReview")).to_contain_text(RUNNER)
    button("Cancel").click()
    assert [r.method for r in requests] == ["GET"]
    field.fill("1")
    button("Review change").click()
    # Lose the result after the real controller and DB acknowledged the write.
    admin.evaluate("""path => {
        const original = window.fetch;
        window.fetch = async (url, opts) => {
            const r = await original(url, opts);
            if (url === path && opts.method === 'POST') {
                window.fetch = original;
                throw new TypeError('response lost in fixture');
            }
            return r;
        };
    }""", PATH)
    with admin.expect_response(origin + PATH) as seen:
        button("Confirm change").click()
    assert seen.value.status == 200 and seen.value.request.method == "POST"
    expect(panel.get_by_role("alert")).to_contain_text("may have taken effect")
    audit(4)
    # A separate login can reconcile, but cannot reuse the original review.
    state = request(second)
    assert target(state)["quota"] == 1
    revision = target(state)["revision"]
    # A fresh page has no local state. The portal remembers this login's
    # one dispatched attempt even if a successful acknowledgement was lost.
    assert admin.evaluate("!sessionStorage.length")
    admin.reload()
    button("Runner policy").click()
    expect(panel).to_have_attribute("data-state", "history")
    expect(panel.locator(".policyHistory li").first).to_contain_text(f"Revision {revision}")
    expect(panel.locator(".policyHistory li").first).to_contain_text("fleet-one")
    button("I reviewed the history").click()
    panel.locator("summary").click()
    button(f"Restore {RUNNER} settings before revision {revision}").click()
    expect(panel.locator(".policyReview")).to_contain_text("Quota changes from 1 to 2")
    assert [r.method for r in requests] == ["GET", "POST", "GET"]
    button("Confirm change").click()
    expect(panel.get_by_role("status")).to_have_text(f"Updated {RUNNER} to revision 5.")
    expect(field).to_have_value("2")
    audit(5)
    assert [r.method for r in requests] == ["GET", "POST", "GET", "POST"]
    for r in requests:
        assert r.headers["x-cells-csrf"] and r.url == origin + PATH
        if r.method == "POST":
            body = r.post_data_json
            assert set(body) == {"observed_at", "runner", "quota", "paused"}
            assert body["runner"]["name"] == RUNNER and not body["paused"]
    print("PASS signed policy panel, cancel, lost acknowledgement without resend, history and reviewed restore")
