"""Read-only worker observations in the member workspace, through the real portal.

Browser -> signed OIDC session -> cells-portal -> member credential ->
controller /v1/workspace/observed -> cells-link -> one temporary ComputeWorker.
The Cell is driven by the member's own dedicated runner over cells-mcp.
"""

import json
import secrets
import time

from compute_fixture import CELL_ID_RE, _Client, _mkdir_private
from playwright.sync_api import expect, sync_playwright

RUNNER, OTHER = "compute-one", "compute-two"
# Worker calls that never change a guest. `inspect` and `list` are answered by
# the stack agent before the worker and are not recorded at all.
PASSIVE = ("status", "stats")
LEDGER = (
    "select (select count(*) from operations)||'/'||(select count(*) from assignments)"
    "||'/'||(select count(*) from ownership)"
    "||'/'||(select count(*) from ownership where released_at is null)"
)
ACTOR_OPS = "select count(*) from operations where actor='{}'"
VERB_OK = "select count(*) from operations where actor='{}' and verb='{}' and state='ok'"
READERS = ("member-one", "member-two", "fleet-one", "fleet-two", OTHER)


def verify_observed(tmp, portal, open_mcp, sql, worker):
    origin, pin, enter = portal
    assert not worker.launches and not worker.guests and not worker.ops
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    verbs = ("run", "stop", "start", "delete")
    done = {v: int(sql(VERB_OK.format(RUNNER, v))) for v in verbs}
    readers = {r: sql(ACTOR_OPS.format(r)) for r in READERS}
    reads = 0

    def mutations():
        return [op for op in worker.ops if op not in PASSIVE]

    def guests():
        return {cid: dict(g["record"]) for cid, g in worker.guests.items()}

    def read(page):
        """One UI refresh and one direct fetch. Neither may change anything."""
        nonlocal reads
        before = sql(LEDGER), sql("select count(*) from activity"), mutations(), guests()
        refresh = page.get_by_role("button", name="Refresh workspace")
        expect(refresh).to_be_enabled()
        earliest = int(time.time())
        with page.expect_response(origin + "/api/workspace") as shown:
            refresh.click()
        assert shown.value.request.method == "GET" and shown.value.status == 200
        status, data = page.evaluate("""async () => {
            const session = await (await fetch('/api/session')).json();
            const response = await fetch('/api/workspace', {headers: {'X-Cells-CSRF': session.csrf}});
            return [response.status, await response.json()];
        }""")
        latest = int(time.time())
        assert status == 200, status
        expect(refresh).to_be_enabled()
        # The page parsed the reply with its strict schema or it shows this alert.
        expect(page.locator(".cloud-warning")).to_have_count(0)
        after = sql(LEDGER), sql("select count(*) from activity"), mutations(), guests()
        assert after[0] == before[0], ("a workspace read changed the ledger", before[0], after[0])
        assert after[1] == before[1], ("a workspace read wrote activity", before[1], after[1])
        assert after[2:] == before[2:], ("a workspace read reached a guest", before[2:], after[2:])
        reads += 2
        for snapshot in (shown.value.json(), data):
            assert set(snapshot) == {"agents", "observed_at"}, snapshot
            assert "task_owner" not in json.dumps(snapshot)
        # Two separate snapshots of one unchanged state. Only the times differ.
        assert _steady(shown.value.json()) == _steady(data), (shown.value.json(), data)
        return data, (earliest, latest)

    def _steady(snapshot):
        """The snapshot without its observation times."""
        return [
            dict(a, cells=[
                dict(c, observation={k: v for k, v in c["observation"].items() if k != "observed_at"})
                if "observation" in c else c
                for c in a["cells"]
            ])
            for a in snapshot["agents"]
        ]

    def empty(page, runner):
        data, _ = read(page)
        assert data["agents"] == [dict(name=runner, quota=2, used=0, cells=[])], data
        expect(page.locator(".owner-node")).to_have_count(1)
        expect(page.locator(".owner-node")).to_contain_text(runner)
        expect(page.locator(".cell-node")).to_have_count(0)
        return data

    def observed(page, cell, name, state, generation):
        """The owner's one assignment, with what the worker reports right now."""
        data, (earliest, latest) = read(page)
        agent, = data["agents"]
        assert (agent["name"], agent["quota"], agent["used"]) == (RUNNER, 2, 1), agent
        row, = agent["cells"]
        assert set(row) == {"id", "name", "created_at", "observation"}, row
        assert (row["id"], row["name"]) == (cell, name), row
        assert isinstance(row["created_at"], int) and 0 < row["created_at"] <= data["observed_at"]
        seen = row["observation"]
        assert set(seen) == {"state", "generation", "expires_at", "observed_at"}, seen
        assert all(type(seen[k]) is int for k in ("generation", "expires_at", "observed_at")), seen
        record = worker.guests[cell]["record"]
        assert (record["state"], record["generation"]) == (state, generation), record
        assert (seen["state"], seen["generation"], seen["expires_at"]) == (
            state, generation, record["expires_at"]), (seen, record)
        assert seen["generation"] > 0 and seen["expires_at"] > seen["observed_at"], seen
        # Fresh on request: taken for this read, not replayed from an earlier one.
        assert earliest - 5 <= seen["observed_at"] <= latest + 5, (seen, earliest, latest)
        expect(page.locator(".cell-node")).to_have_count(1)
        expect(page.locator(".cell-node")).to_contain_text(name)
        expect(page.locator(".cell-node .power-state")).to_have_text(state.title())
        expect(page.locator(".cell-node .lease-left")).to_contain_text("left")
        return seen

    def stranger(page, cell, name):
        """Another member sees only their own runner and nothing of this Cell."""
        data = empty(page, OTHER)
        text = json.dumps(data) + page.content()
        assert cell not in text and name not in text and RUNNER not in text
        denied = page.evaluate("""async () => {
            const session = await (await fetch('/api/session')).json();
            const headers = {'X-Cells-CSRF': session.csrf};
            const status = path => fetch(path, {headers}).then(r => r.status);
            return [await status('/api/workspace?owner=member-one'),
                    await status('/api/workspace?agent=compute-one'),
                    (await fetch('/api/workspace')).status];
        }""")
        assert denied == [403, 403, 403], denied

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin])
        try:
            owner = enter(browser, "one", ["cells-users"])
            other = enter(browser, "two", ["cells-users", "cells-operators"])
            empty(owner, RUNNER)
            empty(other, OTHER)

            client = _Client(*open_mcp(
                compute=_mkdir_private(tmp / "compute-one-observed"), principal=RUNNER))
            key = secrets.token_hex(16)
            # The launcher derives the operation key from runner and request ID.
            # BusyBox needs no quiesce command, so only lifecycle verbs reach the guest.
            launched = client.call("create_cell", request_id=key, ttl=300, image="busybox")
            name = worker.launches[0]["name"]
            cell = launched["id"]
            assert CELL_ID_RE.match(cell) and set(worker.guests) == {cell}
            assert (launched["state"], launched["generation"]) == ("running", 1), launched

            first = observed(owner, cell, name, "running", 1)
            assert first["expires_at"] == launched["expires_at"], (first, launched)
            stranger(other, cell, name)

            client.call("stop_cell", cell_id=cell, generation=1)
            observed(owner, cell, name, "stopped", 1)
            stranger(other, cell, name)

            client.call("start_cell", cell_id=cell, generation=1)
            last = observed(owner, cell, name, "running", 2)
            assert last["expires_at"] == first["expires_at"]
            assert last["observed_at"] >= first["observed_at"]
            stranger(other, cell, name)

            assert client.call("delete_cell", cell_id=cell, generation=2) == dict(
                cell_id=cell, disk_removed=True, unit_removed=True)
            gone = empty(owner, RUNNER)
            assert cell not in json.dumps(gone) and cell not in owner.content()
            empty(other, OTHER)
            client.close()

            for page in (owner, other):
                page.get_by_role("button", name="Sign out").click()
                expect(page.get_by_role("link", name="Sign in", exact=True)).to_be_visible()
                assert page.evaluate("async()=> (await fetch('/api/workspace')).status") in (401, 403)
                page.close()
        finally:
            browser.close()

    # Exactly the runner's four lifecycle actions happened, and nothing else.
    assert mutations() == list(verbs), worker.ops
    assert len(worker.launches) == 1 and not worker.guests
    for verb in verbs:
        assert int(sql(VERB_OK.format(RUNNER, verb))) == done[verb] + 1, verb
    for reader, count in readers.items():
        assert sql(ACTOR_OPS.format(reader)) == count, reader
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    print(
        f"PASS: {reads} member workspace reads observed a launched, stopped, restarted and deleted "
        "Cell from the simulated worker, hid it from the other member and changed nothing."
    )
