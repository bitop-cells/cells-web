"""RC34: read-only project stream readings in the member workspace.

Browser -> signed OIDC session -> cells-portal GET /api/workspace/streams ->
member credential -> controller /v1/workspace/streams -> cells-link -> one
simulated ComputeWorker `project-streams` sample per request.

The readings need a project runner linked to the member. A disposable one is
added to the roster for this phase only and removed again before it returns.
"""

import json
import secrets
import time

from compute_fixture import (
    KEY_RE,
    _Client,
    _connect_args,
    _connection,
    _disconnect_args,
    _mkdir_private,
    _project_args,
    _projects,
    _rule,
    _wait_for_status,
)
from playwright.sync_api import expect, sync_playwright

RUNNER, OTHER, STREAM = "compute-one", "compute-two", "compute-stream"
PROJECT = "flow"
PATH = "/api/workspace/streams"
LEDGER = (
    "select (select count(*) from operations)||'/'||(select count(*) from assignments)"
    "||'/'||(select count(*) from ownership)"
    "||'/'||(select count(*) from ownership where released_at is null)"
    "||'/'||(select count(*) from activity)"
    "||'/'||(select count(*) from project_connections)"
    "||'/'||(select count(*) from project_connections where closed_by is null)"
)
FETCH = """async path => {
    const session = await (await fetch('/api/session')).json();
    const response = await fetch(path, {headers: {'X-Cells-CSRF': session.csrf}});
    return [response.status, response.status === 200 ? await response.json() : null];
}"""


def wait_for_worker(client):
    # Listening on the API port precedes worker reconnection. Wait
    # for a read-only placement preview before any subsequent launch.
    until = time.monotonic() + 30
    while True:
        preview = client.call("preview_cell", **{"class": "micro", "image": "ubuntu", "ttl": 300})
        if preview["decision"] == "fits":
            break
        assert time.monotonic() < until, preview
        time.sleep(0.5)


def verify_streams(tmp, portal, open_mcp, sql, worker, provision, restart_controller):
    origin, pin, enter = portal
    assert not worker.launches and not worker.guests and not worker.connections
    assert sql("select count(*) from project_connections where closed_by is null") == "0"
    reads = 0

    def read(page, sampled):
        """One member read. `sampled` is the key batch the worker must be asked
        for exactly once, or None when the worker must not be asked at all."""
        nonlocal reads
        before = (sql(LEDGER), len(worker.stream_calls), len(worker.ops), list(worker.project_calls),
                  {c: dict(g["record"]) for c, g in worker.guests.items()})
        earliest = int(time.time())
        status, data = page.evaluate(FETCH, PATH)
        latest = int(time.time())
        assert status == 200, status
        reads += 1
        calls = worker.stream_calls[before[1]:]
        if sampled is None:
            assert not calls and len(worker.ops) == before[2], (calls, worker.ops[before[2]:])
        else:
            assert [sorted(c) for c in calls] == [sorted(sampled)], calls  # Once per worker.
            assert worker.ops[before[2]:] == ["project-streams"], worker.ops[before[2]:]
        assert sql(LEDGER) == before[0], ("a streams read wrote to the database", before[0], sql(LEDGER))
        assert list(worker.project_calls) == before[3]
        assert {c: dict(g["record"]) for c, g in worker.guests.items()} == before[4]
        # Exact shape, every level.
        assert isinstance(data, dict) and set(data) == {"observed_at", "agents"}, data
        assert type(data["observed_at"]) is int and earliest - 5 <= data["observed_at"] <= latest + 5, data
        names = [a["name"] for a in data["agents"]]
        assert names == sorted(names) and len(set(names)) == len(names), data
        for agent in data["agents"]:
            assert set(agent) == {"name", "projects"} and isinstance(agent["projects"], list), agent
            rows = [p["name"] for p in agent["projects"]]
            assert rows == sorted(rows), agent
            for p in agent["projects"]:
                assert set(p) == {"name", "revision", "expires_at", "state", "open"}, p  # `open` explicit.
                assert type(p["revision"]) is int and type(p["expires_at"]) is int, p
                assert p["state"] in ("confirmed", "unconfirmed"), p
                assert p["open"] is None or (type(p["open"]) is int and 0 <= p["open"] <= 16), p
                assert p["state"] == "confirmed" or p["open"] is None, p
        text = json.dumps(data)
        assert "task_owner" not in text and "member-" not in text and "rules" not in text, data
        return data["agents"]

    def refused(page):
        """Fixed path, personal CSRF: no parameters and no anonymous-header reads."""
        got = page.evaluate("""async path => {
            const session = await (await fetch('/api/session')).json();
            const headers = {'X-Cells-CSRF': session.csrf};
            const status = (p, h) => fetch(p, {headers: h}).then(r => r.status);
            return [await status(path + '?owner=member-one', headers),
                    await status(path + '?agent=compute-stream', headers),
                    await status(path, {}),
                    await status(path, {'X-Cells-CSRF': '0'.repeat(session.csrf.length)})];
        }""", PATH)
        assert got == [403, 403, 403, 401], got

    def workspace(page):
        status, data = page.evaluate(FETCH, "/api/workspace")
        assert status == 200 and set(data) == {"agents", "observed_at"}, (status, data)
        return [(a["name"], a["quota"], a["used"], len(a["cells"])) for a in data["agents"]]

    def stranger(page):
        """The other member: only their own runner, and the worker is never asked."""
        assert read(page, None) == [dict(name=OTHER, projects=[])]
        assert STREAM not in page.content() and PROJECT not in json.dumps(read(page, None))
        refused(page)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--ignore-certificate-errors-spki-list=" + pin])
        try:
            owner = enter(browser, "one", ["cells-users"])
            other = enter(browser, "two", ["cells-users", "cells-operators"])
            # Before the disposable link: every linked runner, with no projects.
            assert read(owner, None) == [dict(name=RUNNER, projects=[])]
            stranger(other)
            refused(owner)
            assert workspace(owner) == [(RUNNER, 2, 0, 0)]

            provision(STREAM)
            restart_controller(lambda roster: roster.__setitem__(STREAM, dict(
                kind="service", role="runner", quota=2,
                compute_owner="member-one", compute_network="project")))
            empty = [dict(name=RUNNER, projects=[]), dict(name=STREAM, projects=[])]
            assert read(owner, None) == empty  # Linked, sorted, nothing open: no sample.
            stranger(other)

            grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-stream-a"), principal=STREAM))
            wait_for_worker(grp)
            cells = {m: grp.call("create_cell", request_id=secrets.token_hex(16), ttl=300,
                                 network="project") for m in ("web", "api")}
            members = {m: c["id"] for m, c in cells.items()}
            assert _projects(grp.call("set_project", **_project_args(PROJECT, 0, members))) == {
                PROJECT: (1, members)}
            assert read(owner, None) == empty  # A project without an OPEN receipt is not listed.
            rules = [_rule("web", "api", 8000), _rule("api", "web", 9000)]
            opened = _connection(
                grp.call("connect_project", **_connect_args(PROJECT, 1, rules, 60)), PROJECT, 1, rules, 60)
            ((op, key),) = worker.project_calls
            assert op == "project-open" and KEY_RE.match(key) and worker.connections[key]["active"]
            used = [(RUNNER, 2, 0, 0), (STREAM, 2, 2, 2)]
            assert workspace(owner) == used

            def shown(page, count, sampled=(key,)):
                row = dict(name=PROJECT, revision=1, expires_at=opened["expires_at"],
                           state="confirmed", open=count)
                got = read(page, None if sampled is None else list(sampled))
                assert got == [dict(name=RUNNER, projects=[]), dict(name=STREAM, projects=[row])], got

            shown(owner, 0)  # Zero is a reading, not a missing one.
            worker.stream_counts[key] = [3, 2]
            shown(owner, 5)  # Summed across the rules.
            stranger(other)
            worker.stream_counts[key] = [10, 6]
            shown(owner, 16)
            for invalid in ([11, 0], [10, 7]):
                worker.stream_counts[key] = invalid
                shown(owner, None)
            worker.stream_counts[key] = [3, 2]
            for fault in ("error", "missing", "digest", "counts"):  # Unavailable: explicit null.
                worker.stream_fault = fault
                shown(owner, None)
            worker.stream_fault = None
            worker.stream_counts[key] = [1, 0]
            shown(owner, 1)  # Resampled for this request, not replayed.

            # A fresh session and a fresh runner client see the same live reading.
            again = enter(browser, "one", ["cells-users"])
            shown(again, 1)
            again.get_by_role("navigation", name="Personal workspace").get_by_role(
                "link", name="Agents", exact=True
            ).click()
            panel = again.get_by_role("region", name="Project connections for " + STREAM)
            expect(panel.locator(".stream-count")).to_have_text("1 established TCP stream")
            expect(panel.locator(".open-receipt")).to_have_text("Open receipt confirmed")
            expect(panel.locator("[data-project=flow]")).to_contain_text("Revision 1")
            assert key not in panel.inner_text() and "8000" not in panel.inner_text()
            again.close()
            grp.close()
            grp = _Client(*open_mcp(compute=_mkdir_private(tmp / "compute-stream-b"), principal=STREAM))
            shown(owner, 1)
            stranger(other)
            # Readings touched neither the quota nor a guest.
            assert workspace(owner) == used and workspace(other) == [(OTHER, 2, 0, 0)]
            assert len(worker.launches) == 2 and set(worker.guests) == set(members.values())
            assert worker.project_calls == [("project-open", key)]

            # Revoked network approval: the receipt is still listed, never sampled.
            restart_controller(lambda roster: roster[STREAM].pop("compute_network"))
            shown(owner, None, sampled=None)
            stranger(other)

            _wait_for_status(grp, members["web"])
            # Closed: the runner may still disconnect; the project leaves the listing.
            _connection(grp.call("disconnect_project", **_disconnect_args(PROJECT, 1)), PROJECT, 1)
            assert worker.project_calls == [("project-open", key), ("project-close", key)]
            assert read(owner, None) == empty
            assert _projects(grp.call("set_project", **_project_args(PROJECT, 1, delete=True))) == {}
            for cell in cells.values():
                assert grp.call("delete_cell", cell_id=cell["id"], generation=1)["cell_id"] == cell["id"]
            grp.close()

            # The disposable link is gone again: nothing permanent was granted.
            restart_controller(lambda roster: roster.pop(STREAM))
            # The next withdrawal scenario starts with a non-repeatable
            # launch. Hand it a connected link after this final restart.
            ready = _Client(*open_mcp(compute=_mkdir_private(tmp / "streams-ready"), principal=RUNNER))
            try:
                wait_for_worker(ready)
            finally:
                ready.close()
            assert read(owner, None) == [dict(name=RUNNER, projects=[])]
            assert workspace(owner) == [(RUNNER, 2, 0, 0)]
            stranger(other)
            for page in (owner, other):
                page.get_by_role("button", name="Sign out").click()
                page.get_by_role("link", name="Sign in", exact=True).wait_for()
                assert page.evaluate("async p => (await fetch(p)).status", PATH) in (401, 403)
                page.close()
        finally:
            browser.close()

    assert not worker.guests and not any(c["active"] for c in worker.connections.values())
    assert sql("select count(*) from project_connections where closed_by is null") == "0"
    assert sql("select count(*) from assignments") == "0"
    assert sql("select count(*) from ownership where released_at is null") == "0"
    for reader in ("member-one", "member-two"):
        assert sql(f"select count(*) from operations where actor='{reader}' and verb like 'project%'") == "0"
    print(
        f"PASS: {reads} member stream reads showed positive, zero and unavailable live counts for the "
        "owner's open project, hid it from the other member and wrote nothing."
    )
